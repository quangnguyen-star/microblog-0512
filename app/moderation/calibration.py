"""Calibration of the AI scoring assistant: how often its suggestions match
what moderators decided.

Read-only. The report is computed in Python from the rows the one query
returns, so it is identical on SQLite and Postgres, and it carries ids and
counts only: no post text and no names.
"""
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.models import Decision, ModerationScore
from app.moderation import ModerationError, utcnow
from app.moderation.rubric import current_rubric, get_version
from app.moderation.rules import CRITERIA, DECISION_ACTIONS
from app.moderation.scores import criterion_action, is_scored

DATE_FORMAT = '%Y-%m-%d'
DATE_PATTERN = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
DEFAULT_DAYS = 30
DISAGREEMENT_LIMIT = 20
DROPPED_BAD_EVIDENCE = 'bad_evidence'


def parse_day(value):
    """A date from None, a date or a YYYY-MM-DD string, or a 400."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and DATE_PATTERN.fullmatch(value):
        try:
            return datetime.strptime(value, DATE_FORMAT).date()
        except ValueError:
            pass
    raise ModerationError(400, _l('Dates must look like YYYY-MM-DD.'))


def resolve_range(date_from, date_to):
    """(from, to) as dates, with the defaults filled in, or a 400."""
    first = parse_day(date_from)
    last = parse_day(date_to) or utcnow().date()
    if first is None:
        try:
            first = last - timedelta(days=DEFAULT_DAYS - 1)
        except OverflowError:
            first = date.min
    if first > last:
        raise ModerationError(
            400, _l('The start date cannot be after the end date.'))
    return first, last


def resolve_version(version):
    """The RubricVersion asked for, the current one when `version` is None,
    or a 400."""
    if version is None:
        return current_rubric()
    if isinstance(version, str) and re.fullmatch(r'[0-9]{1,10}', version):
        version = int(version)
    rubric = get_version(version) if not isinstance(version, bool) else None
    if rubric is None:
        raise ModerationError(400, _l('Unknown rubric version.'))
    return rubric


def agreement(agreed, total):
    return {'agreed': agreed, 'total': total,
            'rate': round(agreed / total, 2) if total else None}


def iso(moment):
    return moment.replace(tzinfo=timezone.utc).isoformat()


def range_rows(version_id, first, last):
    """One row per decision in the range, newest first, with the post's score
    row at the version when there is one. Columns of the score row are None
    for a decision whose post has no row at that version."""
    start = datetime.combine(first, time.min)
    end = datetime.combine(last, time.max)
    return db.session.execute(
        sa.select(
            Decision.id, Decision.post_id, Decision.action,
            Decision.created_at, ModerationScore.status,
            ModerationScore.suggestion, ModerationScore.dropped_count,
            ModerationScore.criteria_json)
        .select_from(Decision)
        .outerjoin(
            ModerationScore, sa.and_(
                ModerationScore.post_id == Decision.post_id,
                ModerationScore.rubric_version_id == version_id))
        .where(Decision.created_at >= start, Decision.created_at <= end)
        .order_by(Decision.created_at.desc(), Decision.id.desc())).all()


def stored_criteria(criteria_json):
    try:
        criteria = json.loads(criteria_json) if criteria_json else {}
    except ValueError:
        return {}
    return criteria if isinstance(criteria, dict) else {}


def calibration_report(version=None, date_from=None, date_to=None):
    """The agreement of the AI suggestions at one rubric version with the
    decisions made between two dates, both included, in UTC.

    `version` is a version number (an int or digits), `date_from` and
    `date_to` are dates or YYYY-MM-DD strings; None means the current
    version, 29 days before the end date, and today. Anything else that does
    not parse, a range that ends before it starts and a version that does not
    exist are ModerationError 400. A range or a version with nothing in it
    answers zeros and null rates.
    """
    rubric = resolve_version(version)
    first, last = resolve_range(date_from, date_to)

    decisions = scored = dropped_total = 0
    dropped = dict.fromkeys(CRITERIA, 0)
    agreed = total = 0
    per_criterion = {name: [0, 0] for name in CRITERIA}
    confusion = {suggested: dict.fromkeys(DECISION_ACTIONS, 0)
                 for suggested in DECISION_ACTIONS}
    disagreements = []

    for (decision_id, post_id, action, created_at, status, suggestion,
         dropped_count, criteria_json) in range_rows(rubric.id, first, last):
        decisions += 1
        if status != 'scored':
            continue
        scored += 1
        dropped_total += dropped_count or 0
        criteria = stored_criteria(criteria_json)
        for name in CRITERIA:
            entry = criteria.get(name)
            if isinstance(entry, dict) \
                    and entry.get('dropped') == DROPPED_BAD_EVIDENCE:
                dropped[name] += 1
            if is_scored(entry):
                per_criterion[name][1] += 1
                if criterion_action(entry['score']) == action:
                    per_criterion[name][0] += 1
        if suggestion not in DECISION_ACTIONS \
                or action not in DECISION_ACTIONS:
            continue
        total += 1
        confusion[suggestion][action] += 1
        if suggestion == action:
            agreed += 1
        elif len(disagreements) < DISAGREEMENT_LIMIT:
            disagreements.append({
                'decision_id': decision_id,
                'post_id': post_id,
                'suggested': suggestion,
                'decided': action,
                'decided_at': iso(created_at),
                'url': f'/moderation/post/{post_id}',
            })

    return {
        'version': rubric.id,
        'from': first.isoformat(),
        'to': last.isoformat(),
        'decisions': decisions,
        'scored': scored,
        'not_scored': decisions - scored,
        'criteria_dropped': {'total': dropped_total, **dropped},
        'agreement': {
            'overall': agreement(agreed, total),
            'per_criterion': {name: agreement(*per_criterion[name])
                              for name in CRITERIA},
        },
        'confusion': confusion,
        'recent_disagreements': disagreements,
    }
