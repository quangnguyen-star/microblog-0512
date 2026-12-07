"""Subscription tiers: a creator offers up to three.

A tier has a name (at most 30 characters), a description (at most 500) and a
monthly price in whole dollars from 1 to 100, held as cents. perks_json is a
JSON list of keys from PERKS, always in that order; read it with
tier_perks().

A price edit on a tier with live subscribers never touches price_cents. It
is stored as pending_price_cents, with pending_from set to the moment of the
edit, and the renewal job applies it: a renewal charged at or after
pending_from pays the pending price, so a change takes effect at each
subscriber's next renewal and not before. Editing the price back to the
current one drops the pending price. A tier that no live subscription points
at has nobody to wait for, so an edit applies at once and clears any pending
price. price_for_new_subscriber is what someone who subscribes now pays.

Names, descriptions and perks are refused, not cleaned, when they hold a
control character, a bidirectional override or isolate, or text that is not
valid UTF-8; a name must be one of the creator's own, ignoring case.

Messages use lazy_gettext, because service code runs without a request, so
str() them only inside one.
"""
import json
import unicodedata
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.creator import CreatorError
from app.models import Post, Subscription, Tier, User
from app.moderation import utcnow

MAX_TIERS = 3
NAME_MAX = 30
DESCRIPTION_MAX = 500
MIN_PRICE = 1
MAX_PRICE = 100
MAX_ID = 2 ** 63 - 1
PERKS = ('subscriber_posts', 'badge', 'dms_open')
FIELDS = ('name', 'description', 'price', 'perks')
LINE_BREAKS = '\n\r\t'
# The embeddings, overrides and isolates of the Unicode bidirectional
# algorithm, which can make text read in another order than it is stored.
BIDI_CONTROLS = frozenset('\u202a\u202b\u202c\u202d\u202e'
                          '\u2066\u2067\u2068\u2069')


def is_refused(char, line_breaks):
    """True for a character no tier text may hold: NUL and the rest of the
    control characters (category Cc, a newline and a tab excepted when
    `line_breaks`), a bidirectional override or isolate, or a surrogate,
    which no UTF-8 database stores."""
    if char in LINE_BREAKS:
        return not line_breaks
    return (unicodedata.category(char) in ('Cc', 'Cs')
            or char in BIDI_CONTROLS)


def plain_text(value, what, line_breaks=False):
    """`value` as text. Anything that is not a string is a 400, so a JSON
    list or number is never turned into text with str(), and so is text with
    a character that is_refused: it is refused and not cleaned, so the
    creator sees what was wrong and no database is handed what it would
    refuse. A line break is one of them unless `line_breaks`."""
    if not isinstance(value, str):
        raise CreatorError(400, _l('%(what)s must be text.', what=what))
    if any(is_refused(char, line_breaks) for char in value):
        raise CreatorError(
            400, _l('%(what)s has a character that is not allowed.',
                    what=what))
    return value


def clean_name(value):
    if value is None:
        raise CreatorError(400, _l('Give the tier a name.'))
    name = ' '.join(plain_text(value, _l('The name')).split())
    if not name:
        raise CreatorError(400, _l('Give the tier a name.'))
    if len(name) > NAME_MAX:
        raise CreatorError(400, _l('The name can be at most %(n)d characters.',
                                   n=NAME_MAX))
    return name


def clean_description(value):
    """The description with Unix line ends and no blanks around it, or None
    for a blank one."""
    if value is None:
        return None
    text = plain_text(value, _l('The description'), line_breaks=True)
    text = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(text) > DESCRIPTION_MAX:
        raise CreatorError(
            400, _l('The description can be at most %(n)d characters.',
                    n=DESCRIPTION_MAX))
    return text or None


