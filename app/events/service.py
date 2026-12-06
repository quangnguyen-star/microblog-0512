"""Events: hosting, RSVPs, the waitlist and the reads the pages build on.

Every function that writes commits once and raises EventError. Nothing here
uses request, current_user or url_for, so it runs the same from a view, the
API, a scheduler thread or a test. Messages use lazy_gettext, because an eager
gettext raises outside a request. The check order is 404, 403, 409, then 400.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta
import re
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.exc import IntegrityError
from app import countries, db
from app.events import EventError, effective_status
from app.events.rules import (
    CAPACITY_MAX, DEFAULT_DURATION_HOURS, DESCRIPTION_MAX, MAX_COHOSTS,
    PLACE_MAX, RSVP_ANSWERS, RSVP_STATUSES, TITLE_MAX)
from app.models import Event, EventRsvp, Notice, Post, User, event_cohost
from app.moderation import utcnow

DATE_PATTERN = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
TIME_PATTERN = re.compile(r'[0-9]{2}:[0-9]{2}')
COUNTRY_PATTERN = re.compile(r'[A-Za-z]{2}')
NUMBER_PATTERN = re.compile(r'[0-9]{1,10}')

SCHEDULE_KEYS = ('date', 'start_time', 'end_time')
FIELD_KEYS = ('title', 'description', 'place', 'country', 'capacity',
              'cohosts') + SCHEDULE_KEYS
# What a guest is told about when it changes. The co-host list is not in it.
NOTIFIED_COLUMNS = ('title', 'description', 'place', 'country', 'starts_at',
                    'ends_at', 'end_explicit', 'capacity')
WAITLIST_ORDER = (EventRsvp.queued_at, EventRsvp.id)


@contextmanager
def release_on_error():
    """Roll back when the block fails, so the event row lock is let go."""
    try:
        yield
    except Exception:
        db.session.rollback()
        raise


def not_found():
    return EventError(404, _l('This event does not exist.'))


# Field validation

def clean_string(value, message):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise EventError(400, message)
    return value.strip()


def clean_title(value):
    title = clean_string(value, _l('Enter a title.'))
    if not title:
        raise EventError(400, _l('Enter a title.'))
    if len(title) > TITLE_MAX:
        raise EventError(400, _l(
            'The title can be at most %(max)d characters.', max=TITLE_MAX))
    return title


def clean_description(value):
    description = clean_string(value, _l('The description must be text.'))
    if len(description) > DESCRIPTION_MAX:
        raise EventError(400, _l(
            'The description can be at most %(max)d characters.',
            max=DESCRIPTION_MAX))
    return description or None


def clean_place(value):
    place = clean_string(value, _l('Enter a place.'))
    if not place:
        raise EventError(400, _l('Enter a place.'))
    if len(place) > PLACE_MAX:
        raise EventError(400, _l(
            'The place can be at most %(max)d characters.', max=PLACE_MAX))
    return place


def clean_country(value, available):
    """The upper-case code. Required and checked against `available` (the
    list countries.get_countries() gave) when there is a list, optional and
    checked for its shape when there is none."""
    code = clean_string(value, _l('Choose a country.'))
    if code and not COUNTRY_PATTERN.fullmatch(code):
        raise EventError(400, _l('Enter a two-letter country code.'))
    code = code.upper()
    if available is None:
        return code or None
    if not code:
        raise EventError(400, _l('Choose a country.'))
    if code not in dict(available):
        raise EventError(400, _l('Choose a country from the list.'))
    return code


def parse_clock(value, pattern, form, message):
    text = clean_string(value, message)
    if not pattern.fullmatch(text):
        raise EventError(400, message)
    try:
        return datetime.strptime(text, form)
    except ValueError:
        raise EventError(400, message)


def clean_schedule(date, start_time, end_time, event=None):
    """The (starts_at, ends_at, end_explicit) the date and times give."""
    day = parse_clock(date, DATE_PATTERN, '%Y-%m-%d',
                      _l('Enter the date as YYYY-MM-DD.'))
    start = parse_clock(start_time, TIME_PATTERN, '%H:%M',
                        _l('Enter the start time as HH:MM.'))
    starts_at = day.replace(hour=start.hour, minute=start.minute)
    if clean_string(end_time, _l('Enter the end time as HH:MM.')):
        end = parse_clock(end_time, TIME_PATTERN, '%H:%M',
                          _l('Enter the end time as HH:MM.'))
        ends_at = day.replace(hour=end.hour, minute=end.minute)
        if ends_at <= starts_at:
            raise EventError(400, _l('The end must be later than the start.'))
        return starts_at, ends_at, True
    try:
        ends_at = starts_at + timedelta(hours=DEFAULT_DURATION_HOURS)
    except OverflowError:
        raise EventError(400, _l('Enter a valid date.'))
    if (event is not None and not event.end_explicit
            and starts_at == event.starts_at.replace(second=0,
                                                     microsecond=0)):
        ends_at = event.ends_at
    return starts_at, ends_at, False


def clean_capacity(value):
    """A whole number of places, or None for no limit."""
    message = _l('Enter the capacity as a whole number of at least 1.')
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not NUMBER_PATTERN.fullmatch(value):
            raise EventError(400, message)
        value = int(value)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise EventError(400, message)
    if value < 1 or value > CAPACITY_MAX:
        raise EventError(400, message)
    return value


def cohost_names(value):
    """The usernames in a co-host list, without blanks or repeats."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        raise EventError(400, _l('The co-hosts must be a list of usernames.'))
    names = []
    for item in value:
        name = clean_string(item, _l('The co-hosts must be a list of '
                                     'usernames.'))
        if name and name not in names:
            names.append(name)
    return names


