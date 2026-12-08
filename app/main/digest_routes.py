"""The digest's pages: the links in the email, which anyone with the token can
open, the settings section, and the figures of a week for admins."""
import base64
import re
from flask import abort, flash, make_response, redirect, render_template, \
    request, url_for, Response
from flask_babel import _
from flask_login import current_user, login_required
from werkzeug.urls import iri_to_uri
from app import db
from app.digest import DigestError, tracking
from app.digest.preferences import (
    WEEKDAYS, digest_settings, selected_timezone, timezone_choices,
    update_digest_settings)
from app.digest.report import (
    current_week, neighbour_week, requested_week, week_report)
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import admin_required
from app.models import User

# A 1x1 transparent GIF, the open pixel.
PIXEL = base64.b64decode(
    'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7')
# What secrets.token_urlsafe makes, within the 64 characters the column
# holds. Anything else names no digest, and is not sent to the database.
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,64}')


def token_or_404(token):
    if not TOKEN.fullmatch(token):
        abort(404)
    return token


def digest_form():
    """What the digest settings section shows for the signed-in user: the
    current settings and the choices of the day and time zone fields. A stored
    time zone that is not a name pytz knows is shown as UTC, which is the
    clock the digest job reads it as, so saving the day alone does not turn
    it into whatever zone the browser would have preselected."""
    settings = digest_settings(current_user)
    timezone = selected_timezone(settings['timezone'])
    return dict(settings, timezone=timezone,
                days=list(enumerate(WEEKDAYS, 1)),
                timezones=timezone_choices(timezone))


@bp.app_context_processor
def inject_digest_helpers():
    return {'digest_form': digest_form}


def changes_from(form):
    """The settings a submitted form asks for. An unticked box is absent from
    the form, so it means off; a day that is not a whole number is passed on
    as it came, for the service to refuse."""
    day = form.get('day', '')
    try:
        day = int(day)
    except ValueError:
        pass
    return {'enabled': 'enabled' in form, 'day': day,
            'timezone': form.get('timezone', '')}


@bp.route('/settings/digest', methods=['POST'])
@login_required
def settings_digest():
    if not EmptyForm().validate_on_submit():
        flash(_('Your digest settings could not be saved. '
                'Please try again.'))
    else:
        try:
            update_digest_settings(current_user, changes_from(request.form))
        except DigestError as error:
            flash(str(error.message))
        else:
            flash(_('Your digest settings are saved.'))
    return redirect(url_for('main.settings'))


def is_probe():
    """A request that asks where a link goes or whether a pixel is there, and
    is not a reader doing it: a HEAD, which mail security scanners send, or
    the prefetch of a browser. It gets the answer of a GET and changes
    nothing."""
    if request.method == 'HEAD':
        return True
    return any('prefetch' in request.headers.get(name, '').lower()
               for name in ('Purpose', 'Sec-Purpose'))


@bp.route('/d/<token>/<int:n>')
def digest_click(token, n):
    """Count a click on link `n` of a digest and go to where it points. It
    needs no sign-in: the token in the address is the reader's. The address
    is checked before anything is written, and the click is kept once the
    response exists, so a link that cannot be sent is a 404 and no click."""
    found = tracking.find_link(token_or_404(token), n)
    if found is None:
        abort(404)
    digest, link = found
    try:
        location = iri_to_uri(link.url)
    except ValueError:
        abort(404)
    response = redirect(location)
    if not is_probe():
        tracking.count_click(digest, n)
    return response


@bp.route('/d/<token>/open.gif')
def digest_open(token):
    """The pixel at the end of the email: a first fetch is the digest being
    opened."""
    token = token_or_404(token)
    if is_probe():
        known = tracking.digest_of(token) is not None
    else:
        known = tracking.record_open(token)
    if not known:
        abort(404)
    response = Response(PIXEL, mimetype='image/gif')
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/d/<token>/unsubscribe', methods=['GET', 'POST'])
def digest_unsubscribe(token):
    """Turn the digest off for whoever it was sent to, without signing in and
    however old the digest is. A GET only shows the page with the button:
    mail scanners and link previews fetch every link of a message, and one
    that unsubscribed on a GET would unsubscribe readers who never clicked.
    The POST is the unsubscribe, sent by the button of that page with the
    CSRF token of the session the page started, and it needs no sign-in: the
    token in the address is the credential."""
    digest = tracking.digest_of(token_or_404(token))
    if digest is None:
        abort(404)
    if request.method == 'POST':
        if not tracking.unsubscribe(token):
            abort(404)
        just_now, subscribed = True, False
    else:
        just_now = False
        reader = db.session.get(User, digest.user_id)
        subscribed = bool(reader and reader.digest_enabled)
    response = make_response(render_template(
        'digest/unsubscribe.html', title=_('Weekly digest'), token=token,
        subscribed=subscribed, just_now=just_now, form=EmptyForm()))
    response.headers['Cache-Control'] = 'no-store'
    # Nothing leaves the site with the token in its address, but the button's
    # own POST still sends the page as its referrer, which the CSRF check
    # reads over HTTPS.
    response.headers['Referrer-Policy'] = 'same-origin'
    return response


@bp.route('/admin/digest')
@admin_required
def admin_digest():
    """The figures of one ISO week of digests, this week unless `week` names
    another. A week that is not one answers 400 with this week's figures
    under the message."""
    week = requested_week(request.args)
    status = 200
    error = None
    try:
        report = week_report(week)
    except DigestError as refusal:
        status, error = 400, str(refusal.message)
        report = week_report()
    return render_template(
        'admin/digest.html', title=_('Weekly digest'), report=report,
        error=error, this_week=current_week(),
        previous_week=neighbour_week(report['week'], -1),
        next_week=neighbour_week(report['week'], 1)), status
