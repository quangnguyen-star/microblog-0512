"""What the creator web pages share: the answer to a refused request, the card
a payment form pays with, and the filters that print money and dates.

The services in app/creator and app/payments own the rules and raise a
RetryableError (CreatorError or PaymentError). A page shows what the service
says: a 404 is a 404 and anything else is a message on the page the form came
from. A card number is read once, here, and handed to the payments core; it is
never put back into a page, because a refused form redirects instead of
rendering again.
"""
from functools import wraps
from flask import abort, current_app, flash, redirect, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from flask_wtf.csrf import generate_csrf, validate_csrf
import sqlalchemy as sa
from wtforms.validators import ValidationError
from app import db
from app.creator import CreatorError
from app.main import bp
from app.main.forms import EmptyForm
from app.models import PaymentMethod
from app.payments import cards
from app.roles import is_creator

FORM_EXPIRED = _l('The form has expired. Reload the page and try again.')
PERK_LABELS = {
    'subscriber_posts': _l('Posts that only subscribers can read'),
    'badge': _l("A badge next to the subscriber's name"),
    'dms_open': _l('Direct messages open to the creator'),
}


@bp.app_template_filter('money')
def money(cents):
    """Integer cents as dollars: 1250 is $12.50."""
    if cents < 0:
        return '-$%d.%02d' % divmod(-cents, 100)
    return '$%d.%02d' % divmod(cents, 100)


@bp.app_template_filter('day')
def day(moment):
    """A moment as its UTC calendar day, which a page can print as it is."""
    return '' if moment is None else moment.strftime('%Y-%m-%d')


def say(message):
    """Flash `message`, which may be lazy: the session cannot hold one."""
    flash(str(message))


def expired_form():
    """True, with the message flashed, when the CSRF token of the submitted
    form is no longer good."""
    if EmptyForm().validate_on_submit():
        return False
    say(FORM_EXPIRED)
    return True


def csrf_enabled():
    return current_app.config.get('WTF_CSRF_ENABLED', True)


def script_csrf_token():
    """The token a page hands to a script that posts JSON, which has no form
    to carry it: the script sends it back as the X-CSRFToken header. Empty
    when CSRF checks are switched off."""
    return generate_csrf() if csrf_enabled() else ''


def script_csrf_ok():
    """True when a JSON request may go on: CSRF checks are off, or its
    X-CSRFToken header holds a token that is good for this session."""
    if not csrf_enabled():
        return True
    try:
        validate_csrf(request.headers.get('X-CSRFToken'))
    except ValidationError:
        return False
    return True


def refuse(error, back):
    """Answer a service refusal on a form: roll back whatever the request
    staged (a card added a moment ago included, so a refused payment creates
    nothing), then a 403 or 404 is an error page and anything else a message
    on the page `back`."""
    db.session.rollback()
    if error.status in (403, 404):
        abort(error.status)
    say(error.message)
    return redirect(back)


def lost_a_race(error, already_done):
    """True when `error` is a 409 and, seen again from a clean transaction,
    the work is already done: two copies of one form reached the server
    together and the other one won, so this one met its result. It rolls back
    first, which drops what this request staged, and `already_done` is asked
    afterwards, so it reads what the winner committed."""
    if error.status != 409:
        return False
    db.session.rollback()
    return already_done()


def creator_page(view):
    """A page for a user with Creator mode on; anyone else is sent to the page
    that turns it on."""
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not is_creator(current_user):
            say(_('Turn on Creator mode to use this page.'))
            return redirect(url_for('main.creator'))
        return view(*args, **kwargs)
    return wrapped


def saved_cards(user):
    """The cards `user` has on file, newest first."""
    return db.session.scalars(
        sa.select(PaymentMethod)
        .where(PaymentMethod.user_id == user.id,
               PaymentMethod.deleted_at.is_(None))
        .order_by(PaymentMethod.id.desc())).all()


def card_token_from_form(user):
    """The provider token of the card the submitted form pays with. A number
    typed into the new-card fields is a new card, which is added; otherwise it
    is the saved card the form chose. Neither is a 400. Nothing here commits:
    the payment that follows does, and a refusal rolls the new card back."""
    number = request.form.get('card_number', '').strip()
    if number:
        return cards.add_card(
            user, number, request.form.get('exp_month'),
            request.form.get('exp_year'), request.form.get('cvc')).token
    token = request.form.get('card_token', '').strip()
    if not token:
        raise CreatorError(400, _l('Choose a saved card or enter a new one.'))
    return cards.card_for(user, token).token
