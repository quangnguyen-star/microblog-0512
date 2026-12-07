"""Subscriptions: subscribing, changing tier, cancelling, paying an overdue
period and renewing.

A subscription is `active`, `past_due` or `cancelled`; `cancel_at_period_end`
is a flag of its own. A period is 30 days. Money moves through the payment
provider and the ledger in the caller's transaction, and every function that
writes commits once (`process_due`, which the renewals job calls, commits per
subscription, never once for a whole run: every charge queues on the
`external` and `platform` ledger rows until it commits).

Subscribing charges the tier's price for a new subscriber (`kind` initial) and
creates the subscription, its first (paid) period and the ledger rows in one
transaction, so a declined card creates nothing and a second live subscription
to the same creator is a 409, backed by the partial unique index. The creator
gets a `sub_new` notice and `subscriber_new` is recorded for analytics. The
key of the charge is made of the pair and the number of subscriptions the
pair has had, so a retry replays it.

Changing tier: a tier that costs at least what the subscriber pays now applies
at once and charges the prorated difference for the rest of the period (round
half up to the cent, `kind` change, keyed by the client's Idempotency-Key); a
cheaper tier is stored as `pending_tier_id` and applies at the next renewal,
with no refund, and a card sent with it is refused. Picking the current tier
again drops a pending downgrade.

Cancelling sets `cancel_at_period_end`: access runs to the end of the period
and the renewals job then ends the subscription without charging. A past due
subscription has no paid time left, so cancelling it ends it at once.

Renewing (`process_due`): when an active subscription's period is over, the
next period is added as an unpaid `subscription_period` row, whose UNIQUE
(subscription, period_start) is the once-only guard, and its amount is fixed
there: the price of the tier the subscriber will be on (a pending tier from a
downgrade, and a pending price from the tier's creator once its `pending_from`
has come by the time the period fell due). A pending tier that is gone leaves
the subscriber on the current one, told. Every attempt has its own
idempotency key, made of the subscription, the period, the card and the
attempt number, so an attempt repeated after a crash returns its first result
and a new card or a later attempt is never a replay. A declined first
attempt makes the subscription `past_due` with `grace_until` three days after
the end of the paid period, unless that day is already past (the job got to
it more than three days late): then it is ended at once, told only
`sub_ended`, and never `past_due`. The job tries again about once an hour (an
attempt less than RETRY_AFTER old is not repeated) and ends the subscription
once `grace_until` has passed. A run looks at each subscription once, so one
that is still due after it moved (more than a period late) waits for the next
run. A paid period moves the subscription back to `active`, applies the
pending tier and makes a pending price the tier's price. `retry` is the same
payment with a card the subscriber names. The job takes the subscription that
has waited longest first (`due_page`), so what a cut off
run left is first in the next.

Messages use lazy_gettext, because service code runs without a request, so
str() them only inside one. The text of a notice is stored data, so it is
plain.
"""
from datetime import datetime, timedelta
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.analytics import events as analytics_events
from app.creator import CreatorError
from app.creator.tiers import MAX_ID, get_tier, price_for_new_subscriber
from app.models import (
    AuditLog, Notice, Payment, PaymentMethod, Subscription,
    SubscriptionPeriod, Tier, User, UserBlock)
from app.moderation import utcnow
from app.payments import cards, errors, ledger, provider

PERIOD = timedelta(days=30)
GRACE = timedelta(days=3)
RETRY_AFTER = timedelta(minutes=55)
# The longest Idempotency-Key a change takes. With the rest of the change key
# (the subscription, two tiers and a period start, ten digits each) it stays
# inside the 90 characters of a ledger group key, which is the payment key.
IDEM_KEY_MAX = 32
EPOCH = datetime(1970, 1, 1)
SECOND = timedelta(seconds=1)
MICROSECOND = timedelta(microseconds=1)


def is_id(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= MAX_ID)


def seconds(moment):
    return (moment - EPOCH) // SECOND


def day(moment):
    return moment.strftime('%Y-%m-%d')


# Refusals

def no_subscription():
    return CreatorError(404, _l('There is no such subscription.'))


def no_creator():
    return CreatorError(404, _l('There is no such creator.'))


def already_subscribed():
    return CreatorError(409, _l('You already subscribe to this creator.'))


