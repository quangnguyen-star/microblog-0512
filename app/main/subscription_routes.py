"""The subscribe page of a creator and the page of the signed-in user's own
subscriptions, with the forms that change a tier, cancel and pay an overdue
period with a new card.

The services in app/creator own the rules and raise CreatorError (and the
payments core PaymentError); these routes show what the service says. A card
is chosen from the saved ones or typed once into the new-card fields, and a
declined card is a message with nothing created.
"""
from collections import defaultdict
from flask import abort, current_app, redirect, render_template, request, \
    url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db
from app.creator import subscriptions, tiers
from app.main import bp
from app.main.creator_web import (
    PERK_LABELS, card_token_from_form, day, expired_form, lost_a_race, refuse,
    saved_cards, say)
from app.main.forms import EmptyForm
from app.models import PaymentMethod, Subscription, Tier, User
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page
from app.services import RetryableError


def creator_or_404(username):
    return db.first_or_404(sa.select(User).where(User.username == username))


def tier_choices(creator, now):
    """The tiers `creator` offers a new subscriber, with the price they would
    pay now and the perks as words."""
    return [{
        'tier': tier,
        'price_cents': tiers.price_for_new_subscriber(tier, now),
        'perks': [PERK_LABELS[perk] for perk in tiers.tier_perks(tier)
                  if perk in PERK_LABELS],
    } for tier in tiers.tiers_of(creator)]


def retry_already_made(sub_id):
    """True when the signed-in user's subscription `sub_id` is active: a retry
    of it worked, so there is nothing overdue to pay."""
    return db.session.scalar(sa.select(Subscription.status).where(
        Subscription.id == sub_id,
        Subscription.subscriber_id == current_user.id)) == 'active'


def state_of(sub):
    """Which block of the subscriptions page `sub` is: cancelled, past_due,
    cancel_at_period_end (still active until the period ends) or active."""
    if sub.status == 'cancelled':
        return 'cancelled'
    if sub.status == 'past_due':
        return 'past_due'
    return 'cancel_at_period_end' if sub.cancel_at_period_end else 'active'


def move_choices(sub, tier_list, now):
    """The tiers an active subscription can move to, each with the price a
    change to it is made at and what is charged now: a tier that costs at
    least what the subscriber pays is charged the prorated difference at once
    (None for one that waits for the renewal)."""
    choices = []
    for tier in tier_list:
        if tier.id == sub.tier_id:
            continue
        price = tiers.price_for_new_subscriber(tier, now)
        choices.append({
            'tier': tier, 'price_cents': price,
            'charge_cents': None if price < sub.price_cents
            else subscriptions.prorated(price - sub.price_cents, sub, now)})
    return choices


def subscription_rows(subs, now):
    """What the page shows for each of `subs`, with the creators, their tiers
    and the cards they name read in three queries."""
    creators = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_({s.creator_id for s in subs})))}
    offered = defaultdict(list)
    for tier in db.session.scalars(
            sa.select(Tier).where(Tier.creator_id.in_(set(creators)))
            .order_by(Tier.position, Tier.id)):
        offered[tier.creator_id].append(tier)
    by_id = {tier.id: tier for rows in offered.values() for tier in rows}
    last4 = dict(db.session.execute(
        sa.select(PaymentMethod.id, PaymentMethod.last4).where(
            PaymentMethod.id.in_(
                {s.payment_method_id for s in subs if s.payment_method_id})
        )).all())
    return [{
        'sub': sub,
        'state': state_of(sub),
        'creator': creators[sub.creator_id],
        'tier': by_id.get(sub.tier_id),
        'pending_tier': by_id.get(sub.pending_tier_id),
        'other_tiers': (move_choices(sub, offered[sub.creator_id], now)
                        if state_of(sub) == 'active' else []),
        'last4': last4.get(sub.payment_method_id),
    } for sub in subs]


@bp.route('/user/<username>/subscribe')
@login_required
def subscribe(username):
    creator = creator_or_404(username)
    own_page = creator.id == current_user.id
    choices = [] if not creator.is_creator else tier_choices(
        creator, utcnow())
    live_id = (None if own_page else subscriptions.live_subscription_id(
        current_user.id, creator.id))
    offered_ids = [choice['tier'].id for choice in choices]
    wanted = request.args.get('tier', type=int)
    selected_id = wanted if wanted in offered_ids else next(
        iter(offered_ids), None)
    return render_template(
        'creator/subscribe.html', title=_('Subscribe to %(name)s',
                                          name=creator.username),
        creator=creator, choices=choices, own_page=own_page, live_id=live_id,
        selected_id=selected_id,
        cards=saved_cards(current_user), form=EmptyForm())