def clean_cohosts(value, creator):
    names = cohost_names(value)
    if len(names) > MAX_COHOSTS:
        raise EventError(400, _l(
            'An event can have at most %(max)d co-hosts.', max=MAX_COHOSTS))
    if creator.username in names:
        raise EventError(400, _l('The creator is already a host.'))
    if not names:
        return []
    found = {user.username: user for user in db.session.scalars(
        sa.select(User).where(User.username.in_(names)))}
    for name in names:
        if name not in found:
            raise EventError(400, _l('There is no user called %(name)s.',
                                     name=name))
    return [found[name] for name in names]


def current_fields(event):
    """The stored event as the form that made it would send it."""
    return {
        'title': event.title,
        'description': event.description,
        'place': event.place,
        'country': event.country,
        'date': event.starts_at.strftime('%Y-%m-%d'),
        'start_time': event.starts_at.strftime('%H:%M'),
        'end_time': (event.ends_at.strftime('%H:%M')
                     if event.end_explicit else None),
        'capacity': event.capacity,
    }


def clean_fields(fields, creator, available, event=None, now=None):
    """Validate a create or an update. Keys left out of an update keep the
    stored value. `available` is the country list, read by the caller before
    it takes any lock, because reading it can be an outbound request. The
    result holds a value for every column, and `cohosts` (a list of users, or
    None when the update does not touch them)."""
    now = now or utcnow()
    given = {key: fields[key] for key in FIELD_KEYS if key in fields}
    merged = {**(current_fields(event) if event is not None else {}), **given}
    values = {
        'title': clean_title(merged.get('title')),
        'description': clean_description(merged.get('description')),
        'place': clean_place(merged.get('place')),
    }
    if event is not None and 'country' not in given:
        values['country'] = event.country
    else:
        values['country'] = clean_country(merged.get('country'), available)
    if event is not None and not any(key in given for key in SCHEDULE_KEYS):
        starts_at, ends_at = event.starts_at, event.ends_at
        end_explicit = event.end_explicit
    else:
        starts_at, ends_at, end_explicit = clean_schedule(
            merged.get('date'), merged.get('start_time'),
            merged.get('end_time'), event)
        if (event is not None
                and starts_at == event.starts_at.replace(second=0,
                                                         microsecond=0)):
            starts_at = event.starts_at
    if (event is None or starts_at != event.starts_at) and starts_at <= now:
        raise EventError(400, _l('The start must be in the future.'))
    values.update(starts_at=starts_at, ends_at=ends_at,
                  end_explicit=end_explicit)
    values['capacity'] = clean_capacity(merged.get('capacity'))
    if 'cohosts' in given or event is None:
        values['cohosts'] = clean_cohosts(given.get('cohosts'), creator)
    else:
        values['cohosts'] = None
    return values


# Notices

def notify(user, kind, event):
    return Notice.send(user, kind, event_id=event.id, title=event.title,
                       starts_at=event.starts_at.isoformat())


def responders(event):
    """Everyone with an RSVP row on the event, whatever the answer."""
    query = (sa.select(User)
             .join(EventRsvp, EventRsvp.user_id == User.id)
             .where(EventRsvp.event_id == event.id)
             .order_by(EventRsvp.id))
    return list(db.session.scalars(query))


# Locking and counting

