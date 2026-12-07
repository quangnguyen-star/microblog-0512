"""Tips on posts.

A tip is a charge of 1 to 200 whole dollars to one of the tipper's own cards
that the author of the post earns, less the platform's 10%: the same four
ledger rows as a subscription charge. The tip row keeps the amount and an
optional note of at most 140 characters; a post shows how many tips it has,
never what they were (`tip_count`).

A tipper may tip at most DAILY_CAP times in a UTC day. The slot is counted
(usage.reserve, which commits) only after everything that can be refused for
a plain reason has been, and never for a repeat of a request that already
went through. Once it is counted it is spent: a declined card, a provider
error or any other failure after that point does not give it back, which is
what stops a script from trying card after card.

The payment key makes a tip happen once, so a client must send one: a tip with
no key, or a blank, long or malformed one, is a 400 and charges nothing (a
double click must never be two charges). The provider and the ledger group both
use `tip:<tipper id>:<key>`, so another user's key never collides with it.
Sending the same key again answers with the first tip and charges nothing; the
same key with another amount, card or post is a 409.

A post whose author and the tipper have blocked each other, in either
direction, is a 404 like a post the tipper may not read, before a slot is
taken or a card is charged.

Messages use lazy_gettext, because service code runs without a request, so
str() them only inside one. The text of a notice is plain, because it is
stored.
"""
import re
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db, usage
from app.analytics import events as analytics_events
from app.creator import CreatorError, gating, tiers
from app.creator.helper import seconds_until_reset
from app.messaging.service import is_blocked_either_way
from app.models import Notice, Post, Tip, User
from app.payments import cards, errors, ledger, provider

MIN_AMOUNT = 1
MAX_AMOUNT = 200
NOTE_MAX = 140
DAILY_CAP = 20
USAGE_SCOPE = 'tip'
KEY_MAX = 48
KEY_PATTERN = re.compile(r'[A-Za-z0-9_.:-]{1,%d}' % KEY_MAX)
TOO_MANY = _l('You can tip up to %(cap)d times a day. Try again tomorrow.',
              cap=DAILY_CAP)


def clean_amount(amount):
    """`amount` dollars as cents. It must be a JSON integer in range, so a
    string, a float or true is a 400 and not a rounded or guessed amount."""
    if (not isinstance(amount, int) or isinstance(amount, bool)
            or not MIN_AMOUNT <= amount <= MAX_AMOUNT):
        raise CreatorError(400, _l(
            'A tip is a whole number of dollars from %(low)d to %(high)d.',
            low=MIN_AMOUNT, high=MAX_AMOUNT))
    return amount * 100


def clean_note(note):
    """The note as one line of text, None for no note or a blank one. A line
    break or a run of spaces becomes one space; any other control character
    is refused, not cleaned."""
    if note is None:
        return None
    text = ' '.join(tiers.plain_text(
        note, _l('The note'), line_breaks=True).split())
    if len(text) > NOTE_MAX:
        raise CreatorError(400, _l(
            'The note can have up to %(max)d characters.', max=NOTE_MAX))
    return text or None


def clean_key(key):
    """The client's payment key. A tip must carry one, so that a double click
    is one charge: a missing or blank key, one over KEY_MAX characters or one
    with a character other than a letter, a digit or `._:-` (a NUL character
    included) is a 400. A client that wants a second identical tip sends a new
    key."""
    if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
        raise CreatorError(400, _l(
            'An Idempotency-Key is required: 1 to %(limit)d letters, digits '
            'or ._:- characters. Send a new one for each tip.', limit=KEY_MAX))
    return key


def reserve_quota(tipper_id):
    """Count one tip of the tipper in the UTC day; past DAILY_CAP it is a 429
    that says how long until the day rolls over. usage.reserve commits the
    session and expires what it loaded, which is why this takes a plain id."""
    if not usage.reserve(USAGE_SCOPE, tipper_id, DAILY_CAP, 'day'):
        raise CreatorError(429, TOO_MANY,
                           retry_after=seconds_until_reset('day'))


def tip_counts(post_ids):
    """How many tips each post of `post_ids` has, 0 for one with none. A
    refunded tip is not counted."""
    counts = dict.fromkeys(post_ids, 0)
    if counts:
        counts.update(db.session.execute(
            sa.select(Tip.post_id, sa.func.count())
            .where(Tip.post_id.in_(list(counts)), Tip.status == 'paid')
            .group_by(Tip.post_id)).all())
    return counts


def tip_count(post_id):
    """How many tips the post has."""
    return tip_counts([post_id])[post_id]


def record_tip_event(creator_id, post_id, tipper_id):
    """Tell analytics about a tip without letting it fail the tip: the call
    runs in a savepoint, so what it staged is dropped when it raises, and
    only the class of the exception is logged."""
    try:
        with db.session.begin_nested():
            analytics_events.record_event(
                'tip', creator_id, post_id=post_id, actor_id=tipper_id)
    except Exception as exc:
        current_app.logger.warning('tip analytics event failed: %s',
                                   type(exc).__name__)


def tip_post(tipper, post, amount, note=None, card_token=None, key=None):
    """Tip `post` `amount` whole dollars from the tipper's card `card_token`
    and return (tip, created): created is False when the key already made
    this tip and nothing was done again.

    A bad amount, note or key (no key at all included) is a 400, the tipper's
    own post a 403, a post they may not read or whose author is in a block
    with them a 404, an author who is not a creator a 409, a card that is not
    theirs a 404, a tip past the daily cap a 429 and a declined card a 402.
    The charge, the four ledger rows, the tip and the notice stand or fall
    together in one commit."""
    cents = clean_amount(amount)
    note = clean_note(note)
    key = clean_key(key)
    tipper_id, post_id, creator_id = tipper.id, post.id, post.user_id
    if creator_id == tipper_id:
        raise CreatorError(403, _l('You cannot tip your own post.'))
    if (gating.locked_for(post, tipper)
            or is_blocked_either_way(tipper, post.author)):
        raise CreatorError(404, _l('Post not found.'))
    if not post.author.is_creator:
        raise CreatorError(409, _l('This author does not take tips.'))
    if card_token is None:
        raise CreatorError(400, _l('Choose a card to tip with.'))
    token = cards.card_for(tipper, card_token).token
    idem_key = 'tip:%d:%s' % (tipper_id, key)
    if provider.payment_for(idem_key) is None:
        reserve_quota(tipper_id)
    result = provider.charge(token, cents, idem_key, 'tip')
    if result.status != 'succeeded':
        db.session.commit()
        raise errors.declined()
    payment = provider.payment_for(idem_key)
    ledger.post_charge(idem_key, creator_id, cents, payer_id=tipper_id,
                       provider_ref=result.provider_ref,
                       related_id=payment.id)
    tip = db.session.scalar(sa.select(Tip).where(Tip.payment_id == payment.id))
    if tip is not None:
        if tip.post_id != post_id:
            raise errors.key_in_use()
        db.session.rollback()
        return tip, False
    tip = Tip(post_id=post_id, tipper_id=tipper_id, creator_id=creator_id,
              amount_cents=cents, note=note, payment_id=payment.id)
    db.session.add(tip)
    db.session.flush()
    record_tip_event(creator_id, post_id, tipper_id)
    Notice.send(db.session.get(User, creator_id), 'payment_tip_received',
                post=db.session.get(Post, post_id),
                text='Your post received a tip.', url='/post/%d' % post_id,
                payment_id=payment.id)
    db.session.commit()
    return tip, True
