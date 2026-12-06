"""What the post box and the post card need from an event."""
from flask_babel import _
import sqlalchemy as sa
from sqlalchemy.orm.attributes import set_committed_value
from app import db
from app.models import Event, Post


def format_start(event):
    """The start of an event as 'YYYY-MM-DD HH:MM UTC'."""
    return event.starts_at.strftime('%Y-%m-%d %H:%M') + ' UTC'


def event_choices(events):
    """The options of the post box select: no event first, then each event
    labelled with its title and its start."""
    return [('', _('No event'))] + [
        (event.id, '{} ({})'.format(event.title, format_start(event)))
        for event in events]


def load_post_events(posts):
    """Load the events a page of posts links in one query.

    The post card reads post.event, which would otherwise be one query per
    post. A post whose event is gone is marked as having no event, so it is
    not looked up again. Anything in the list that is not a post, such as a
    message, is left alone.
    """
    linked = [post for post in posts
              if isinstance(post, Post) and post.event_id is not None]
    if not linked:
        return
    events = {event.id: event for event in db.session.scalars(
        sa.select(Event).where(
            Event.id.in_({post.event_id for post in linked})))}
    for post in linked:
        set_committed_value(post, 'event', events.get(post.event_id))