def price_changed(tier, cents):
    return CreatorError(409, _l(
        'The price of %(tier)s is now %(price)s a month. Check it and try '
        'again.', tier=tier.name, price='$%d.%02d' % divmod(cents, 100)))


def not_changeable(sub):
    if sub.status == 'cancelled':
        return CreatorError(409, _l('This subscription has ended.'))
    if sub.status == 'past_due':
        return CreatorError(409, _l(
            'Pay the overdue amount before you change tier.'))
    return CreatorError(409, _l(
        'This subscription ends with the current period.'))


# Lookups

def get_creator(creator_id):
    """The user `creator_id`, who must be in Creator mode, else a 404."""
    creator = db.session.get(User, creator_id) if is_id(creator_id) else None
    if creator is None or not creator.is_creator:
        raise no_creator()
    return creator


def is_blocked(user_id, other_id):
    """True when either user blocks the other."""
    return db.session.scalar(sa.select(UserBlock.blocker_id).where(sa.or_(
        sa.and_(UserBlock.blocker_id == user_id,
                UserBlock.blocked_id == other_id),
        sa.and_(UserBlock.blocker_id == other_id,
                UserBlock.blocked_id == user_id))).limit(1)) is not None


def live_subscription_id(subscriber_id, creator_id):
    return db.session.scalar(sa.select(Subscription.id).where(
        Subscription.subscriber_id == subscriber_id,
        Subscription.creator_id == creator_id,
        Subscription.status != 'cancelled').limit(1))


def locked_subscription(sub_id):
    """The subscription, locked FOR UPDATE and read fresh. Every write to a
    subscription starts here, so the renewals job, a retry and a change of
    tier take turns. Locks come in one order: the subscription, then its tier,
    then the ledger accounts."""
    return db.session.scalar(
        sa.select(Subscription).where(Subscription.id == sub_id)
        .with_for_update().execution_options(populate_existing=True))


def check_id(sub_id):
    """Refuse an id that no subscription can have (a 404), before anything
    else about the request is looked at."""
    if not is_id(sub_id):
        raise no_subscription()


def get_own(user, sub_id, lock=False):
    """The subscription `sub_id` of `user` as the subscriber. Another user's
    subscription and one that does not exist are the same 404."""
    check_id(sub_id)
    sub = locked_subscription(sub_id) if lock else db.session.get(
        Subscription, sub_id)
    if sub is None or sub.subscriber_id != user.id:
        raise no_subscription()
    return sub


def check_shown_price(tier, now, expected_price):
    """Refuse (409) a price other than the `expected_price` in cents that the
    caller showed for `tier`, so nobody is charged a price they did not see.
    None asks for no check. Call it right after get_tier(lock=True): the tier
    is read again here, because one the caller loaded before the lock can be
    stale, and a price edit that committed in the gap must be seen."""
    if expected_price is None:
        return
    db.session.refresh(tier)
    price = price_for_new_subscriber(tier, now)
    if price != expected_price:
        raise price_changed(tier, price)


def lock_tier(tier_id):
    return db.session.scalar(
        sa.select(Tier).where(Tier.id == tier_id)
        .with_for_update().execution_options(populate_existing=True))


def card_on_file(sub):
    """The card the subscription is charged to, or None when its card row is
    gone."""
    if sub.payment_method_id is None:
        return None
    return db.session.get(PaymentMethod, sub.payment_method_id)


def unpaid_period(sub):
    """The latest period of `sub` that is still unpaid."""
    return db.session.scalar(
        sa.select(SubscriptionPeriod).where(
            SubscriptionPeriod.subscription_id == sub.id,
            SubscriptionPeriod.status == 'unpaid')
        .order_by(SubscriptionPeriod.period_start.desc()).limit(1))


def grace_end(sub):
    return sub.grace_until or sub.current_period_end + GRACE


# Notices and the audit trail

def tell(user, kind, text, other):
    """A notice that links to the page of the user `other`."""
    return Notice.send(user, kind, text=text, url='/user/%s' % other.username)


