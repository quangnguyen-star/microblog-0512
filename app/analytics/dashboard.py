"""The numbers of the analytics dashboard (docs/creator-analytics.md).

Every figure is read from the rollups (rollup_day, rollup_post_day) and the
ledger, never counted from the raw events, except the best hour of the week,
which needs the hour of each event and so reads the raw events of the last
RAW_DAYS days. Each figure of a range comes with the same figure for the
previous range of the same length (ranges.py), as {'value', 'previous',
'change', 'change_percent'}; `change_percent` is None when there is nothing
to divide by.

The functions return plain numbers, strings and lists (dates as YYYY-MM-DD),
so a view can send them as JSON as they are.
"""
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
import pytz
import sqlalchemy as sa
from app import db
from app.analytics import ranges
from app.analytics.events import RAW_DAYS, as_utc, day_bounds
from app.creator import earnings
from app.models import (
    AnalyticsEvent, LedgerEntry, Post, RollupDay, RollupPostDay, User)
from app.moderation import utcnow
from app.moderation.author import MODERATED_STATUSES
from app.payments import ledger
from app.post_view import post_view, sponsor_usernames

TOP_POSTS = 10
# The kinds of event whose hour tells when the audience is reading: a view, a
# like and a click on a link in a post count one each.
BEST_HOUR_KINDS = ('post_view', 'like', 'link_click')
# The rollup_day columns the figures are made of.
DAY_COLUMNS = ('followers_gained', 'followers_lost', 'post_views', 'likes',
               'replies', 'reposts')
TENTH = Decimal('0.1')
HUNDREDTH = Decimal('0.01')


def percent_change(value, previous):
    """How much `value` is above (or below, negative) `previous`, as a
    percentage rounded half up to one decimal, or None when either is None or
    `previous` is 0."""
    if value is None or not previous:
        return None
    change = (Decimal(str(value)) - Decimal(str(previous))) * 100
    return float((change / Decimal(str(previous))).quantize(
        TENTH, rounding=ROUND_HALF_UP))


def difference(value, previous):
    if isinstance(value, float) or isinstance(previous, float):
        return float(Decimal(str(value)) - Decimal(str(previous)))
    return value - previous


def metric(value, previous):
    """A figure of the range and of the previous range. A figure that is
    None in either (the engagement rate of a range without views) has no
    change."""
    both = value is not None and previous is not None
    return {'value': value, 'previous': previous,
            'change': difference(value, previous) if both else None,
            'change_percent': percent_change(value, previous)}


def engagement_rate(engagements, views):
    """(likes + replies + reposts) over views as a percentage rounded half up
    to two decimals, or None (shown as n/a) when there are no views."""
    if not views:
        return None
    return float((Decimal(engagements) * 100 / Decimal(views)).quantize(
        HUNDREDTH, rounding=ROUND_HALF_UP))


def day_sums(*conditions):
    """{rollup_day column: its sum over the rows that meet `conditions`}."""
    row = db.session.execute(sa.select(*[
        sa.func.coalesce(sa.func.sum(getattr(RollupDay, column)), 0)
        for column in DAY_COLUMNS]).where(*conditions)).one()
    return {column: int(total) for column, total in zip(DAY_COLUMNS, row)}


def earned_between(since, until, *conditions):
    """The `earning` and `fee` rows of the ledger written from `since` up to
    `until` (naive UTC) that meet `conditions`, in cents: what was earned net
    of the platform's fee, the "earned" of the earnings page (a refund is
    shown there, not taken off here). A top-up of a brand credits the same
    account and is not earnings."""
    return int(db.session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents), 0))
        .where(LedgerEntry.type.in_(earnings.EARNED_TYPES),
               LedgerEntry.created_at >= since,
               LedgerEntry.created_at < until, *conditions)))


def metrics_of(sums, earned):
    engagements = sums['likes'] + sums['replies'] + sums['reposts']
    return {
        'followers_gained': sums['followers_gained'],
        'followers_lost': sums['followers_lost'],
        'views': sums['post_views'],
        'engagements': engagements,
        'engagement_rate': engagement_rate(engagements, sums['post_views']),
        'earnings_cents': earned}