def clean_price(value):
    """`value` as a whole number of dollars from MIN_PRICE to MAX_PRICE. Only
    an integer is one: 5.0 and 1e2 are floats, and a 400 like 5.5."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise CreatorError(
            400, _l('The price must be a whole number of dollars.'))
    if not MIN_PRICE <= value <= MAX_PRICE:
        raise CreatorError(
            400, _l('The price must be from %(low)d to %(high)d dollars.',
                    low=MIN_PRICE, high=MAX_PRICE))
    return value


def clean_perks(value):
    """The perk keys in `value` (None is none) as a list in PERKS order, each
    once. A key that is not in PERKS is a 400."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise CreatorError(400, _l('The perks must be a list.'))
    for perk in value:
        if not isinstance(perk, str) or perk not in PERKS:
            raise CreatorError(400, _l('That perk does not exist.'))
    return [perk for perk in PERKS if perk in value]


CLEANERS = {
    'name': clean_name,
    'description': clean_description,
    'price': clean_price,
    'perks': clean_perks,
}


def tier_perks(tier):
    """The perk keys of `tier`, as a list."""
    return json.loads(tier.perks_json)


def tiers_of(creator):
    """The tiers of `creator` in the order they were set up. Anyone may read
    them, so this does not ask whether the creator still has Creator mode."""
    return db.session.scalars(
        sa.select(Tier).where(Tier.creator_id == creator.id)
        .order_by(Tier.position, Tier.id)).all()


def require_creator(user):
    if not user.is_creator:
        raise CreatorError(403, _l('Turn on Creator mode first.'))


def get_tier(creator, tier_id, lock=False):
    """The tier `tier_id` of `creator`, with its row locked when `lock`.
    There is no tier with that id, or it belongs to someone else, is a 404."""
    if (isinstance(tier_id, bool) or not isinstance(tier_id, int)
            or not 0 < tier_id <= MAX_ID):
        raise CreatorError(404, _l('There is no such tier.'))
    query = sa.select(Tier).where(Tier.id == tier_id,
                                  Tier.creator_id == creator.id)
    tier = db.session.scalar(query.with_for_update() if lock else query)
    if tier is None:
        raise CreatorError(404, _l('There is no such tier.'))
    return tier


def clean_changes(changes):
    unknown = set(changes) - set(CLEANERS)
    if unknown:
        raise TypeError(f'cannot change {sorted(unknown)}')
    return {field: CLEANERS[field](value) for field, value in changes.items()}


def lock_creator(creator):
    """Take the lock on the creator's row. It makes two requests that change
    the creator's set of tiers take turns, so the cap and the unique names
    are checked against what the other one left. Take it before any tier's
    lock, never after, so two requests cannot wait on each other."""
    db.session.execute(
        sa.select(User.id).where(User.id == creator.id).with_for_update())


def name_key(name):
    """What two names must differ in to be two names: not the capitals, and
    not the blanks around or between the words."""
    return ' '.join(name.split()).casefold()


def name_taken(creator, name, own_id=None):
    """True when another tier of `creator` (not `own_id`) has `name`, by
    name_key. Call it under lock_creator."""
    wanted = name_key(name)
    return any(name_key(tier.name) == wanted for tier in tiers_of(creator)
               if tier.id != own_id)


def duplicate_name():
    return CreatorError(
        409, _l('You already have a tier with that name.'))


def has_live_subscribers(tier):
    """True when a subscription that is not cancelled is on `tier`."""
    return db.session.scalar(sa.select(Subscription.id).where(
        Subscription.tier_id == tier.id,
        Subscription.status != 'cancelled').limit(1)) is not None


def price_for_new_subscriber(tier, now):
    """The price in cents someone who subscribes to `tier` at `now` pays: the
    pending price once it is set and pending_from has come, else price_cents.
    A subscriber who is already on the tier is not asked for it before their
    next renewal at or after pending_from."""
    pending = tier.pending_price_cents
    if (pending is not None and tier.pending_from is not None
            and tier.pending_from <= now):
        return pending
    return tier.price_cents