def record_new_subscriber(sub, now):
    """Count the subscriber for analytics. The subscription and the money are
    already staged and must not be lost because the analytics write failed, so
    it runs in a savepoint and a failure is only logged, by class name."""
    try:
        with db.session.begin_nested():
            analytics_events.record_event(
                'subscriber_new', sub.creator_id, actor_id=sub.subscriber_id,
                occurred_at=now)
    except Exception as exc:
        current_app.logger.warning(
            'subscriber_new event of subscription %d failed: %s',
            sub.id, type(exc).__name__)


def post_money(sub, key, cents, provider_ref):
    """The ledger group of one successful charge of `sub`. The group is keyed
    like the payment, so a repeat writes nothing."""
    return ledger.post_charge(
        key, sub.creator_id, cents, payer_id=sub.subscriber_id,
        provider_ref=provider_ref, related_id=sub.id)


# Subscribing

def initial_key(subscriber_id, creator_id):
    """The idempotency key of the first charge of a subscription of
    `subscriber_id` to `creator_id`: the pair and the number of subscriptions
    of the pair so far, cancelled ones included. The subscription row does not
    have its id before the charge, and an id of a rolled back attempt is not
    the same on the retry, so the key is made of what identifies the intent:
    a retry of the same subscribe is a replay, and a subscribe after a cancel
    is a new charge. Read before the new row is added."""
    earlier = db.session.scalar(
        sa.select(sa.func.count()).select_from(Subscription).where(
            Subscription.subscriber_id == subscriber_id,
            Subscription.creator_id == creator_id))
    return 'initial:%d:%d:%d' % (subscriber_id, creator_id, earlier)


def subscribe(subscriber, creator_id, tier_id, card_token, now=None,
              expected_price=None):
    """Subscribe `subscriber` to the tier `tier_id` of `creator_id`, paying
    with the card `card_token`. `expected_price` is the price in cents the
    caller showed; a tier that costs another price now is a 409 and nothing
    is charged. A creator or tier that does not exist, a
    card that is not the subscriber's and a creator who blocks the subscriber
    (or is blocked) are a 404; the subscriber's own account is a 400; a live
    subscription to the creator already is a 409; a declined card is a 402 and
    creates nothing."""
    now = now or utcnow()
    creator = get_creator(creator_id)
    if creator.id == subscriber.id:
        raise CreatorError(400, _l('You cannot subscribe to yourself.'))
    if is_blocked(subscriber.id, creator.id):
        raise no_creator()
    if live_subscription_id(subscriber.id, creator.id) is not None:
        raise already_subscribed()
    card = cards.card_for(subscriber, card_token)
    # The savepoint keeps a refusal, a decline included, from leaving a
    # subscription, a payment or ledger rows in the caller's session.
    with db.session.begin_nested():
        tier = get_tier(creator, tier_id, lock=True)
        check_shown_price(tier, now, expected_price)
        price = price_for_new_subscriber(tier, now)
        key = initial_key(subscriber.id, creator.id)
        sub = Subscription(
            subscriber_id=subscriber.id, creator_id=creator.id,
            tier_id=tier.id, payment_method_id=card.id, status='active',
            price_cents=price, current_period_start=now,
            current_period_end=now + PERIOD, created_at=now)
        db.session.add(sub)
        try:
            db.session.flush()
        except IntegrityError:
            raise already_subscribed() from None
        result = provider.charge(card.token, price, key, 'initial')
        if result.status != 'succeeded':
            raise errors.declined()
        db.session.add(SubscriptionPeriod(
            subscription_id=sub.id, period_start=now,
            period_end=now + PERIOD, amount_cents=price, status='paid',
            payment_id=provider.payment_for(key).id, attempts=1,
            last_attempt_at=now, paid_at=now))
        post_money(sub, key, price, result.provider_ref)
        AuditLog.record(subscriber, 'sub_created', target=sub,
                        tier_id=tier.id, price_cents=price)
        tell(creator, 'sub_new',
             '%s subscribed to %s.' % (subscriber.username, tier.name),
             subscriber)
        record_new_subscriber(sub, now)
    db.session.commit()
    return sub


# Changing tier