def creator_metrics(creator, zone_name, date_range):
    """The figures of one creator for `date_range`, each a plain number."""
    first, last = date_range.start, date_range.end
    sums = day_sums(RollupDay.creator_id == creator.id,
                    RollupDay.day >= first, RollupDay.day <= last)
    earned = earned_between(
        day_bounds(first, zone_name)[0], day_bounds(last, zone_name)[1],
        LedgerEntry.account == ledger.user_account(creator.id))
    return metrics_of(sums, earned)


def platform_metrics(date_range):
    """The figures of every creator added up for `date_range`. The rollup rows
    are summed by their day, which is each creator's own local day, while the
    ledger is cut at the UTC bounds of the same dates, so the two are not the
    same instants for a creator whose zone is not UTC."""
    first, last = date_range.start, date_range.end
    sums = day_sums(RollupDay.day >= first, RollupDay.day <= last)
    earned = earned_between(
        day_bounds(first, 'UTC')[0], day_bounds(last, 'UTC')[1],
        LedgerEntry.account.like('user:%'))
    return metrics_of(sums, earned)


def compare(current, previous):
    return {name: metric(value, previous[name])
            for name, value in current.items()}


def top_posts(creator, date_range):
    """The creator's ten posts with the most views in the range, then the most
    likes, replies and reposts, then the newest, each with its views in the
    previous range. A post an admin hid, and one that moderation hid pending
    review or removed, is left out, as `hooks.counts_for` leaves it out of the
    views. The text of a post is what `post_view` shows the creator of it."""
    views = sa.func.sum(RollupPostDay.views)
    likes = sa.func.sum(RollupPostDay.likes)
    replies = sa.func.sum(RollupPostDay.replies)
    reposts = sa.func.sum(RollupPostDay.reposts)
    link_clicks = sa.func.sum(RollupPostDay.link_clicks)
    tips = sa.func.sum(RollupPostDay.tips)
    rows = db.session.execute(
        sa.select(RollupPostDay.post_id, views.label('views'),
                  likes.label('likes'), replies.label('replies'),
                  reposts.label('reposts'),
                  link_clicks.label('link_clicks'), tips.label('tips'))
        .join(Post, Post.id == RollupPostDay.post_id)
        .where(RollupPostDay.creator_id == creator.id,
               RollupPostDay.day >= date_range.start,
               RollupPostDay.day <= date_range.end,
               Post.hidden == sa.false(),
               Post.moderation_status.not_in(MODERATED_STATUSES))
        .group_by(RollupPostDay.post_id)
        .order_by(views.desc(), (likes + replies + reposts).desc(),
                  RollupPostDay.post_id.desc())
        .limit(TOP_POSTS)).all()
    if not rows:
        return []
    ids = [row.post_id for row in rows]
    posts = {post.id: post for post in db.session.scalars(
        sa.select(Post).where(Post.id.in_(ids)))}
    sponsors = sponsor_usernames(posts.values())
    # A post is never locked for its own author, so the text is the post's.
    bodies = {post_id: str(post_view(post, creator, sponsors).body)
              for post_id, post in posts.items()}
    before = dict(db.session.execute(
        sa.select(RollupPostDay.post_id, sa.func.sum(RollupPostDay.views))
        .where(RollupPostDay.post_id.in_(ids),
               RollupPostDay.day >= date_range.previous_start,
               RollupPostDay.day <= date_range.previous_end)
        .group_by(RollupPostDay.post_id)).all())
    return [{
        'rank': rank,
        'post_id': row.post_id,
        'body': bodies[row.post_id],
        'timestamp': posts[row.post_id].timestamp.replace(
            tzinfo=timezone.utc).isoformat(),
        'views': metric(int(row.views), int(before.get(row.post_id, 0))),
        'likes': int(row.likes),
        'replies': int(row.replies),
        'reposts': int(row.reposts),
        'link_clicks': int(row.link_clicks),
        'tips': int(row.tips)} for rank, row in enumerate(rows, 1)]


def hour_column():
    """SQL for the start of the UTC hour an event happened in. The unit and
    the format are literal columns, not bound values, so the select list and
    the GROUP BY are the same text for a driver that binds on the server."""
    occurred = AnalyticsEvent.occurred_at
    if db.session.get_bind().dialect.name == 'postgresql':
        return sa.func.date_trunc(sa.literal_column("'hour'"), occurred)
    return sa.func.strftime(sa.literal_column("'%Y-%m-%d %H'"), occurred)


