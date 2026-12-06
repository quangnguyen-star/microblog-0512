"""The report of a finished room, as its owner reads it.

Completing a room queues a `practice_report` row, `pending`. The scoring job
(`app.practice.scoring`) moves it to `ok` (Gemini scored it), `unavailable`
(there was no Gemini key: the page says so and still shows the answers
grouped by skill) or, after 3 attempts, `failed`, which the owner can retry
(`scoring.retry_scoring`). A report is private: `get_report` answers 404 for
anyone but the room's owner, an administrator included.

`practice_report.overall` is an integer column, so the mean of the scored
skills is stored in tenths (3.7 is 37, OVERALL_SCALE) and read back as a
number with one decimal. Each entry of `skills_json` is {skill, score 1-5 or
None, rationale or None, evidence [answer turn numbers]}; a skill with no
evidence has a score of None and is left out of the mean. `strengths_json`
and `improvements_json` are lists of {text, turns}, every cited turn one of
the room's answers.

The messages are lazy: str() them only inside a request.
"""
import json
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from app import db
from app.models import PracticeReport
from app.practice import (
    ABANDONED, OPEN_STATUSES, SKILL_LABELS, PracticeError, rooms)
from app.practice.interview import CANDIDATE, INTERVIEWER, turns_of

PENDING = 'pending'
OK = 'ok'
UNAVAILABLE = 'unavailable'
FAILED = 'failed'
STATUSES = (PENDING, OK, UNAVAILABLE, FAILED)
MAX_ATTEMPTS = 3
OVERALL_SCALE = 10

UNAVAILABLE_TEXT = _l('AI scoring unavailable')
PENDING_TEXT = _l('Your report is being prepared.')
FAILED_TEXT = _l('This report could not be scored. You can try again.')
NOT_ENOUGH_EVIDENCE = _l('Not enough evidence')


def overall_value(tenths):
    """The overall score a stored `overall` stands for: a number with one
    decimal, or None."""
    return None if tenths is None else tenths / OVERALL_SCALE


def overall_tenths(skills):
    """The mean of the scored skills in tenths, rounded half up, or None
    when no skill was scored. `skills` is a list of entries of skills_json."""
    scores = [skill['score'] for skill in skills
              if skill.get('score') is not None]
    if not scores:
        return None
    return (2 * OVERALL_SCALE * sum(scores) + len(scores)) // (2 * len(scores))


def stored_list(text):
    """A JSON list read from a report column; an empty one when the column
    holds anything else."""
    try:
        value = json.loads(text or '[]')
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def queue_report(room_id, plan_version, prompt_version, now):
    """Add the pending report of room `room_id` unless it has one: one
    INSERT ... ON CONFLICT DO NOTHING on the unique room, so two callers
    cannot make two. Returns how many rows were added (0 or 1); the caller
    commits."""
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    return db.session.execute(
        insert(PracticeReport)
        .values(room_id=room_id, status=PENDING, attempts=0,
                plan_version=plan_version, prompt_version=prompt_version,
                created_at=now)
        .on_conflict_do_nothing(index_elements=['room_id'])).rowcount


def answers_by_skill(room, turns):
    """The candidate's answers in `turns`, grouped by the skill they were
    given for, in the order the room's skills were chosen: a list of
    {skill, label, answers: [{number, question, text, follow_up}]}, where
    `question` is the interviewer turn the answer replies to."""
    asked = {turn.number: turn.text for turn in turns
             if turn.speaker == INTERVIEWER}
    groups = {skill: [] for skill in rooms.skills_of(room)}
    for turn in turns:
        if turn.speaker == CANDIDATE and turn.skill in groups:
            groups[turn.skill].append({
                'number': turn.number, 'question': asked.get(turn.number - 1),
                'text': turn.text, 'follow_up': turn.follow_up})
    return [{'skill': skill, 'label': SKILL_LABELS[skill],
             'answers': answers}
            for skill, answers in groups.items()]


def skill_views(report):
    """The skills of an `ok` report as a page shows them."""
    views = []
    for entry in stored_list(report.skills_json):
        skill = entry.get('skill')
        scored = entry.get('score') is not None
        views.append({
            'skill': skill, 'label': SKILL_LABELS.get(skill, skill),
            'score': entry.get('score'),
            'rationale': entry.get('rationale'),
            'evidence': entry.get('evidence') or [],
            'note': None if scored else NOT_ENOUGH_EVIDENCE})
    return views


def message_of(status):
    """The line a page shows above a report that is not scored, or None."""
    return {PENDING: PENDING_TEXT, UNAVAILABLE: UNAVAILABLE_TEXT,
            FAILED: FAILED_TEXT}.get(status)


def report_view(room, report, turns):
    """The owner's view of the report of `room`: a dict with the room's role
    and level, the report's `status`, `message` (a line for a report that is
    not scored), `overall` (one decimal, or None), `skills`, `strengths` and
    `improvements`, the `answers` grouped by skill, `retryable` and the
    versions."""
    scored = report.status == OK
    return {
        'room_id': room.id, 'role': room.role, 'level': room.level,
        'language': room.language, 'status': report.status,
        'message': message_of(report.status),
        'overall': overall_value(report.overall) if scored else None,
        'skills': skill_views(report) if scored else [],
        'strengths': stored_list(report.strengths_json) if scored else [],
        'improvements': (
            stored_list(report.improvements_json) if scored else []),
        'answers': answers_by_skill(room, turns),
        'retryable': report.status in (FAILED, UNAVAILABLE),
        'plan_version': report.plan_version,
        'prompt_version': report.prompt_version}


def get_report(user, room_id):
    """The report of the room `room_id` of `user`, as `report_view` makes it.

    Raises PracticeError: 404 for a room that is not the user's (an
    administrator's included), an id that cannot be one, or an abandoned
    room, which has no report; 409 for a room that is still open. A
    completed room whose report row is missing reads as pending: the job
    recreates the row."""
    room = rooms.find_room(user, room_id)
    if room.status in OPEN_STATUSES:
        raise PracticeError(409, _l(
            'Finish the room to get its report.'))
    if room.status == ABANDONED:
        raise PracticeError(404, _l('This practice room has no report.'))
    report = db.session.scalar(sa.select(PracticeReport).where(
        PracticeReport.room_id == room.id))
    if report is None:
        report = PracticeReport(
            room_id=room.id, status=PENDING, plan_version=room.plan_version,
            prompt_version=room.prompt_version)
    turns = turns_of(room)
    return report_view(room, report, turns)