def lock_event(event):
    """Take the event row for the rest of the transaction and reload it.

    Every write that decides on the going count goes through here first, so
    two requests for the same event take turns. SQLite ignores FOR UPDATE and
    has one writer anyway; the conditional UPDATE in claim_place is the second
    line.
    """
    locked = db.session.scalar(
        sa.select(Event).where(Event.id == event.id).with_for_update()
        .execution_options(populate_existing=True))
    if locked is None:
        raise not_found()
    return locked


def going_count(event):
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(EventRsvp).where(
            EventRsvp.event_id == event.id, EventRsvp.status == 'going'))


def claim_place(event, rsvp_id, now):
    """Turn one waitlisted RSVP into going, if a place is free.

    One conditional UPDATE: it matches only a row that is still waiting and,
    when the event has a capacity, only while fewer than that many are going.
    Returns True when it changed the row.
    """
    going = so.aliased(EventRsvp)
    query = (sa.update(EventRsvp)
             .where(EventRsvp.id == rsvp_id, EventRsvp.status == 'waitlist')
             .values(status='going', updated_at=now)
             .execution_options(synchronize_session=False))
    if event.capacity is not None:
        query = query.where(
            sa.select(sa.func.count(going.id)).where(
                going.event_id == event.id, going.status == 'going'
            ).scalar_subquery() < event.capacity)
    return db.session.execute(query).rowcount == 1


def promote_in_place(event, now):
    """Move waitlisted users to going, in order, while places are free.

    Does not commit. Notifies only the rows this call changed.
    """
    if effective_status(event, now) != 'published':
        return 0
    query = sa.select(EventRsvp).where(
        EventRsvp.event_id == event.id,
        EventRsvp.status == 'waitlist').order_by(*WAITLIST_ORDER)
    if event.capacity is not None:
        free = event.capacity - going_count(event)
        if free <= 0:
            return 0
        query = query.limit(free)
    promoted = 0
    for rsvp in list(db.session.scalars(query)):
        if claim_place(event, rsvp.id, now):
            promoted += 1
            notify(rsvp.user, 'event_waitlist_promoted', event)
    return promoted


# Creating and changing events

def create_event(creator, fields, publish=False):
    values = clean_fields(fields, creator, countries.get_countries())
    event = Event(creator=creator,
                  status='published' if publish else 'draft', **values)
    db.session.add(event)
    db.session.commit()
    return event


def cohosts_differ(event, requested):
    try:
        names = set(cohost_names(requested))
    except EventError:
        return True
    return names != {user.username for user in event.cohosts}


def update_event(actor, event, fields):
    if not is_host(actor, event):
        raise EventError(403, _l('Only a host can change this event.'))
    if ('cohosts' in fields and actor.id != event.creator_id
            and cohosts_differ(event, fields['cohosts'])):
        raise EventError(403, _l('Only the creator can change the '
                                 'co-hosts.'))
    now = utcnow()
    available = countries.get_countries() if 'country' in fields else None
    with release_on_error():
        lock_event(event)
        if effective_status(event, now) not in ('draft', 'published'):
            raise EventError(409, _l('This event can no longer be changed.'))
        values = clean_fields(fields, event.creator, available, event, now)
        capacity = values['capacity']
        if (capacity is not None and capacity != event.capacity
                and capacity < going_count(event)):
            raise EventError(400, _l(
                'The capacity cannot be lower than the number of people '
                'going.'))
        before = {name: getattr(event, name) for name in NOTIFIED_COLUMNS}
        cohosts = values.pop('cohosts')
        for name, value in values.items():
            setattr(event, name, value)
        if cohosts is not None:
            event.cohosts = cohosts
        changed = [name for name in NOTIFIED_COLUMNS
                   if getattr(event, name) != before[name]]
        db.session.flush()
        if 'starts_at' in changed:
            db.session.execute(
                sa.update(EventRsvp)
                .where(EventRsvp.event_id == event.id)
                .values(reminded_at=None)
                .execution_options(synchronize_session=False))
        if changed:
            for user in responders(event):
                notify(user, 'event_updated', event)
        old = before['capacity']
        if 'capacity' in changed and (capacity is None or (
                old is not None and capacity > old)):
            promote_in_place(event, now)
        db.session.commit()
    return event