def hour_start(value):
    """The naive UTC datetime the database gave for the start of an hour."""
    if isinstance(value, str):
        return datetime.strptime(value, '%Y-%m-%d %H')
    return value.replace(tzinfo=None)


def best_hour(creator, now=None):
    """The hour of the week in which the creator's audience is most active,
    from the events of the last RAW_DAYS days, or None when there are none.

    A slot is a weekday (0 Monday to 6 Sunday) and an hour (0 to 23) on the
    clock of the creator's time zone. Its score is the number of `post_view`,
    `like` and `link_click` events (BEST_HOUR_KINDS) that fell in it, each
    counting one. The best slot is the one with the highest score; a tie goes
    to the earliest weekday, then the earliest hour, so the same events always
    give the same answer. The events are counted per UTC hour in the database
    and each UTC hour belongs to the local hour it starts in (a zone with a
    half-hour offset puts it in the hour that contains its start), with the
    offset of the day it falls on, so a change of summer time is followed.
    """
    until = as_utc(now) if now else utcnow()
    since = until - timedelta(days=RAW_DAYS)
    zone_name = creator.effective_timezone()
    zone = pytz.timezone(zone_name)
    bucket = hour_column().label('bucket')
    scores = {}
    for start, number in db.session.execute(
            sa.select(bucket, sa.func.count())
            .where(AnalyticsEvent.creator_id == creator.id,
                   AnalyticsEvent.kind.in_(BEST_HOUR_KINDS),
                   AnalyticsEvent.occurred_at >= since,
                   AnalyticsEvent.occurred_at <= until)
            .group_by(bucket)).all():
        local = pytz.utc.localize(hour_start(start)).astimezone(zone)
        slot = (local.weekday(), local.hour)
        scores[slot] = scores.get(slot, 0) + number
    if not scores:
        return None
    best = min(scores, key=lambda slot: (-scores[slot], *slot))
    return {'weekday': best[0], 'hour': best[1], 'events': scores[best],
            'timezone': zone_name, 'days': RAW_DAYS}


def range_item(date_range):
    return {'key': date_range.key, 'days': date_range.days,
            'start': date_range.start.isoformat(),
            'end': date_range.end.isoformat(),
            'previous_start': date_range.previous_start.isoformat(),
            'previous_end': date_range.previous_end.isoformat()}


def dashboard(creator, key=None, start=None, end=None, now=None):
    """The dashboard of `creator` for the range `key` ('7', '28', '90' or
    'custom' with `start` and `end` as YYYY-MM-DD; 28 days when None).
    `now` is the current time when None. Raises AnalyticsError(400) for a
    range that is not one.

    Returns {'range': ..., 'timezone': ..., 'metrics': {followers_gained,
    followers_lost, views, engagements, engagement_rate, earnings_cents: each
    a metric()}, 'top_posts': [...], 'best_hour': {...} or None}."""
    zone_name = creator.effective_timezone()
    date_range = ranges.resolve(
        key, start, end, ranges.today_of(creator, now))
    return {
        'range': range_item(date_range), 'timezone': zone_name,
        'metrics': compare(
            creator_metrics(creator, zone_name, date_range),
            creator_metrics(creator, zone_name, date_range.previous())),
        'top_posts': top_posts(creator, date_range),
        'best_hour': best_hour(creator, now)}


def platform_totals(key=None, start=None, end=None, now=None):
    """The totals of the whole platform for a range, for an admin: the same
    figures as a creator's dashboard added up over every creator, and nothing
    about any one of them (no posts, no names, no audience). The dates of the
    range are UTC dates, because the platform has no time zone of its own, and
    only the ledger is cut at UTC bounds: the rollup days that are summed are
    each creator's own local days (`platform_metrics`).

    Returns {'range': ..., 'timezone': 'UTC', 'creators': the number of
    creators, 'metrics': ...}."""
    moment = as_utc(now) if now else utcnow()
    date_range = ranges.resolve(key, start, end, moment.date())
    creators = db.session.scalar(
        sa.select(sa.func.count()).select_from(User)
        .where(User.is_creator == sa.true()))
    return {
        'range': range_item(date_range), 'timezone': 'UTC',
        'creators': creators,
        'metrics': compare(platform_metrics(date_range),
                           platform_metrics(date_range.previous()))}
