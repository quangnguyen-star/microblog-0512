"""The brand's home page: apply to be a brand, top up the balance and see the
campaigns, and the admin page that approves or rejects an application.

The campaign, offer and marketplace pages are in the sponsor_*_routes modules
next to this one; the services in app/sponsor decide everything.
"""
import secrets
import sqlalchemy as sa
from flask import redirect, render_template, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
from app import db
from app.main import bp
from app.main.sponsor_web import (
    acting_user, admin_page, attempt, brand_page, checked_id, dollars,
    form_is_valid, money_field, page_of, say, whole_field)
from app.models import Campaign, Offer, User
from app.payments import PaymentError, cards, provider
from app.sponsor import SponsorError, brands, budget, campaigns
from app.sponsor.rules import (
    BRAND_NAME_MAX, TOPUP_MAX_CENTS, TOPUP_MIN_CENTS)

# The offers a brand has waiting for its approval that its home page lists.
WAITING_MAX = 20


def waiting_posts(brand):
    """The submitted posts of `brand` that wait for its approval, oldest
    first, as (offer, campaign name, creator username)."""
    rows = db.session.execute(
        sa.select(Offer, Campaign.name, User.username)
        .join(Campaign, Campaign.id == Offer.campaign_id)
        .join(User, User.id == Offer.creator_id)
        .where(Offer.brand_id == brand.id, Offer.status == 'submitted')
        .order_by(Offer.id).limit(WAITING_MAX))
    return [(offer, name, username) for offer, name, username in rows]


@bp.route('/brand')
@login_required
def brand():
    context = {'title': _('Brand'), 'status': current_user.brand_status,
               'name_max': BRAND_NAME_MAX}
    if current_user.brand_status == 'approved':
        brand_user = acting_user()
        items, prev_url, next_url = page_of(
            campaigns.campaigns_query(brand_user))
        context.update(
            balance_cents=budget.balance(brand_user),
            campaigns=items.items, prev_url=prev_url, next_url=next_url,
            waiting=waiting_posts(brand_user),
            topup_key=secrets.token_hex(16),
            topup_low=TOPUP_MIN_CENTS // 100,
            topup_high=TOPUP_MAX_CENTS // 100)
    return render_template('sponsor/brand.html', **context)


@bp.route('/brand/apply', methods=['POST'])
@login_required
def brand_apply():
    if form_is_valid():
        name = request.form.get('brand_name', '')
        user, error = attempt(brands.apply, acting_user(), name)
        say(error or _('Your application was sent. An admin will decide it.'),
            'danger' if error else 'info')
    return redirect(url_for('main.brand'))


def top_up_key(value):
    """The hidden key of the top-up form. A blank or changed one is a message
    about the form, not about an API header."""
    try:
        return budget.clean_key(value)
    except SponsorError:
        raise SponsorError(400, _(
            'This form has no valid key. Reload the page to get a new form '
            'and try again.')) from None


def earlier_top_up(user_id, key, cents):
    """What an earlier submit of the form with `key` did: 'same' when a top-up
    of `cents` went through, 'other' when one of another amount did, and None
    when nothing went through under the key. The group is the key
    budget.topup charges under."""
    paid = provider.payment_for('topup:%d:%s' % (user_id, key))
    if (paid is None or paid.kind != 'topup' or paid.user_id != user_id
            or paid.status != 'succeeded'):
        return None
    return 'same' if paid.amount_cents == cents else 'other'


def other_amount():
    return SponsorError(409, _(
        'That form was already used for a top-up of a different amount. '
        'Reload the page to get a new form.'))


@bp.route('/brand/topup', methods=['POST'])
@brand_page
def brand_topup():
    """Charge a test card for the amount and credit the brand's balance. The
    card number goes to the provider once and is kept nowhere; the form's
    hidden key makes a repeated submission one charge. A second submission of
    a top-up that went through, even one that raced the first, is told so and
    neither tokenizes the card again nor saves another one; one with another
    amount under the same key is refused before the card is read."""
    if not form_is_valid():
        return redirect(url_for('main.brand'))
    form = request.form
    user = acting_user()
    user_id = user.id

    def top_up():
        cents = money_field(form.get('amount'), TOPUP_MIN_CENTS,
                            TOPUP_MAX_CENTS, _('A top-up'))
        key = top_up_key(form.get('key'))
        earlier = earlier_top_up(user_id, key, cents)
        if earlier == 'same':
            return cents, budget.balance(user), True
        if earlier == 'other':
            raise other_amount()
        card = cards.add_card(
            user, form.get('card_number', ''),
            whole_field(form.get('exp_month'), _('The expiry month')),
            whole_field(form.get('exp_year'), _('The expiry year')),
            form.get('cvc', ''))
        try:
            return cents, budget.topup(user, cents, card.token, key), False
        except PaymentError as error:
            if error.status != 409:
                raise
            # The key is taken: a submit that ran at the same time may have
            # won it. Look again in a new transaction, without the card this
            # try added.
            db.session.rollback()
            earlier = earlier_top_up(user_id, key, cents)
            if earlier == 'same':
                return cents, budget.balance(user), True
            if earlier == 'other':
                raise other_amount() from None
            raise
    result, error = attempt(top_up)
    if error:
        say(error, 'danger')
    else:
        cents, balance, repeated = result
        say(_('That top-up was already added. Your balance is %(balance)s.',
              balance=dollars(balance)) if repeated
            else _('Added %(amount)s. Your balance is %(balance)s.',
                   amount=dollars(cents), balance=dollars(balance)))
    return redirect(url_for('main.brand'))


@bp.route('/admin/brands')
@admin_page
def admin_brands():
    pending = db.session.scalars(
        sa.select(User).where(User.brand_status == 'pending')
        .order_by(User.id)).all()
    return render_template('sponsor/admin_brands.html',
                           title=_('Brand applications'), pending=pending)


@bp.route('/admin/brands/<int:brand_id>/<any(approve,reject):action>',
          methods=['POST'])
@admin_page
def admin_decide_brand(brand_id, action):
    checked_id(brand_id)
    if form_is_valid():
        decide = brands.approve if action == 'approve' else brands.reject
        brand, error = attempt(decide, acting_user(), brand_id)
        if error:
            say(error, 'danger')
        else:
            say(_('%(name)s was approved.', name=brand.brand_name)
                if action == 'approve'
                else _('%(name)s was rejected.', name=brand.brand_name))
    return redirect(url_for('main.admin_brands'))
