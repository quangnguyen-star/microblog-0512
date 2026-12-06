"""Routes for the events list, the event form and the holiday lookup behind
the form."""
from datetime import datetime
from flask import abort, current_app, flash, jsonify, redirect, \
    render_template, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
from app import countries, db, holidays
from app.events import EventError, effective_status
from app.events.rules import DESCRIPTION_MAX, MAX_COHOSTS
from app.events.service import (
    DATE_PATTERN, create_event, current_fields, get_event_for, is_host,
    my_drafts, publish_event, update_event, visible_events_query)
from app.main import bp
from app.main.event_forms import EventForm
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page

FORM_FIELDS = ('title', 'description', 'date', 'start_time', 'end_time',
               'place', 'capacity')


def event_page_url(event):
    return url_for('main.event_page', event_id=event.id)


def event_failure(error, event):
    """403 and 404 are error pages; a 409 is said on the event page."""
    if error.status == 409:
        flash(str(error.message), 'danger')
        return redirect(event_page_url(event))
    abort(error.status)


def holiday_line(day_text, country):
    """The sentence for a date typed as YYYY-MM-DD and a country code, or
    None when either is missing or wrong or the day is no holiday."""
    if not isinstance(day_text, str) or not isinstance(country, str):
        return None
    day_text = day_text.strip()
    country = country.strip()
    if not DATE_PATTERN.fullmatch(day_text) \
            or not holidays.valid_country(country):
        return None
    try:
        day = datetime.strptime(day_text, '%Y-%m-%d').date()
    except ValueError:
        return None
    return holidays.holiday_message(day, country)


@bp.route('/events')
@login_required
def events():
    country = request.args.get('country', '').strip().upper()
    going = request.args.get('going') == '1'
    filters = {'country': country or None, 'going': 1 if going else None}
    now = utcnow()
    page = requested_page()
    rows = db.paginate(
        visible_events_query(current_user, country=country, going=going,
                             now=now),
        page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    out_of_range = last_page_redirect('main.events', page, rows.total,
                                      **filters)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.events', page=rows.next_num, **filters) \
        if rows.has_next else None
    prev_url = url_for('main.events', page=rows.prev_num, **filters) \
        if rows.has_prev else None
    available = countries.get_countries()
    return render_template(
        'events/index.html', title=_('Events'), events=rows.items,
        ended_ids={event.id for event in rows.items
                   if effective_status(event, now) == 'ended'},
        drafts=my_drafts(current_user), country_options=available,
        country_names=dict(available or ()), country=country, going=going,
        next_url=next_url, prev_url=prev_url,
        newer_label=_('Newer events'), older_label=_('Older events'))


@bp.route('/events/holiday')
@login_required
def event_holiday():
    return jsonify(message=holiday_line(request.args.get('date'),
                                        request.args.get('country')))


@bp.route('/events/new', methods=['GET', 'POST'])
@login_required
def event_new():
    return handle_event_form(None)


@bp.route('/events/<int:event_id>/edit', methods=['GET', 'POST'])
@login_required
def event_edit(event_id):
    try:
        event = get_event_for(current_user, event_id)
    except EventError as error:
        abort(error.status)
    if not is_host(current_user, event):
        abort(403)
    if effective_status(event) not in ('draft', 'published'):
        flash(_('This event can no longer be changed.'), 'danger')
        return redirect(event_page_url(event))
    return handle_event_form(event)


def submitted_fields(form, event):
    """The fields to hand to the service. Everything the form does not offer
    is left out, so an update keeps the stored value: the country when the
    list is unavailable or the choice is the saved one, the co-hosts for a
    co-host."""
    fields = {name: form[name].data for name in FORM_FIELDS}
    if 'country' in form:
        code = form.country.data
        if event is None or not code or code != event.country:
            fields['country'] = code
    if 'cohosts' in form:
        fields['cohosts'] = (form.cohosts.data or '').split(',')
    return fields


def initial_values(event):
    values = current_fields(event)
    values['cohosts'] = ', '.join(user.username for user in event.cohosts)
    return values


def handle_event_form(event):
    """The form of a new event (`event` is None) or of an event the viewer
    hosts. A service 400 shows the form again with what was typed."""
    available = countries.get_countries()
    editing = event is not None
    form = EventForm(
        data=initial_values(event) if editing and request.method == 'GET'
        else None,
        countries=available,
        saved_country=event.country if editing else None,
        show_cohosts=not editing or event.creator_id == current_user.id)
    error = None
    saved = event
    if request.method == 'POST':
        if not form.validate_on_submit():
            error = _('The form could not be saved. Please try again.')
        else:
            try:
                fields = submitted_fields(form, event)
                if saved is None:
                    saved = create_event(
                        current_user._get_current_object(), fields,
                        publish=False)
                else:
                    update_event(current_user, saved, fields)
                publish = (request.form.get('action') == 'publish'
                           and saved.status == 'draft')
                if publish:
                    publish_event(current_user, saved)
            except EventError as failure:
                if failure.status != 400:
                    return event_failure(failure, saved)
                error = str(failure.message)
            else:
                if publish:
                    flash(_('Event published.'))
                elif editing:
                    flash(_('Event updated.'))
                else:
                    flash(_('Draft saved.'))
                return redirect(event_page_url(saved))
    saved_country = saved.country if saved else None
    country = form.country.data if 'country' in form else saved_country
    return render_template(
        'events/form.html', title=_('Edit event') if saved
        else _('New event'), form=form, event=saved, error=error,
        countries_unavailable=available is None, fixed_country=saved_country,
        description_max=DESCRIPTION_MAX, max_cohosts=MAX_COHOSTS,
        holiday=holiday_line(form.date.data, country),
        form_url=url_for('main.event_edit', event_id=saved.id) if saved
        else url_for('main.event_new'),
        cancel_url=event_page_url(saved) if saved
        else url_for('main.events'))
