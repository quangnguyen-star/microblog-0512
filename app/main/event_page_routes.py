"""The page of one event: who answered, the host actions and the calendar
file."""
from flask import Response, abort, flash, redirect, render_template, request, \
    url_for
from flask_babel import _
from flask_login import current_user, login_required
from app.api.bookmarks import MAX_POST_ID
from app.countries import country_name
from app.events import EventError, effective_status
from app.events.service import (
    cancel_event, delete_event, get_event_for, get_rsvp, going_users,
    is_host, publish_event, rsvp_counts, set_rsvp, waitlist_position)
from app.holidays import holiday_message
from app.ics import build_ics
from app.main import bp
from app.main.forms import EmptyForm

TIME_FORMAT = '%Y-%m-%d %H:%M'
CLOCK_FORMAT = '%H:%M'


def status_labels():
    return {
        'draft': _('Draft'),
        'published': _('Published'),
        'cancelled': _('Cancelled'),
        'ended': _('Ended'),
    }


def banner_of(status):
    """The sentence above an event that takes no answers, or None."""
    return {
        'draft': _('This is a draft. Only the hosts can see it.'),
        'cancelled': _('This event was cancelled.'),
        'ended': _('This event has ended.'),
    }.get(status)


def when_of(event):
    start = event.starts_at.strftime(TIME_FORMAT)
    if event.end_explicit:
        return _('%(start)s UTC to %(end)s UTC', start=start,
                 end=event.ends_at.strftime(CLOCK_FORMAT))
    return _('%(start)s UTC', start=start)


def country_of(event):
    """The country name, the code when the name is not known, None when the
    event has no country."""
    if not event.country:
        return None
    return country_name(event.country) or event.country


def answer_of(event):
    """The viewer's answer as (sentence, status), the status None when they
    have not answered."""
    rsvp = get_rsvp(current_user, event)
    if rsvp is None:
        return _('You have not answered.'), None
    if rsvp.status == 'waitlist':
        return (_('Waitlisted (position %(position)d)',
                  position=waitlist_position(event, current_user)),
                rsvp.status)
    return {
        'going': _('Going'),
        'maybe': _('Maybe'),
        'not_going': _('Not going'),
    }[rsvp.status], rsvp.status


def visible_event(event_id):
    """The event, or the 404 for an unknown one, an id no row can have and
    someone else's draft."""
    if not 0 < event_id <= MAX_POST_ID:
        abort(404)
    try:
        return get_event_for(current_user, event_id)
    except EventError as error:
        abort(error.status)


def refuse(error, page_url):
    """403 and 404 are error pages; a 400 or a 409 is said on the event
    page, so a refused action is never a 500."""
    if error.status in (400, 409):
        flash(str(error.message), 'danger')
        return redirect(page_url)
    abort(error.status)


def act(event_id, perform, done, leave='main.event_page'):
    """Run one POST action of the event page and answer it.

    `perform(user, event)` is a service call. After it succeeds the page
    flashes `done` and redirects to the `leave` endpoint.
    """
    event = visible_event(event_id)
    page_url = url_for('main.event_page', event_id=event.id)
    if not EmptyForm().validate_on_submit():
        flash(_('Your request could not be completed. Please try again.'),
              'danger')
        return redirect(page_url)
    try:
        perform(current_user, event)
    except EventError as error:
        return refuse(error, page_url)
    flash(done)
    if leave == 'main.event_page':
        return redirect(page_url)
    return redirect(url_for(leave))


@bp.route('/events/<int:event_id>')
@login_required
def event_page(event_id):
    event = visible_event(event_id)
    status = effective_status(event)
    hosting = is_host(current_user, event)
    creating = current_user.id == event.creator_id
    editable = status in ('draft', 'published')
    answer_text, answer_status = answer_of(event)
    return render_template(
        'events/show.html', title=event.title, event=event,
        status=status, status_label=status_labels()[status],
        banner=banner_of(status), when=when_of(event),
        country=country_of(event),
        holiday=holiday_message(event.starts_at.date(), event.country),
        cohosts=sorted(event.cohosts, key=lambda user: user.username),
        counts=rsvp_counts(event), going=going_users(event),
        answer_text=answer_text, answer_status=answer_status,
        can_answer=status == 'published',
        can_edit=hosting and editable,
        can_publish=hosting and status == 'draft',
        can_cancel=creating and status == 'published',
        can_delete=creating and status in ('draft', 'cancelled'),
        form=EmptyForm())


@bp.route('/events/<int:event_id>/rsvp', methods=['POST'])
@login_required
def event_rsvp(event_id):
    return act(
        event_id,
        lambda user, event: set_rsvp(user, event, request.form.get('status')),
        _('Your answer was saved.'))


@bp.route('/events/<int:event_id>/publish', methods=['POST'])
@login_required
def event_publish(event_id):
    return act(event_id, publish_event, _('Event published.'))


@bp.route('/events/<int:event_id>/cancel', methods=['POST'])
@login_required
def event_cancel(event_id):
    return act(event_id, cancel_event, _('Event cancelled.'))


@bp.route('/events/<int:event_id>/delete', methods=['POST'])
@login_required
def event_delete(event_id):
    return act(event_id, delete_event, _('Event deleted.'),
               leave='main.events')


@bp.route('/events/<int:event_id>/event.ics')
@login_required
def event_ics(event_id):
    event = visible_event(event_id)
    response = Response(build_ics(event), mimetype='text/calendar')
    response.headers['Content-Disposition'] = (
        'attachment; filename="event-%d.ics"' % event.id)
    return response
