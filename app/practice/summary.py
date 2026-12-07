"""The numbers behind the Practice page and the admin's view of it.

`practice_summary(user)` is the user's own page: their rooms, how their
scores moved skill by skill and what is left of this month's quota.
`admin_counts()` is the administrators' view and holds counts only: how many
rooms and reports there are in each state, how many links are live and how
many rooms each user has used of their quota. It never reads an answer, a
question or a report's text.
"""
import sqlalchemy as sa
from app import db
from app.models import (
    PracticeReport, PracticeRoom, PracticeShare, User)
from app.moderation import utcnow
from app.practice import (
    ABANDONED, COMPLETED, CREATED, CREATING, IN_PROGRESS, OK, SKILL_LABELS,
    STATUSES)
from app.practice.quota import (
    counted_rooms, iso, limit_of, month_bounds, quota_status)
from app.practice.report import overall_value, stored_list

ROOM_STATUSES = (CREATED, IN_PROGRESS, COMPLETED, ABANDONED)
ROOMS_SHOWN = 50
USERS_SHOWN = 50


def room_rows(user, limit):
    """The newest `limit` rooms of `user` with the status and the overall
    score of their reports. A room that is still being made is not one yet."""
    return db.session.execute(
        sa.select(PracticeRoom.id, PracticeRoom.role, PracticeRoom.level,
                  PracticeRoom.status, PracticeRoom.language,
                  PracticeRoom.length, PracticeRoom.created_at,
                  PracticeRoom.completed_at, PracticeReport.status.label(
                      'report_status'), PracticeReport.overall)
        .outerjoin(PracticeReport, PracticeReport.room_id == PracticeRoom.id)
        .where(PracticeRoom.user_id == user.id,
               PracticeRoom.status != CREATING)
        .order_by(PracticeRoom.id.desc()).limit(limit)).all()


def score_points(user, limit):
    """The skill scores of the newest `limit` ok reports of `user`, oldest
    first, as {skill: [{room_id, at, score}]}. A skill with no evidence in a
    room has no point for it."""
    rows = db.session.execute(
        sa.select(PracticeReport.room_id, PracticeRoom.completed_at,
                  PracticeReport.skills_json)
        .join(PracticeRoom, PracticeRoom.id == PracticeReport.room_id)
        .where(PracticeRoom.user_id == user.id, PracticeReport.status == OK)
        .order_by(PracticeRoom.id.desc()).limit(limit)).all()
    points = {}
    for row in reversed(rows):
        for entry in stored_list(row.skills_json):
            if entry.get('score') is None:
                continue
            points.setdefault(entry.get('skill'), []).append({
                'room_id': row.room_id,
                'at': row.completed_at and iso(row.completed_at),
                'score': entry['score']})
    return points


def practice_summary(user, now=None, limit=ROOMS_SHOWN):
    """The Practice page of `user`: {quota (see quota_status), rooms (newest
    first: id, role, level, status, language, length, created_at, report
    status or None and overall or None), scores (a list of {skill, label,
    points}, one for each skill the user has been scored on)}."""
    rooms = [{
        'id': row.id, 'role': row.role, 'level': row.level,
        'status': row.status, 'language': row.language,
        'length': int(row.length), 'created_at': iso(row.created_at),
        'report_status': row.report_status,
        'overall': overall_value(row.overall)}
        for row in room_rows(user, limit)]
    scores = [{'skill': skill, 'label': SKILL_LABELS.get(skill, skill),
               'points': points}
              for skill, points in score_points(user, limit).items()]
    return {'quota': quota_status(user, now), 'rooms': rooms,
            'scores': scores}


def count_by(column, names):
    """How many rows of the column's table have each of `names`, as a dict
    with every name in it."""
    counts = dict.fromkeys(names, 0)
    for name, number in db.session.execute(
            sa.select(column, sa.func.count()).group_by(column)):
        if name in counts:
            counts[name] = number
    return counts


def admin_counts(now=None, users_shown=USERS_SHOWN):
    """The administrators' view, counts only: {rooms (by status), reports
    (by status), shares (live links), month, users: the `users_shown` users who
    used most of this month's rooms, each {user_id, username, used, limit}}."""
    now = now or utcnow()
    counted = counted_rooms(now).subquery()
    busiest = db.session.execute(
        sa.select(counted.c.user_id, sa.func.count().label('used'))
        .group_by(counted.c.user_id)
        .order_by(sa.func.count().desc(), counted.c.user_id)
        .limit(users_shown)).all()
    owners = {user.id: user for user in db.session.scalars(
        sa.select(User).where(User.id.in_([row.user_id for row in busiest])))}
    return {
        'rooms': count_by(PracticeRoom.status, ROOM_STATUSES),
        'reports': count_by(PracticeReport.status, STATUSES),
        'shares': db.session.scalar(
            sa.select(sa.func.count()).select_from(PracticeShare)
            .where(PracticeShare.revoked_at.is_(None))),
        'month': now.strftime('%Y-%m'),
        'resets_at': iso(month_bounds(now)[1]),
        'users': [{'user_id': row.user_id,
                   'username': owners[row.user_id].username,
                   'used': row.used,
                   'limit': limit_of(owners[row.user_id])}
                  for row in busiest]}