def create_tier(creator, name, price, description=None, perks=None):
    """Add a tier. A creator who already has MAX_TIERS of them gets a 409, and
    so does a name that one of them has, whatever its case."""
    require_creator(creator)
    cleaned = clean_changes({'name': name, 'price': price,
                             'description': description, 'perks': perks})
    # The savepoint keeps a refusal from touching whatever the caller has
    # staged, and the lock on the creator's row, taken inside it, is released
    # with it. The lock makes two requests take turns at the cap check, so
    # they cannot both see two tiers and add a third and a fourth.
    with db.session.begin_nested():
        lock_creator(creator)
        existing = tiers_of(creator)
        if len(existing) >= MAX_TIERS:
            raise CreatorError(
                409, _l('You can have at most %(n)d tiers.', n=MAX_TIERS))
        if name_taken(creator, cleaned['name']):
            raise duplicate_name()
        tier = Tier(
            creator_id=creator.id,
            position=max((other.position for other in existing),
                         default=-1) + 1,
            name=cleaned['name'], description=cleaned['description'],
            price_cents=cleaned['price'] * 100,
            perks_json=json.dumps(cleaned['perks']))
        db.session.add(tier)
    db.session.commit()
    return tier


def update_tier(creator, tier_id, **changes):
    """Change the fields named in `changes` (the keys of CLEANERS) and leave
    the rest; perks of None is a 400, as a name of None is. A name that
    another tier of the creator has is a 409.

    A new price becomes the pending price while a live subscription is on the
    tier: price_cents stays what it is until the renewal job applies it. With
    nobody on the tier it is the price at once and any pending price goes."""
    require_creator(creator)
    if changes.get('perks', []) is None:
        raise CreatorError(400, _l('The perks must be a list.'))
    cleaned = clean_changes(changes)
    # As in create_tier, the savepoint lets a refusal leave the caller's
    # session alone and release the locks. The creator's lock comes first, as
    # lock_creator asks, and only a rename needs it.
    with db.session.begin_nested():
        if 'name' in cleaned:
            lock_creator(creator)
        tier = get_tier(creator, tier_id, lock=True)
        if 'name' in cleaned and name_taken(creator, cleaned['name'],
                                            own_id=tier.id):
            raise duplicate_name()
        if 'price' in cleaned:
            apply_price(tier, cleaned.pop('price') * 100)
        if 'perks' in cleaned:
            tier.perks_json = json.dumps(cleaned.pop('perks'))
        for field, value in cleaned.items():
            setattr(tier, field, value)
    db.session.commit()
    return tier


def apply_price(tier, cents):
    """Set the price of `tier` to `cents` as update_tier describes."""
    if not has_live_subscribers(tier):
        tier.price_cents = cents
        tier.pending_price_cents = None
        tier.pending_from = None
    elif cents == tier.price_cents:
        tier.pending_price_cents = None
        tier.pending_from = None
    elif cents != tier.pending_price_cents:
        tier.pending_price_cents = cents
        tier.pending_from = utcnow()


def delete_tier(creator, tier_id):
    """Delete a tier. One that has had a subscriber, that a subscriber is
    moving down to at their next renewal, or that a post is limited to, is a
    409: the rows that point at it must not go with it."""
    require_creator(creator)
    tier = get_tier(creator, tier_id, lock=True)
    subscribed = db.session.scalar(sa.select(Subscription.id).where(
        Subscription.tier_id == tier.id).limit(1))
    limited = db.session.scalar(sa.select(Post.id).where(
        Post.required_tier_id == tier.id).limit(1))
    if subscribed is not None or limited is not None:
        raise tier_in_use()
    pending = db.session.scalar(sa.select(Subscription.id).where(
        Subscription.pending_tier_id == tier.id).limit(1))
    if pending is not None:
        raise CreatorError(409, _l(
            'A tier that a subscriber is moving to at their next renewal '
            'cannot be deleted.'))
    try:
        db.session.delete(tier)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise tier_in_use() from None


def tier_in_use():
    return CreatorError(
        409, _l('A tier with subscribers or posts cannot be deleted.'))
