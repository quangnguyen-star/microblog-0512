"""Moderation statistics for the transparency page."""
from collections import defaultdict
from datetime import timedelta
from statistics import median
import sqlalchemy as sa
from app import db
from app.models import Report, Decision, Appeal
from app.moderation.rules import REPORT_REASONS, DECISION_ACTIONS, TARGET_HOURS


def month_of(moment):
    return moment.strftime('%Y-%m')


def empty_month():
    return {
        'reports_by_reason': dict.fromkeys(REPORT_REASONS, 0),
        'decisions_by_outcome': dict.fromkeys(DECISION_ACTIONS, 0),
        'decided_within_target_pct': None,
        'median_hours_to_decision': None,
        'appeals_received': 0,
        'appeals_restored': 0,
    }


def monthly_stats():
    """Aggregate moderation activity per calendar month, newest first.

    Only counters are read: the queries select a few columns of the report,
    decision and appeal tables and never join to users or post bodies, so
    nothing here can identify a person or quote a post. Everything is bucketed
    in Python, which keeps it identical on SQLite and Postgres.
    """
    months = {}
    waits = defaultdict(list)

    def bucket(moment):
        return months.setdefault(month_of(moment), empty_month())

    reports = db.session.execute(
        sa.select(Report.reason, Report.created_at, Report.decided_at))
    for reason, created_at, decided_at in reports:
        counts = bucket(created_at)['reports_by_reason']
        counts[reason if reason in counts else 'other'] += 1
        if decided_at is not None:
            bucket(decided_at)
            waits[month_of(decided_at)].append(decided_at - created_at)

    decisions = db.session.execute(
        sa.select(Decision.action, Decision.created_at))
    for action, created_at in decisions:
        counts = bucket(created_at)['decisions_by_outcome']
        if action in counts:
            counts[action] += 1

    appeals = db.session.execute(
        sa.select(Appeal.status, Appeal.created_at))
    for status, created_at in appeals:
        month = bucket(created_at)
        month['appeals_received'] += 1
        if status == 'restored':
            month['appeals_restored'] += 1

    target = timedelta(hours=TARGET_HOURS)
    result = []
    for key in sorted(months, reverse=True):
        month = months[key]
        month_waits = waits[key]
        if month_waits:
            within = sum(1 for wait in month_waits if wait <= target)
            month['decided_within_target_pct'] = round(
                100 * within / len(month_waits), 1)
            month['median_hours_to_decision'] = round(
                median(wait.total_seconds() for wait in month_waits) / 3600,
                1)
        result.append({'month': key, **month})
    return result