def prorated(difference, sub, now):
    """`difference` cents for the part of the current period that is left,
    rounded half up to the cent, in integer arithmetic."""
    length = sub.current_period_end - sub.current_period_start
    left = min(max(sub.current_period_end - now, timedelta(0)), length)
    whole = length // MICROSECOND
    return (2 * difference * (left // MICROSECOND) + whole) // (2 * whole)


def clean_idem_key(value):
    """The Idempotency-Key a client sent with a change, or None when it sent
    none. A key that is blank, longer than IDEM_KEY_MAX or holds a NUL is a
    400."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip()
            or len(value) > IDEM_KEY_MAX or '\x00' in value):
        raise CreatorError(400, _l(
            'The Idempotency-Key must be text of 1 to %(most)d characters.',
            most=IDEM_KEY_MAX))
    return value


def refuse_card(card):
    """A card is only taken with a change that applies at once, where it pays
    the difference and stays on file. With one that waits for the renewal it
    would be dropped without a word, so it is a 400."""
    if card is not None:
        raise CreatorError(400, _l(
            'A card can only be sent with a change that applies now. A '
            'downgrade applies at the next renewal and is paid with the '
            'card on file.'))


def change_tier(subscriber, sub_id, tier_id, card_token=None, now=None,
                idem_key=None, expected_price=None):
    """Move the subscription to another tier of the same creator.

    A tier that costs at least what the subscriber pays now applies at once;
    the prorated difference is charged to the card on file, or to
    `card_token`, which then becomes the card on file. A cheaper tier is the
    pending tier and applies at the next renewal, and a `card_token` sent
    with it, or with the drop of a pending downgrade, is a 400. Choosing the
    current tier is a 409, unless a downgrade is pending, which it drops. A
    subscription that is past due, ending or over cannot change tier (409).

    `idem_key` is the client's Idempotency-Key, which makes the key of the
    charge: the same key for the same change in the same period is the same
    charge, so a request repeated after a crash is not charged twice. It
    replays only when the first try did not commit: once a change is
    committed the subscription is on the new tier, and a repeat is a 409
    'You are already on this tier.' that charges nothing.

    `expected_price` is the price in cents the caller showed for the new
    tier: a tier that costs another price now is a 409 and nothing is
    changed or charged."""
    now = now or utcnow()
    idem_key = clean_idem_key(idem_key)
    card = None if card_token is None else cards.card_for(
        subscriber, card_token)
    with db.session.begin_nested():
        sub = get_own(subscriber, sub_id, lock=True)
        if sub.status != 'active' or sub.cancel_at_period_end:
            raise not_changeable(sub)
        creator = db.session.get(User, sub.creator_id)
        tier = get_tier(creator, tier_id, lock=True)
        if tier.id == sub.tier_id:
            if sub.pending_tier_id is None:
                raise CreatorError(
                    409, _l('You are already on this tier.'))
            refuse_card(card)
            sub.pending_tier_id = None
        else:
            check_shown_price(tier, now, expected_price)
            move_to(sub, tier, card, now, idem_key)
    db.session.commit()
    return sub


def move_to(sub, tier, card, now, idem_key):
    price = price_for_new_subscriber(tier, now)
    old_tier_id = sub.tier_id
    if price < sub.price_cents:
        refuse_card(card)
        sub.pending_tier_id = tier.id
        AuditLog.record(db.session.get(User, sub.subscriber_id),
                        'sub_tier_changed', target=sub,
                        from_tier_id=old_tier_id, to_tier_id=tier.id,
                        applies='renewal')
        return
    cents = prorated(price - sub.price_cents, sub, now)
    if cents:
        charge_change(sub, tier, card or card_on_file(sub), cents, idem_key)
    sub.tier_id = tier.id
    sub.price_cents = price
    sub.pending_tier_id = None
    if card is not None:
        sub.payment_method_id = card.id
    AuditLog.record(db.session.get(User, sub.subscriber_id),
                    'sub_tier_changed', target=sub, from_tier_id=old_tier_id,
                    to_tier_id=tier.id, applies='now', charged_cents=cents)


def charge_change(sub, tier, card, cents, idem_key):
    """Charge the prorated difference of a change to `tier`. The key is made
    of the subscription, the two tiers, the start of the period and the
    client's Idempotency-Key (`auto` when it sent none), so the same request
    repeated before the first one committed is one charge and a different
    change in the period, or a second one the client keys differently, is
    another. The prorated amount depends on the clock: a repeat that computes
    another amount under the same key is a 409 `key_in_use`, never a second
    charge. The whole change is one transaction, so a failed request leaves no
    payment behind to collide with."""
    if card is None:
        raise CreatorError(409, _l(
            'There is no card on file for this subscription. Send a card.'))
    key = 'change:%d:%d:%d:%d:%s' % (
        sub.id, sub.tier_id, tier.id, seconds(sub.current_period_start),
        idem_key or 'auto')
    result = provider.charge(card.token, cents, key, 'change')
    if result.status != 'succeeded':
        raise errors.declined()
    post_money(sub, key, cents, result.provider_ref)


# Cancelling

def cancel(subscriber, sub_id, now=None):
    """Cancel the subscription at the end of the paid period. One that is
    past due has no paid time left and ends at once. Cancelling a
    subscription that is already ending or over is a 409."""
    now = now or utcnow()
    with db.session.begin_nested():
        sub = get_own(subscriber, sub_id, lock=True)
        if sub.status == 'cancelled' or sub.cancel_at_period_end:
            raise CreatorError(409, _l(
                'This subscription is already cancelled.'))
        creator = db.session.get(User, sub.creator_id)
        sub.cancel_at_period_end = True
        if sub.status == 'past_due':
            close(sub, now)
            detail = {'reason': 'requested', 'ended': True}
            text = '%s cancelled their subscription.' % subscriber.username
        else:
            ends = day(sub.current_period_end)
            detail = {'reason': 'requested', 'ends_at': ends}
            text = '%s cancelled their subscription, which ends %s.' % (
                subscriber.username, ends)
        AuditLog.record(subscriber, 'sub_cancelled', target=sub, **detail)
        tell(creator, 'sub_cancelled', text, subscriber)
    db.session.commit()
    return sub


def close(sub, now):
    """End the subscription: nothing more is charged and nothing is pending."""
    sub.status = 'cancelled'
    sub.cancelled_at = now
    sub.pending_tier_id = None


def end(sub, now, reason):
    """End `sub` because its period is over (`period_end`) or it was not paid
    in time (`unpaid`), and tell the subscriber, and the creator when it was
    not the subscriber's choice."""
    close(sub, now)
    subscriber = db.session.get(User, sub.subscriber_id)
    creator = db.session.get(User, sub.creator_id)
    if reason == 'unpaid':
        AuditLog.record(None, 'sub_cancelled', target=sub, reason=reason)
        tell(subscriber, 'sub_ended',
             'Your subscription to %s ended because it was not paid.'
             % creator.username, creator)
        tell(creator, 'sub_ended',
             'The subscription of %s ended because it was not paid.'
             % subscriber.username, subscriber)
    else:
        tell(subscriber, 'sub_ended',
             'Your subscription to %s has ended.' % creator.username,
             creator)


# Paying a period

def settle(sub, period, tier, card, now):
    """`period` is paid: move the subscription into it, on the tier it was
    charged for, and make a pending price of the tier its price. The amount
    was fixed when the period was added and is never recomputed."""
    sub.tier_id = tier.id
    sub.pending_tier_id = None
    sub.price_cents = period.amount_cents
    sub.current_period_start = period.period_start
    sub.current_period_end = period.period_end
    sub.status = 'active'
    sub.grace_until = None
    if card is not None:
        sub.payment_method_id = card.id
    if (tier.pending_price_cents is not None
            and tier.pending_price_cents == period.amount_cents):
        tier.price_cents = tier.pending_price_cents
        tier.pending_price_cents = None
        tier.pending_from = None


def attempt(sub, period, tier, card, now):
    """Try to charge `period` to `card`. Returns True and settles the
    subscription when it is paid; False when the card is gone or declines,
    with the attempt noted on the period either way."""
    period.attempts += 1
    period.last_attempt_at = now
    if card is None:
        return False
    key = 'renewal:%d:%d:%d:%d' % (
        sub.id, seconds(period.period_start), card.id, period.attempts)
    result = provider.charge(card.token, period.amount_cents, key, 'renewal')
    period.payment_id = provider.payment_for(key).id
    if result.status != 'succeeded':
        return False
    period.status = 'paid'
    period.paid_at = now
    post_money(sub, key, period.amount_cents, result.provider_ref)
    settle(sub, period, tier, card, now)
    return True


def next_tier(sub):
    """The tier the next period is for, locked: the pending tier of a
    downgrade, else the current one. A downgrade whose tier is gone is
    dropped by `drop_lost_downgrade`, which tells the subscriber."""
    if sub.pending_tier_id is not None:
        tier = lock_tier(sub.pending_tier_id)
        if tier is not None:
            return tier
        drop_lost_downgrade(sub)
    return lock_tier(sub.tier_id)


def drop_lost_downgrade(sub):
    """The tier the subscriber chose to move down to is gone. They stay on
    the current tier, at the price they pay, instead of moving without
    notice, are told, and the audit trail has a row (`sub_tier_changed`,
    applies `kept`). `delete_tier` refuses a tier that is pending for a
    subscription, so this is the net for a tier that went some other way."""
    lost = sub.pending_tier_id
    sub.pending_tier_id = None
    subscriber = db.session.get(User, sub.subscriber_id)
    creator = db.session.get(User, sub.creator_id)
    current = db.session.get(Tier, sub.tier_id)
    AuditLog.record(None, 'sub_tier_changed', target=sub,
                    from_tier_id=sub.tier_id, to_tier_id=lost,
                    applies='kept', reason='tier_removed')
    tell(subscriber, 'sub_cancelled',
         'The tier you chose to move to for %s is no longer offered, so you '
         'stay on %s.' % (creator.username, current.name), creator)


def fail_first(sub):
    """The first attempt at a renewal was declined: the subscriber has until
    three days after the end of the paid period."""
    sub.status = 'past_due'
    sub.grace_until = sub.current_period_end + GRACE
    subscriber = db.session.get(User, sub.subscriber_id)
    creator = db.session.get(User, sub.creator_id)
    AuditLog.record(None, 'sub_past_due', target=sub,
                    grace_until=day(sub.grace_until))
    tell(subscriber, 'sub_past_due',
         'We could not charge your card for %s. Pay with another card by %s '
         'or the subscription ends.' % (creator.username,
                                        day(sub.grace_until)), creator)


def renew(sub, now):
    """An active subscription whose period is over: add the next period,
    fixed at the price of the tier it is for, and charge it. The price is the
    one in force when the period fell due (`start`), not when the job got to
    it, so a price edit made after that is not applied back in time. A period
    row that is already paid is the once-only guard: it is not charged
    again. A declined attempt makes the subscription past due, unless its
    grace period is already over: then there is nothing to wait for and it
    ends at once (`sub_ended` only, no past due notice)."""
    tier = next_tier(sub)
    start = sub.current_period_end
    period = db.session.scalar(sa.select(SubscriptionPeriod).where(
        SubscriptionPeriod.subscription_id == sub.id,
        SubscriptionPeriod.period_start == start))
    if period is None:
        period = SubscriptionPeriod(
            subscription_id=sub.id, period_start=start,
            period_end=start + PERIOD,
            amount_cents=price_for_new_subscriber(tier, start),
            status='unpaid', created_at=now)
        db.session.add(period)
        db.session.flush()
    elif period.status == 'paid':
        settle(sub, period, tier, card_on_file(sub), now)
        return 'renewed'
    if attempt(sub, period, tier, card_on_file(sub), now):
        return 'renewed'
    if sub.current_period_end + GRACE <= now:
        end(sub, now, 'unpaid')
        return 'ended'
    fail_first(sub)
    return 'past_due'


def retry_due(sub, period, now):
    """The job's hourly try at an overdue period with the card on file."""
    if (period.last_attempt_at is not None
            and now - period.last_attempt_at < RETRY_AFTER):
        return None
    tier = next_tier(sub)
    if attempt(sub, period, tier, card_on_file(sub), now):
        return 'recovered'
    return 'retried'


def step(sub, now):
    """Move one subscription as far as `now` asks. Returns what happened:
    renewed, past_due, recovered, retried or ended, or None for nothing."""
    if sub.status == 'active':
        if sub.current_period_end > now:
            return None
        if sub.cancel_at_period_end:
            end(sub, now, 'period_end')
            return 'ended'
        return renew(sub, now)
    if sub.status != 'past_due':
        return None
    if grace_end(sub) <= now:
        end(sub, now, 'unpaid')
        return 'ended'
    period = unpaid_period(sub)
    if period is None:
        return None
    return retry_due(sub, period, now)


def last_attempt():
    """The time of the latest attempt at the unpaid period of the subscription
    a query is about (NULL when there is none or it was never tried), as a
    correlated scalar subquery."""
    return (sa.select(sa.func.max(SubscriptionPeriod.last_attempt_at))
            .where(SubscriptionPeriod.subscription_id == Subscription.id,
                   SubscriptionPeriod.status == 'unpaid')
            .correlate(Subscription).scalar_subquery())


def due_page(now, after, limit):
    """Up to `limit` subscriptions the renewals job has to look at, the one
    that has waited longest first, as (due_at, id) pairs. When a subscription
    became due is the end of its period if it is active and the time of its
    latest attempt if it is past due, so the ones a run did not reach are
    first in the next, and one that was just tried goes to the back. `after`
    is the last pair of the page before (None for the first): the order is by
    (due_at, id), and the pair carries the due_at the row had when it was
    read, because processing moves it.

    What is due: an active subscription whose period is over, and a past due
    one whose grace period has passed (it is ended) or whose latest attempt is
    RETRY_AFTER old (it is tried again). A past due one tried more recently
    than that is left out here, in SQL, so the rows a run would only skip
    do not spend its time."""
    attempted = last_attempt()
    due_at = sa.case(
        (Subscription.status == 'active', Subscription.current_period_end),
        else_=sa.func.coalesce(attempted, Subscription.current_period_end))
    query = sa.select(due_at.label('due_at'), Subscription.id).where(sa.or_(
        sa.and_(Subscription.status == 'active',
                Subscription.current_period_end <= now),
        sa.and_(Subscription.status == 'past_due', sa.or_(
            Subscription.grace_until.is_(None),
            Subscription.grace_until <= now,
            attempted.is_(None),
            attempted <= now - RETRY_AFTER))))
    if after is not None:
        after_due, after_id = after
        query = query.where(sa.or_(
            due_at > after_due,
            sa.and_(due_at == after_due, Subscription.id > after_id)))
    rows = db.session.execute(
        query.order_by(due_at, Subscription.id).limit(limit)).all()
    return [(row.due_at, row.id) for row in rows]


def process_due(sub_id, now):
    """Move subscription `sub_id` with `step` and commit. Safe to repeat: the
    row is locked and looked at again, and a period that is paid is never
    charged again."""
    sub = locked_subscription(sub_id)
    if sub is None:
        return None
    outcome = step(sub, now)
    db.session.commit()
    return outcome


def paid_with(sub, card):
    """Whether the latest paid period of `sub` was paid with `card`."""
    return db.session.scalar(
        sa.select(Payment.payment_method_id)
        .join(SubscriptionPeriod, SubscriptionPeriod.payment_id == Payment.id)
        .where(SubscriptionPeriod.subscription_id == sub.id,
               SubscriptionPeriod.status == 'paid')
        .order_by(SubscriptionPeriod.period_start.desc())
        .limit(1)) == card.id


def retry(subscriber, sub_id, card_token, now=None):
    """Pay the overdue period of a past due subscription with the card
    `card_token`, which becomes the card on file. In time (before
    `grace_until`) the subscription is active again; a declined card is a 402
    and leaves it past due, with the attempt counted. An active subscription
    whose latest paid period was paid with this card is a replay: the
    subscription, nothing charged. That is a repeat of a retry that worked,
    and also the same call on a healthy subscription with the card it already
    pays with."""
    now = now or utcnow()
    card = cards.card_for(subscriber, card_token)
    sub = get_own(subscriber, sub_id, lock=True)
    if sub.status == 'active' and paid_with(sub, card):
        return sub
    if sub.status != 'past_due':
        raise CreatorError(409, _l('Nothing is overdue on this subscription.'))
    period = unpaid_period(sub)
    if grace_end(sub) <= now or period is None:
        raise CreatorError(409, _l(
            'The time to pay this subscription has passed.'))
    paid = attempt(sub, period, next_tier(sub), card, now)
    db.session.commit()
    if not paid:
        raise errors.declined()
    return sub