@bp.route('/user/<username>/subscribe', methods=['POST'])
@login_required
def create_subscription(username):
    creator = creator_or_404(username)
    back = url_for('main.subscribe', username=username)
    if expired_form():
        return redirect(back)
    tier_id = request.form.get('tier_id', type=int)
    if tier_id is None:
        say(_('Choose a tier.'))
        return redirect(back)
    if not subscriptions.is_id(tier_id):
        abort(404)
    tier = db.session.get(Tier, tier_id)
    if tier is None or tier.creator_id != creator.id:
        abort(404)
    shown = request.form.get('price_%d' % tier_id, type=int)
    try:
        if shown is None:
            raise subscriptions.price_changed(
                tier, tiers.price_for_new_subscriber(tier, utcnow()))
        subscriptions.subscribe(current_user, creator.id, tier_id,
                                card_token_from_form(current_user),
                                expected_price=shown)
    except RetryableError as error:
        return refuse(error, back)
    say(_('You are subscribed to %(name)s.', name=username))
    return redirect(url_for('main.my_subscriptions'))


@bp.route('/subscriptions')
@login_required
def my_subscriptions():
    page = requested_page()
    resources = db.paginate(
        sa.select(Subscription)
        .where(Subscription.subscriber_id == current_user.id)
        .order_by(Subscription.created_at.desc(), Subscription.id.desc()),
        page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    redirected = last_page_redirect('main.my_subscriptions', page,
                                    resources.total)
    if redirected is not None:
        return redirected
    return render_template(
        'creator/subscriptions.html', title=_('Your subscriptions'),
        rows=subscription_rows(resources.items, utcnow()),
        cards=saved_cards(current_user),
        form=EmptyForm(),
        next_url=(url_for('main.my_subscriptions', page=resources.next_num)
                  if resources.has_next else None),
        prev_url=(url_for('main.my_subscriptions', page=resources.prev_num)
                  if resources.has_prev else None),
        newer_label=_('Newer subscriptions'),
        older_label=_('Older subscriptions'))


def change_already_made(sub, tier_id):
    """What to tell a subscriber whose change to `tier_id` was made already:
    the form was sent a second time. None when it was not made, so the service
    decides."""
    if sub.status != 'active' or sub.cancel_at_period_end:
        return None
    tier = db.session.get(Tier, tier_id)
    name = '' if tier is None else tier.name
    if sub.tier_id == tier_id and sub.pending_tier_id is None:
        return _('That change was already made: you are on %(tier)s.',
                 tier=name)
    if sub.pending_tier_id == tier_id:
        return _('That change was already made: you move to %(tier)s at your '
                 'next renewal.', tier=name)
    return None


@bp.route('/subscriptions/<int:sub_id>/tier', methods=['POST'])
@login_required
def change_subscription(sub_id):
    back = url_for('main.my_subscriptions')
    tier_id = request.form.get('tier_id', type=int)
    try:
        subscriptions.check_id(sub_id)
        if expired_form():
            return redirect(back)
        if tier_id is None:
            say(_('Choose a tier.'))
            return redirect(back)
        if not subscriptions.is_id(tier_id):
            abort(404)
        sub = subscriptions.get_own(current_user, sub_id)
        replayed = change_already_made(sub, tier_id)
        if replayed is not None:
            say(replayed)
            return redirect(back)
        shown = request.form.get('price_%d' % tier_id, type=int)
        tier = db.session.get(Tier, tier_id)
        if shown is None and tier is not None \
                and tier.creator_id == sub.creator_id:
            raise subscriptions.price_changed(
                tier, tiers.price_for_new_subscriber(tier, utcnow()))
        sub = subscriptions.change_tier(current_user, sub_id, tier_id,
                                        expected_price=shown)
    except RetryableError as error:
        return refuse(error, back)
    name = '' if tier is None else tier.name
    if sub.pending_tier_id == tier_id:
        say(_('You will move to %(tier)s at your next renewal.', tier=name))
    else:
        say(_('You are now on %(tier)s.', tier=name))
    return redirect(back)


@bp.route('/subscriptions/<int:sub_id>/cancel', methods=['POST'])
@login_required
def cancel_subscription(sub_id):
    back = url_for('main.my_subscriptions')
    try:
        subscriptions.check_id(sub_id)
        if expired_form():
            return redirect(back)
        sub = subscriptions.get_own(current_user, sub_id)
        if sub.status == 'cancelled' or sub.cancel_at_period_end:
            say(_('That subscription was already cancelled.'))
            return redirect(back)
        sub = subscriptions.cancel(current_user, sub_id)
    except RetryableError as error:
        return refuse(error, back)
    if sub.status == 'cancelled':
        say(_('Your subscription has ended.'))
    else:
        say(_('Your subscription will end on %(day)s. You keep access until '
              'then.', day=day(sub.current_period_end)))
    return redirect(back)


@bp.route('/subscriptions/<int:sub_id>/retry', methods=['POST'])
@login_required
def retry_subscription(sub_id):
    back = url_for('main.my_subscriptions')
    try:
        subscriptions.check_id(sub_id)
        if expired_form():
            return redirect(back)
        subscriptions.get_own(current_user, sub_id)
        if retry_already_made(sub_id):
            say(_('That payment was already made: your subscription is '
                  'active.'))
            return redirect(back)
        subscriptions.retry(current_user, sub_id,
                            card_token_from_form(current_user))
    except RetryableError as error:
        if lost_a_race(error, lambda: retry_already_made(sub_id)):
            say(_('That payment was already made: your subscription is '
                  'active.'))
            return redirect(back)
        return refuse(error, back)
    say(_('Your payment went through and your subscription is active again.'))
    return redirect(back)
