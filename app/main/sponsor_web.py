"""What the sponsored web pages share: who may open a page, how a form's money
and ids are read, and how a refusal of a service reaches the person.

The services in app/sponsor own every rule and raise SponsorError (or
PaymentError for a card); the pages only read the form, call them and show what
they say. A page whose own id is not there is a 404; any refusal of a
service, a record that is gone included, is a message on the page.
"""
import re
from functools import wraps
from flask import abort, current_app, flash, render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from app import db
from app.main import bp
from app.main.forms import EmptyForm
from app.payments import PaymentError
from app.pagination import requested_page
from app.payments.ledger import MAX_ROW_ID
from app.roles import is_approved_brand, is_creator
from app.sponsor import SponsorError

FORM_EXPIRED = _l('The form has expired. Reload the page and try again.')
AMOUNT_PATTERN = re.compile(r'[0-9]{1,9}(\.[0-9]{1,2})?')
WHOLE_PATTERN = re.compile(r'[0-9]{1,9}')
# The query keys a list page carries from one page to the next. Any other key
# is dropped: url_for reads names such as _scheme and _anchor as options.
PAGE_KEYS = ('topic', 'campaign', 'status')


def acting_user():
    """The signed-in user itself, which is what a service takes, not the proxy
    `current_user` is."""
    return current_user._get_current_object()


def checked_id(value):
    """An id the database cannot hold is a 404, like one that does not
    exist."""
    if not 0 < value <= MAX_ROW_ID:
        abort(404)
    return value


def form_id(name):
    """The id a form field carries: a 400 when it is not a number and a 404
    when no row can have it."""
    value = request.form.get(name, type=int)
    if value is None:
        abort(400)
    return checked_id(value)


def role_page(has_role, message):
    """A decorator for a page that needs a signed-in user `has_role` accepts.
    Anyone else gets a page that says why, with the status 403, not the bare
    page abort(403) renders."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not has_role(current_user):
                return render_template(
                    'sponsor/denied.html', title=_('Not allowed'),
                    message=message), 403
            return view(*args, **kwargs)
        return wrapped
    return decorator


brand_page = role_page(
    is_approved_brand, _l('Only a brand an admin has approved can open this '
                          'page.'))
creator_page = role_page(
    is_creator, _l('Turn on Creator mode to open this page.'))
admin_page = role_page(
    lambda user: user.is_admin, _l('Only an admin can open this page.'))


def say(message, category='info'):
    """Flash `message`, which may be lazy: the session cannot hold one."""
    flash(str(message), category)


def form_is_valid():
    """True for a POST that carries a valid CSRF token; otherwise it says the
    form expired."""
    if EmptyForm().validate_on_submit():
        return True
    say(FORM_EXPIRED, 'danger')
    return False


def attempt(action, *args, **kwargs):
    """Run the service call `action` and commit. Returns (result, None), or
    (None, message) when the service refused: nothing it staged is kept. A
    404 of the service is a message like any other, so a stale list says that
    what it names is gone and leads back to the page the caller picks. A page
    whose own id is in the URL checks it first (`campaign_or_404`), and that
    is an error page."""
    try:
        result = action(*args, **kwargs)
        db.session.commit()
    except (SponsorError, PaymentError) as error:
        db.session.rollback()
        return None, str(error.message)
    return result, None


def money_field(text, low, high, what):
    """Dollars typed as 250 or 250.50, as whole cents between `low` and
    `high` cents. A SponsorError (400) says what is wrong in dollars."""
    text = (text or '').strip()
    if not AMOUNT_PATTERN.fullmatch(text):
        raise SponsorError(400, _l(
            '%(what)s is an amount in dollars, like 250 or 250.50.',
            what=what))
    whole, _point, fraction = text.partition('.')
    cents = int(whole) * 100 + int((fraction + '00')[:2])
    if not low <= cents <= high:
        raise SponsorError(400, _l(
            '%(what)s is from $%(low)s to $%(high)s.', what=what,
            low=dollars_of(low), high=dollars_of(high)))
    return cents


def whole_field(text, what):
    """A whole number typed in a form, or a SponsorError (400)."""
    text = (text or '').strip()
    if not WHOLE_PATTERN.fullmatch(text):
        raise SponsorError(400, _l('%(what)s is a whole number.', what=what))
    return int(text)


def dollars_of(cents):
    """`cents` as dollars with thousands separators: 1255 as 12.55 and
    5000000 as 50,000.00."""
    sign = '-' if cents < 0 else ''
    whole, rest = divmod(abs(cents), 100)
    return '%s%s.%02d' % (sign, format(whole, ','), rest)


@bp.app_template_filter('dollars')
def dollars(cents):
    """Whole cents as $12.55 on a page."""
    return '$' + dollars_of(cents)


def page_of(query):
    """The page of `query` the request asks for, and the links to the pages
    before and after it, for _pagination.html."""
    page = requested_page()
    items = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    values = {key: request.args.getlist(key) for key in PAGE_KEYS
              if key in request.args}
    prev_url = (url_for(request.endpoint, **request.view_args, **values,
                        page=items.prev_num) if items.has_prev else None)
    next_url = (url_for(request.endpoint, **request.view_args, **values,
                        page=items.next_num) if items.has_next else None)
    return items, prev_url, next_url