def publish_event(actor, event):
    if not is_host(actor, event):
        raise EventError(403, _l('Only a host can publish this event.'))
    if event.status != 'draft':
        raise EventError(409, _l('Only a draft can be published.'))
    if event.starts_at <= utcnow():
        raise EventError(400, _l('The start time has passed. Edit the date '
                                 'before publishing.'))
    taken = db.session.execute(
        sa.update(Event)
        .where(Event.id == event.id, Event.status == 'draft')
        .values(status='published')
        .execution_options(synchronize_session=False))
    if taken.rowcount != 1:
        db.session.rollback()
        raise EventError(409, _l('Only a draft can be published.'))
    db.session.commit()
    return event


def cancel_event(actor, event):
    if actor.id != event.creator_id:
        raise EventError(403, _l('Only the creator can cancel this event.'))
    now = utcnow()
    with release_on_error():
        lock_event(event)
        if effective_status(event, now) != 'published':
            raise EventError(409, _l('Only a published event that has not '
                                     'ended can be cancelled.'))
        taken = db.session.execute(
            sa.update(Event)
            .where(Event.id == event.id, Event.status == 'published',
                   Event.ends_at > now)
            .values(status='cancelled', cancelled_at=now)
            .execution_options(synchronize_session=False))
        if taken.rowcount != 1:
            raise EventError(409, _l('Only a published event that has not '
                                     'ended can be cancelled.'))
        db.session.refresh(event)
        for user in responders(event):
            notify(user, 'event_cancelled', event)
        db.session.commit()
    return event


def delete_event(actor, event):
    if actor.id != event.creator_id:
        raise EventError(403, _l('Only the creator can delete this event.'))
    with release_on_error():
        lock_event(event)
        if event.status not in ('draft', 'cancelled'):
            raise EventError(409, _l('Only a draft or a cancelled event can '
                                     'be deleted.'))
        db.session.execute(
            sa.update(Post).where(Post.event_id == event.id)
            .values(event_id=None)
            .execution_options(synchronize_session=False))
        db.session.execute(
            sa.delete(EventRsvp).where(EventRsvp.event_id == event.id)
            .execution_options(synchronize_session=False))
        db.session.execute(
            sa.delete(event_cohost).where(event_cohost.c.event_id == event.id))
        db.session.expire(event, ['rsvps', 'cohosts'])
        db.session.delete(event)
        db.session.commit()


# RSVPs and the waitlist

def require_open(event, now):
    if effective_status(event, now) != 'published':
        raise EventError(409, _l('This event is not taking answers.'))


def join_going(user, event, rsvp, now):
    """Answer going: take a free place, or join the end of the waitlist.

    Runs with the event row locked. The place in the queue is stamped here,
    after the lock, and not from `now` (read when the request arrived): a
    request that arrived first but locked second must not sort ahead of
    someone who is already waiting.
    """
    someone_waits = db.session.scalar(sa.select(sa.exists().where(
        EventRsvp.event_id == event.id, EventRsvp.status == 'waitlist')))
    if rsvp is None:
        rsvp = EventRsvp(event_id=event.id, user_id=user.id)
        db.session.add(rsvp)
    rsvp.status = 'waitlist'
    rsvp.queued_at = None
    db.session.flush()
    if someone_waits or not claim_place(event, rsvp.id, now):
        rsvp.queued_at = utcnow()
    else:
        db.session.refresh(rsvp)
    return rsvp


def set_rsvp(user, event, status):
    now = utcnow()
    require_open(event, now)
    if status not in RSVP_ANSWERS:
        raise EventError(400, _l('Answer going, maybe or not going.'))
    with release_on_error():
        lock_event(event)
        require_open(event, now)
        rsvp = get_rsvp(user, event)
        try:
            if status == 'going':
                if rsvp is None or rsvp.status not in ('going', 'waitlist'):
                    rsvp = join_going(user, event, rsvp, now)
            elif rsvp is None:
                rsvp = EventRsvp(event_id=event.id, user_id=user.id,
                                 status=status)
                db.session.add(rsvp)
            elif rsvp.status != status:
                rsvp.status = status
                rsvp.queued_at = None
            db.session.flush()
        except IntegrityError:
            raise EventError(409, _l('Your answer could not be saved. Please '
                                     'try again.'))
        promote_in_place(event, now)
        db.session.commit()
    return rsvp


def promote_waitlist(event, now=None):
    """Fill free places from the waitlist. Returns how many it promoted."""
    now = now or utcnow()
    with release_on_error():
        lock_event(event)
        promoted = promote_in_place(event, now)
        db.session.commit()
    return promoted


# Reads

