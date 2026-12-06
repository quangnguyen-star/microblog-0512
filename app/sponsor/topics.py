"""The topics users follow and creators opt in to.

A topic is one of the fixed list in app/sponsor/rules.py. Like the rest of the
package, nothing here commits.
"""
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import UserTopic
from app.sponsor import SponsorError
from app.sponsor.rules import LIST_ITEMS_MAX, TOPICS


def clean_topics(value, limit=None):
    """The topics in `value` once checked: a list of names from the fixed
    list, repeats dropped, in the order of the list. A name that is not on
    the list, a list that is not a list, a list of more than LIST_ITEMS_MAX
    names (counted before repeats are dropped) or more than `limit` topics is
    a 400."""
    if not isinstance(value, list):
        raise SponsorError(400, _l('Topics must be a list.'))
    if len(value) > LIST_ITEMS_MAX:
        raise SponsorError(400, _l('Give at most %(limit)d topic names.',
                                   limit=LIST_ITEMS_MAX))
    unknown = [name for name in value
               if not isinstance(name, str) or name not in TOPICS]
    if unknown:
        raise SponsorError(400, _l('Pick topics from the list.'))
    chosen = [name for name in TOPICS if name in value]
    if limit is not None and len(chosen) > limit:
        raise SponsorError(400, _l('Pick at most %(limit)d topics.',
                                   limit=limit))
    return chosen


def user_topics(user):
    """The topics `user` follows, in the order of the list."""
    followed = set(db.session.scalars(
        sa.select(UserTopic.topic).where(UserTopic.user_id == user.id)))
    return [name for name in TOPICS if name in followed]


def set_user_topics(user, topics):
    """Make `topics` the ones `user` follows and return them. The list
    replaces what was there. A topic another request of the user inserted
    since it was read is already held: its insert is a savepoint of its own,
    so the key it conflicts on is not a 500 and nothing else is undone."""
    chosen = clean_topics(topics)
    held = set(user_topics(user))
    stale = held.difference(chosen)
    if stale:
        db.session.execute(sa.delete(UserTopic).where(
            UserTopic.user_id == user.id, UserTopic.topic.in_(stale)))
    for name in chosen:
        if name not in held:
            try:
                with db.session.begin_nested():
                    db.session.add(UserTopic(user_id=user.id, topic=name))
            except IntegrityError:
                pass
    db.session.flush()
    return chosen
