"""The creator marketplace: a creator's opt-in profile and the brands' search.

A creator opts in with a rate per sponsored post and up to 5 topics. A brand
looks the opted-in creators up, optionally by topic. Like the rest of the
package, nothing here commits.
"""
import json
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import MarketplaceProfile, User, UserBlock
from app.sponsor import SponsorError
from app.sponsor.rules import (
    CREATOR_TOPICS_MAX, RATE_MAX_CENTS, RATE_MIN_CENTS)
from app.sponsor.topics import clean_topics


def profile_of(user):
    """The marketplace profile of `user`, or None when they never saved one."""
    return db.session.get(MarketplaceProfile, user.id)


def profile_topics(profile):
    return json.loads(profile.topics_json) if profile else []


def clean_rate(value):
    """A rate per post in whole cents, 10 to 5,000 USD, or a 400."""
    if (not isinstance(value, int) or isinstance(value, bool)
            or not RATE_MIN_CENTS <= value <= RATE_MAX_CENTS):
        raise SponsorError(400, _l(
            'A rate is a whole number of cents between %(low)d and '
            '%(high)d.', low=RATE_MIN_CENTS, high=RATE_MAX_CENTS))
    return value


def new_profile(user):
    """The profile row of `user`, created if it is missing. Two first saves
    at once leave one row: the loser of the insert reads the winner's."""
    profile = profile_of(user)
    if profile is not None:
        return profile
    try:
        with db.session.begin_nested():
            profile = MarketplaceProfile(user_id=user.id)
            db.session.add(profile)
    except IntegrityError:
        profile = profile_of(user)
        if profile is None:
            raise
    return profile


def save_profile(user, data):
    """Apply the fields `data` names (enabled, rate_cents, topics) to the
    profile of `user` and return it. A field that is left out keeps its value.
    Opting in needs a rate; a rate outside 10 to 5,000 USD or more than 5
    topics is a 400, and then nothing is saved."""
    enabled = data.get('enabled')
    if 'enabled' in data and not isinstance(enabled, bool):
        raise SponsorError(400, _l('Enabled is true or false.'))
    profile = profile_of(user)
    rate = profile.rate_cents if profile else None
    topics = profile_topics(profile)
    if 'rate_cents' in data:
        rate = None if data['rate_cents'] is None else clean_rate(
            data['rate_cents'])
    if 'topics' in data:
        topics = clean_topics(data['topics'], CREATOR_TOPICS_MAX)
    if 'enabled' not in data:
        enabled = bool(profile and profile.enabled)
    if enabled and rate is None:
        raise SponsorError(400, _l('Set a rate to opt in.'))
    profile = new_profile(user)
    profile.enabled = enabled
    profile.rate_cents = rate
    profile.topics_json = json.dumps(topics)
    db.session.flush()
    return profile


def blocks(blocker, blocked):
    """An EXISTS that is true when user `blocker` blocked user `blocked`; each
    is an id or a column of the query it is used in."""
    return sa.select(UserBlock.blocker_id).where(
        UserBlock.blocker_id == blocker,
        UserBlock.blocked_id == blocked).exists()


def creators_query(topics=(), brand_id=None):
    """The opted-in creators, by name, optionally those who carry any of
    `topics`. A creator who turned Creator mode off, or who opted in without
    a rate, is not listed. When `brand_id` is the brand that is looking, that
    user is left out too, and so is every creator who blocked the brand or
    whom the brand blocked: a block hides them from each other."""
    query = (sa.select(User)
             .join(MarketplaceProfile, MarketplaceProfile.user_id == User.id)
             .where(MarketplaceProfile.enabled.is_(True),
                    MarketplaceProfile.rate_cents.is_not(None),
                    User.is_creator.is_(True)))
    if topics:
        query = query.where(sa.or_(*[
            MarketplaceProfile.topics_json.contains('"%s"' % name)
            for name in topics]))
    if brand_id is not None:
        query = query.where(User.id != brand_id,
                            ~blocks(User.id, brand_id),
                            ~blocks(brand_id, User.id))
    return query.order_by(User.username, User.id)


def profiles_of(users):
    """The marketplace profiles of `users` by user id."""
    return {profile.user_id: profile for profile in db.session.scalars(
        sa.select(MarketplaceProfile).where(
            MarketplaceProfile.user_id.in_([user.id for user in users])))}


def creator_dict(user, profile):
    return {'id': user.id, 'username': user.username,
            'rate_cents': profile.rate_cents,
            'topics': profile_topics(profile)}