def rsvp_counts_for(event_ids):
    """The answer counts of each event id, in one query: {event id: counts},
    with every status present and 0 for an event nobody answered."""
    counts = {event_id: dict.fromkeys(RSVP_STATUSES, 0)
              for event_id in event_ids}
    if not counts:
        return counts
    rows = db.session.execute(
        sa.select(EventRsvp.event_id, EventRsvp.status, sa.func.count())
        .where(EventRsvp.event_id.in_(list(counts)))
        .group_by(EventRsvp.event_id, EventRsvp.status))
    for event_id, status, count in rows:
        counts[event_id][status] = count
    return counts


def rsvp_counts(event):
    return rsvp_counts_for([event.id])[event.id]


def get_rsvp(user, event):
    return db.session.scalar(sa.select(EventRsvp).where(
        EventRsvp.event_id == event.id, EventRsvp.user_id == user.id))


def rsvp_statuses_for(user, event_ids):
    """The user's answer to each of the events, in one query: {event id:
    status}, with no entry for an event the user has not answered."""
    if not event_ids:
        return {}
    rows = db.session.execute(
        sa.select(EventRsvp.event_id, EventRsvp.status)
        .where(EventRsvp.user_id == user.id,
               EventRsvp.event_id.in_(list(event_ids))))
    return {event_id: status for event_id, status in rows}


def waitlist_position(event, user):
    """The place in the queue, counting from 1, or None when not waiting."""
    rsvp = get_rsvp(user, event)
    if rsvp is None or rsvp.status != 'waitlist':
        return None
    ahead = db.session.scalar(
        sa.select(sa.func.count()).select_from(EventRsvp).where(
            EventRsvp.event_id == event.id, EventRsvp.status == 'waitlist',
            sa.or_(EventRsvp.queued_at < rsvp.queued_at,
                   sa.and_(EventRsvp.queued_at == rsvp.queued_at,
                           EventRsvp.id < rsvp.id))))
    return ahead + 1


def going_users(event):
    query = (sa.select(User)
             .join(EventRsvp, EventRsvp.user_id == User.id)
             .where(EventRsvp.event_id == event.id,
                    EventRsvp.status == 'going')
             .order_by(EventRsvp.created_at, EventRsvp.id))
    return list(db.session.scalars(query))


def is_host(user, event):
    user_id = getattr(user, 'id', None)
    if user_id is None:
        return False
    if user_id == event.creator_id:
        return True
    return bool(db.session.scalar(sa.select(sa.exists().where(
        event_cohost.c.event_id == event.id,
        event_cohost.c.user_id == user_id))))


def hosted_by(user):
    return sa.or_(
        Event.creator_id == user.id,
        Event.id.in_(sa.select(event_cohost.c.event_id).where(
            event_cohost.c.user_id == user.id)))


def get_event_for(viewer, event_id):
    event = db.session.get(Event, event_id)
    if event is None or (event.status == 'draft'
                         and not is_host(viewer, event)):
        raise not_found()
    return event


def visible_events_query(viewer, country=None, going=False, now=None):
    """Published events not yet ended, soonest first, then the ended ones,
    most recent start first. Drafts and cancelled events are not in it."""
    now = now or utcnow()
    upcoming = sa.and_(Event.status == 'published', Event.ends_at > now)
    ended = sa.or_(Event.status == 'ended',
                   sa.and_(Event.status == 'published', Event.ends_at <= now))
    query = (
        sa.select(Event).where(sa.or_(upcoming, ended))
        .order_by(sa.case((upcoming, 0), else_=1),
                  sa.case((upcoming, Event.starts_at)).asc(),
                  sa.case((upcoming, sa.null()), else_=Event.starts_at).desc(),
                  Event.id))
    if country:
        query = query.where(Event.country == country.strip().upper())
    if going:
        query = query.where(Event.id.in_(
            sa.select(EventRsvp.event_id).where(
                EventRsvp.user_id == viewer.id, EventRsvp.status == 'going')))
    return query


def my_drafts(user):
    query = (sa.select(Event)
             .where(Event.status == 'draft', hosted_by(user))
             .order_by(Event.starts_at, Event.id))
    return list(db.session.scalars(query))


def linkable_events(user, now=None):
    """The published events a post may link: the ones the user hosts or has
    said they are going to, soonest first."""
    now = now or utcnow()
    going = sa.select(EventRsvp.event_id).where(
        EventRsvp.user_id == user.id, EventRsvp.status == 'going')
    query = (sa.select(Event)
             .where(Event.status == 'published', Event.ends_at > now,
                    sa.or_(hosted_by(user), Event.id.in_(going)))
             .order_by(Event.starts_at, Event.id))
    return list(db.session.scalars(query))
