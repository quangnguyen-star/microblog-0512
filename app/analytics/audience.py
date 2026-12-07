"""The country and the age on the platform of a creator's followers
(docs/creator-analytics.md).

The country is the profile country of the follower, the age is how long ago
the follower's account was created (user.created_at). A group of fewer than
MIN_GROUP people is never shown: the small groups are added up as "Other", and
when that is still under MIN_GROUP people, the smallest group that remains
(which has MIN_GROUP people or more, so one is enough) is folded into it. One
person is therefore never singled out, not even by taking the shown groups away
from the total.
"""
from datetime import timedelta
import pytz
import sqlalchemy as sa
from app import db
from app.analytics.events import as_utc
from app.models import User, followers
from app.moderation import utcnow

MIN_GROUP = 10
OTHER = 'other'
OTHER_NAME = 'Other'
UNKNOWN = 'unknown'
UNKNOWN_NAME = 'No country'
# (key, name, the age in days from which an account belongs to it), youngest
# first; an account belongs to the last group whose lower bound it has reached.
AGES = (('under_30_days', 'Under 30 days', 0),
        ('30_to_89_days', '30 to 89 days', 30),
        ('90_to_364_days', '90 to 364 days', 90),
        ('1_to_2_years', '1 to 2 years', 365),
        ('over_2_years', 'Over 2 years', 730))


def fold_small_groups(counts, minimum=MIN_GROUP):
    """Split {key: people} into the groups that may be shown and the people
    of "Other": every group under `minimum` goes to Other, and when Other is
    under `minimum` (and not empty) the smallest remaining group, the one with
    the lowest key when they tie, goes there too. A group that remains has
    `minimum` people or more, so Other is then big enough. Returns (the groups
    that stay as {key: people}, the people of Other)."""
    shown = {key: people for key, people in counts.items()
             if people >= minimum}
    other = sum(people for people in counts.values() if 0 < people < minimum)
    if 0 < other < minimum and shown:
        smallest = min(shown, key=lambda key: (shown[key], key))
        other += shown.pop(smallest)
    return shown, other


def group_items(counts, names, order):
    """The groups of `counts` as items {'key', 'name', 'followers'} that stay
    after folding, sorted by `order(key, followers)`, and Other last when there
    is one."""
    shown, other = fold_small_groups(counts)
    items = [{'key': key, 'name': names[key], 'followers': shown[key]}
             for key in sorted(shown, key=lambda key: order(key, shown[key]))]
    if other:
        items.append({'key': OTHER, 'name': OTHER_NAME, 'followers': other})
    return items


def country_name(code):
    return pytz.country_names.get(code, code)


def country_counts(creator_id):
    """{country code or UNKNOWN: followers}."""
    counts = {}
    for code, people in db.session.execute(
            sa.select(User.country, sa.func.count())
            .select_from(followers)
            .join(User, User.id == followers.c.follower_id)
            .where(followers.c.followed_id == creator_id)
            .group_by(User.country)).all():
        key = code.upper() if code else UNKNOWN
        counts[key] = counts.get(key, 0) + people
    return counts


def age_counts(creator_id, now):
    """{age group key: followers}, the age counted from the creation of the
    account to `now`. The groups are counted as sums of conditions in one row,
    so that no GROUP BY has to match a bound value of the select list."""
    edges = [now - timedelta(days=days) for _, _, days in AGES[1:]]
    # an account is in the first group whose edge it was created after
    conditions = [User.created_at > edges[0]]
    conditions += [sa.and_(User.created_at <= edges[index - 1],
                           User.created_at > edges[index])
                   for index in range(1, len(edges))]
    conditions.append(User.created_at <= edges[-1])
    row = db.session.execute(
        sa.select(*[sa.func.coalesce(
            sa.func.sum(sa.case((condition, 1), else_=0)), 0)
            for condition in conditions])
        .select_from(followers)
        .join(User, User.id == followers.c.follower_id)
        .where(followers.c.followed_id == creator_id)).one()
    return {key: int(people) for (key, _, _), people in zip(AGES, row)}


def audience(creator, now=None):
    """The followers of `creator` by country and by age on the platform:
    {'followers': how many, 'countries': [...], 'ages': [...]}, each item
    {'key', 'name', 'followers'}. The countries come largest first (the
    code breaks a tie), the ages youngest first, Other last in both."""
    now = as_utc(now) if now else utcnow()
    countries = country_counts(creator.id)
    names = {key: country_name(key) for key in countries}
    names[UNKNOWN] = UNKNOWN_NAME
    age_order = [key for key, _, _ in AGES]
    return {
        'followers': sum(countries.values()),
        'countries': group_items(
            countries, names, lambda key, people: (-people, key)),
        'ages': group_items(
            age_counts(creator.id, now),
            {key: name for key, name, _ in AGES},
            lambda key, people: age_order.index(key))}
