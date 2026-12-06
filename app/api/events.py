"""API endpoints for events."""
import sqlalchemy.orm as so
from flask import request, url_for
from app import db, holidays
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import MAX_POST_ID
from app.api.errors import error_response
from app.api.moderation import iso
from app.events import EventError, effective_status, service
from app.models import Event
from app.moderation import utcnow
from app.pagination import requested_page


@bp.errorhandler(EventError)
def handle_event_error(e):
    return error_response(e.status, str(e.message))


def user_ref(user):
    return {'id': user.id, 'username': user.username}


def check_event_id(event_id):
    """Raise the 404 EventError for an id that cannot match a row: one past
    the database integer range makes sqlite raise instead of answer."""
    if not 0 < event_id <= MAX_POST_ID:
        raise service.not_found()


def event_item(event, counts, my_rsvp, now=None):
    return {
        'id': event.id,
        'title': event.title,
        'description': event.description,
        'place': event.place,
        'country': event.country,
        'starts_at': iso(event.starts_at),
        'ends_at': iso(event.ends_at) if event.end_explicit else None,
        'capacity': event.capacity,
        'status': effective_status(event, now),
        'creator': user_ref(event.creator),
        'cohosts': [user_ref(user) for user in sorted(
            event.cohosts, key=lambda user: user.username)],
        'counts': counts,
        'my_rsvp': my_rsvp,
        '_links': {'self': url_for('api.get_event', event_id=event.id)}
    }


def holiday_text(event):
    """The holiday sentence for the event's start, or None. The lookup only
    decorates the answer, so a failure of any kind leaves it out."""
    try:
        return holidays.holiday_message(event.starts_at, event.country)
    except Exception:
        return None


def event_detail(event, viewer):
    rsvp = service.get_rsvp(viewer, event)
    item = event_item(event, service.rsvp_counts(event),
                      rsvp.status if rsvp else None)
    item['going'] = [user_ref(user) for user in service.going_users(event)]
    item['holiday'] = holiday_text(event)
    return item


@bp.route('/events', methods=['GET'])
@token_auth.login_required
def get_events():
    viewer = token_auth.current_user()
    now = utcnow()
    country = (request.args.get('country') or '').strip()
    going = request.args.get('going') == '1'
    page = requested_page()
    per_page = min(max(request.args.get('per_page', 10, type=int), 1), 100)
    query = service.visible_events_query(
        viewer, country=country, going=going, now=now).options(
        so.joinedload(Event.creator), so.selectinload(Event.cohosts))
    resources = db.paginate(query, page=page, per_page=per_page,
                            error_out=False)
    filters = {}
    if country:
        filters['country'] = country
    if going:
        filters['going'] = 1

    def link(number):
        return url_for('api.get_events', page=number, per_page=per_page,
                       **filters)

    ids = [event.id for event in resources.items]
    counts = service.rsvp_counts_for(ids)
    answers = service.rsvp_statuses_for(viewer, ids)
    return {
        'items': [event_item(event, counts[event.id], answers.get(event.id),
                             now)
                  for event in resources.items],
        '_meta': {
            'page': page,
            'per_page': per_page,
            'total_pages': resources.pages,
            'total_items': resources.total
        },
        '_links': {
            'self': link(page),
            'next': link(page + 1) if resources.has_next else None,
            'prev': link(page - 1) if resources.has_prev else None
        }
    }


@bp.route('/events/<int:event_id>', methods=['GET'])
@token_auth.login_required
def get_event(event_id):
    viewer = token_auth.current_user()
    check_event_id(event_id)
    return event_detail(service.get_event_for(viewer, event_id), viewer)


@bp.route('/events', methods=['POST'])
@token_auth.login_required
def create_event():
    creator = token_auth.current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise EventError(400, 'the body must be a JSON object')
    publish = data.get('publish', True)
    if not isinstance(publish, bool):
        raise EventError(400, 'publish must be true or false')
    event = service.create_event(creator, data, publish=publish)
    return event_detail(event, creator), 201


@bp.route('/events/<int:event_id>/rsvp', methods=['POST'])
@token_auth.login_required
def rsvp_event(event_id):
    user = token_auth.current_user()
    check_event_id(event_id)
    event = service.get_event_for(user, event_id)
    data = request.get_json(silent=True)
    status = data.get('status') if isinstance(data, dict) else None
    rsvp = service.set_rsvp(user, event, status)
    return {
        'status': rsvp.status,
        'waitlist_position': service.waitlist_position(event, user),
        'counts': service.rsvp_counts(event)
    }
