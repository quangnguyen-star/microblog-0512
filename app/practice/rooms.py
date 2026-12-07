"""Practice rooms: opening one, answering in it, finishing it and the idle
sweep.

A room moves created -> in_progress (the first answer) -> completed (the last
answer, or finish_room) or abandoned (30 minutes without activity, from
created or in_progress). Any other move is a 409, and so is an answer to a
room that is completed or abandoned. Every move is one conditional UPDATE, so
a sweep, a finish and an answer that race cannot both win.

A room is private to its owner: for anyone else, an administrator included,
it does not exist (404). Every function that writes commits, raises
PracticeError and logs nothing of what a user wrote. Messages use
lazy_gettext, because service code runs outside a request. The check order
is 404, 409, then 400.

A room takes its slot of the monthly quota before anything is asked of
Gemini: `create_room` locks the user, checks the quota and stores a
placeholder room (status `creating`, which nobody can open and the user's
pages do not list) in one transaction, and only then makes the plan and the
first question, which can take over a minute. Two starts of the same person
at the same moment take turns at that lock, so they cannot both fit. A start
that fails before the room is usable deletes its placeholder, and the sweep
deletes one a dead request left behind, so a creation that did not give a
room never costs one.

A room that was left with an answer nobody replied to (the request that saved
the answer died before the interviewer asked the next question) is picked up
by the next `get_room` or `submit_answer` once it has been still for two
minutes: the next question comes from the bank.
"""
from datetime import timedelta
import json
from flask import current_app
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db, gemini, usage
from app.models import PracticeReport, PracticeRoom
from app.moderation import utcnow
from app.practice import (
    ABANDONED, COMPLETED, CREATED, CREATING, IDLE_MINUTES, IN_PROGRESS,
    LENGTHS, LEVELS, MAX_SKILLS, MIN_SKILLS, OPEN_STATUSES, SKILLS,
    PracticeError, bank, interview, plan, quota, storable)
from app.practice.budget import Budget

# practice_room.role is a String(64) in the migration that has landed, and a
# second migration is not allowed, so a role is at most 64 characters. It is a
# literal and not read from the column: the limit is a promise to users and
# the tests, and a change of the column must not move it without notice.
ROLE_MAX = 64
MAX_ROOM_ID = 2 ** 63 - 1
# The rooms a user may open in a day with Gemini (checked only when there is a
# key, and counted when the start is made, whether or not it ends in a room).
# A start makes up to three calls, so this is at most 30 calls a user a day,
# whatever the monthly quota or the idle rooms that do not count.
USAGE_SCOPE = 'practice_open'
OPENINGS_PER_DAY = 10


def country_languages(user):
    """The language codes a room of `user` can be held in: English, then the
    language of the user's country when it is not English, the country is
    known and the bank has questions in that language. A country whose
    language has no bank gets English only."""
    languages = [bank.DEFAULT_LANGUAGE]
    language = bank.COUNTRY_LANGUAGES.get((user.country or '').upper())
    if (language is not None and language not in languages
            and language in bank.BANK):
        languages.append(language)
    return languages


def skills_of(room):
    """The skills `room` was opened with, in the order chosen."""
    return json.loads(room.skills_json or '[]')


def question_count(room):
    """How many questions of the plan `room` has (the length it was opened
    with, 5 or 10)."""
    return int(room.length)


def not_found():
    return PracticeError(404, _l('This practice room does not exist.'))


def clean_role(role):
    if not isinstance(role, str) or not role.strip():
        raise PracticeError(400, _l('Enter the role you are practising for.'))
    role = ' '.join(role.split())
    if len(role) > ROLE_MAX:
        raise PracticeError(400, _l(
            'The role can be at most %(max)d characters.', max=ROLE_MAX))
    if not storable(role):
        raise PracticeError(400, _l(
            'The role has a character that cannot be saved.'))
    return role


def clean_level(level):
    level = level.strip().lower() if isinstance(level, str) else level
    if level not in LEVELS:
        raise PracticeError(400, _l('Choose junior, mid or senior.'))
    return level


def clean_skills(skills):
    if not isinstance(skills, (list, tuple)) or not all(
            isinstance(skill, str) for skill in skills):
        raise PracticeError(400, _l('Choose the skills to practise.'))
    skills = [skill.strip().lower() for skill in skills]
    if any(skill not in SKILLS for skill in skills):
        raise PracticeError(400, _l('Choose skills from the list.'))
    if len(set(skills)) != len(skills):
        raise PracticeError(400, _l('Choose each skill only once.'))
    if not MIN_SKILLS <= len(skills) <= MAX_SKILLS:
        raise PracticeError(400, _l(
            'Choose %(min)d to %(max)d skills.',
            min=MIN_SKILLS, max=MAX_SKILLS))
    return skills


def clean_length(length):
    if isinstance(length, str):
        digits = length.strip()
        if digits.isdecimal() and len(digits) <= 3:
            length = int(digits)
    if isinstance(length, bool) or length not in LENGTHS:
        raise PracticeError(400, _l('Choose 5 or 10 questions.'))
    return int(length)


def clean_language(user, language):
    language = language.strip().lower() if isinstance(language, str) else ''
    if language not in country_languages(user):
        raise PracticeError(400, _l(
            'Choose English or the language of your country.'))
    return language


def find_room(user, room_id):
    """The room `room_id` of `user`. Someone else's room is a 404."""
    if (not isinstance(room_id, int) or isinstance(room_id, bool)
            or not 0 < room_id <= MAX_ROOM_ID):
        raise not_found()
    room = db.session.get(PracticeRoom, room_id)
    if room is None or room.user_id != user.id or room.status == CREATING:
        raise not_found()
    return room


def closed_message(room):
    """Why `room` takes no more answers."""
    if room.status == ABANDONED:
        return _l('This room was abandoned after %(minutes)d minutes without '
                  'activity. Start a new one.', minutes=IDLE_MINUTES)
    if room.status == COMPLETED:
        return _l('This room is finished.')
    return _l('Answer a question before you finish the room.')


def abandon_if_idle(room, now):
    """Abandon `room` when it is open and has had no activity for 30
    minutes, the same move the sweep makes, so that a room reads right
    before the job has run. True when it was abandoned now."""
    cutoff = now - timedelta(minutes=IDLE_MINUTES)
    if room.status not in OPEN_STATUSES or room.last_activity_at > cutoff:
        return False
    abandoned = db.session.execute(
        sa.update(PracticeRoom)
        .where(PracticeRoom.id == room.id,
               PracticeRoom.status.in_(OPEN_STATUSES),
               PracticeRoom.last_activity_at <= cutoff)
        .values(status=ABANDONED)
        .execution_options(synchronize_session=False)).rowcount
    if abandoned:
        db.session.commit()
    else:
        # A sweep, a finish or an answer got there first: read what it did,
        # so that the room is not reported open on the strength of what this
        # request loaded before.
        db.session.refresh(room)
    return bool(abandoned)


def complete(room_id, now):
    """Complete the room `room_id`, which has to be in_progress, and queue
    its report (a practice_report row, pending, for the scoring job). True
    when it was completed by this call. It takes the id, a plain value, and
    not the room: the room has been expired by the commits and the release
    of the session before this is called, and reading it again for its id
    would be a query for nothing."""
    done = db.session.execute(
        sa.update(PracticeRoom)
        .where(PracticeRoom.id == room_id,
               PracticeRoom.status == IN_PROGRESS)
        .values(status=COMPLETED, completed_at=now)
        .execution_options(synchronize_session=False)).rowcount
    if done != 1:
        db.session.rollback()
        return False
    if db.session.scalar(sa.select(PracticeReport.id).where(
            PracticeReport.room_id == room_id)) is None:
        plan_version, prompt_version = db.session.execute(
            sa.select(PracticeRoom.plan_version, PracticeRoom.prompt_version)
            .where(PracticeRoom.id == room_id)).one()
        db.session.add(PracticeReport(
            room_id=room_id, status='pending', plan_version=plan_version,
            prompt_version=prompt_version))
    db.session.commit()
    return True


def hold_slot(user_id, role, level, skills, language, length, now):
    """Take a room of the month for `user_id`: lock the user, check the quota
    and store a placeholder room (status `creating`) in one transaction, and
    return the placeholder's id. The placeholder counts toward the quota from
    here on, so no other start can take the same slot. Raises PracticeError
    429 when the month has no room left."""
    try:
        quota.lock_quota(user_id, now)
        room = PracticeRoom(
            user_id=user_id, role=role, level=level,
            skills_json=json.dumps(skills), language=language,
            length=str(length), status=CREATING, source='bank',
            created_at=now, last_activity_at=now)
        db.session.add(room)
        db.session.flush()
        room_id = room.id
        db.session.commit()
    except BaseException:
        db.session.rollback()
        raise
    return room_id


def release_slot(room_id):
    """Give back the slot of a room whose creation failed by deleting its
    placeholder. When even that fails, the placeholder stops counting after
    30 minutes without activity and the sweep deletes it."""
    try:
        db.session.rollback()
        db.session.execute(
            sa.delete(PracticeRoom)
            .where(PracticeRoom.id == room_id,
                   PracticeRoom.status == CREATING)
            .execution_options(synchronize_session=False))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            'Practice room %d did not give its slot back: %s',
            room_id, type(exc).__name__)


def open_held_room(room_id, items, plan_version, first, ai):
    """Make the placeholder `room_id` the room it was held for: its plan and
    its first turn `first`, status created. One conditional UPDATE moves it,
    so a placeholder that is gone (the sweep took it) is a 409 and nothing
    is stored. Returns the room."""
    moved = db.session.execute(
        sa.update(PracticeRoom)
        .where(PracticeRoom.id == room_id, PracticeRoom.status == CREATING)
        .values(status=CREATED, plan_json=json.dumps(items),
                plan_version=plan_version, prompt_version=plan.PROMPT_VERSION,
                source='ai' if ai else 'bank',
                last_activity_at=first.asked_at)
        .execution_options(synchronize_session=False)).rowcount
    if moved != 1:
        db.session.rollback()
        raise PracticeError(409, _l(
            'This room could not be opened. Start a new one.'))
    first.room_id = room_id
    db.session.add(first)
    db.session.commit()
    return db.session.get(PracticeRoom, room_id)


def create_room(user, role, level, skills, language, length, budget=None):
    """Open a room for `user` and ask its first question. Returns the room,
    in the state created.

    `role` is up to ROLE_MAX (64) characters, with no NUL or other character
    the database cannot hold, `level` junior, mid or senior, `skills` 3 to 6
    keys of app.practice.SKILLS, `language` one of country_languages(user)
    and `length` 5 or 10 questions, as a number or as text. A room asks
    exactly `length` questions, so it cannot hold more skills than that. The
    plan is made by Gemini when the key is set, else from the built-in plan,
    and the question is phrased by Gemini or comes from the bank.

    The slot of the monthly quota is taken first, atomically (see the module
    note), and given back when the room cannot be made. With a key, a start
    also takes one of OPENINGS_PER_DAY a day, and is refused with a 429 when
    they are spent: no key, no count.

    Gemini is called up to three times (the plan, the one repair of it, the
    first question) and each call can take a minute, so a page that calls this
    shows a working state. `budget`, a Budget, is the time they have
    together (75 seconds when it is not given): a repair or a question that
    has no time left is not asked for, and the built-in plan or the bank
    takes its place. No database connection is held while Gemini is called.
    The source of the room is `ai` unless it has no key or no Gemini call
    gave it anything (the built-in plan and a bank question), in which case
    it is `bank` and never calls Gemini again.

    Raises PracticeError 400 for any field that is not valid, 429 when the
    month or the day has no room left (retry_after is the seconds until it
    starts again)."""
    budget = Budget() if budget is None else budget
    role = clean_role(role)
    level = clean_level(level)
    skills = clean_skills(skills)
    length = clean_length(length)
    if len(skills) > length:
        raise PracticeError(400, _l(
            'Choose at most %(max)d skills for a room of %(max)d '
            'questions.', max=length))
    language = clean_language(user, language)
    user_id = user.id
    use_ai = gemini.gemini_enabled()
    now = utcnow()
    room_id = hold_slot(user_id, role, level, skills, language, length, now)
    try:
        if use_ai and not usage.reserve(
                USAGE_SCOPE, user_id, OPENINGS_PER_DAY, 'day'):
            raise PracticeError(429, _l(
                'You have started %(max)d practice rooms with AI today. '
                'Try again tomorrow.', max=OPENINGS_PER_DAY),
                retry_after=quota.day_retry_after(now))
        items, plan_version = plan.make_plan(
            user_id, role, level, skills, length, use_ai, budget)
        first, phrased = interview.first_question(
            interview.Facts(None, user_id, role, level, language, use_ai),
            items, budget)
        ai = use_ai and (plan_version == plan.PLAN_VERSION or phrased)
        return open_held_room(room_id, items, plan_version, first, ai)
    except BaseException:
        release_slot(room_id)
        raise


def recover_stranded(room, now):
    """Pick `room` up when it is stuck on an answer nobody replied to (see
    interview.stranded_answer): ask the next question from the bank, or
    complete the room when that answer was the last. True when it was stuck."""
    answer = interview.stranded_answer(room, now)
    if answer is None:
        return False
    if interview.resume(room, answer):
        complete(room.id, now)
    return True


def get_room(user, room_id):
    """The room `room_id` of `user`. A room that has been idle for 30
    minutes is abandoned first (and one that a sweep abandoned meanwhile is
    read as abandoned: `closed_message(room)` says why a room is not open),
    and a room stuck on an answer for two minutes gets its next question from
    the bank. A room that is not the user's is a 404."""
    room = find_room(user, room_id)
    now = utcnow()
    abandon_if_idle(room, now)
    recover_stranded(room, now)
    return room


def as_number(value):
    """`value` as a turn number: an integer, or its digits as text, which
    is what a form posts. None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdecimal():
        digits = value.strip()
        return int(digits) if len(digits) <= 6 else None
    return None


def submit_answer(user, room_id, text, *, question_number=None, budget=None):
    """Answer the open question of a room and let the interviewer go on: a
    follow-up, the next question, or the end of the room. Returns the room.
    While the interviewer is still working on the next question the room
    shows no open question, and an answer is a 409.

    `question_number` is the number of the question being answered, the
    `number` of `interview.pending_question(room)` on the page the answer
    was written on (a form posts it). When it is given and is not the number
    of the open question, the answer is a 409 and nothing is saved: a
    request that arrives twice, the second one after the first has finished,
    would otherwise be taken as the answer to the next question.

    Gemini can take a minute to answer (up to two calls: a follow-up
    decision, then the next question), so a page that calls this shows a
    working state. The answer is saved before Gemini is asked, and `budget`,
    a Budget, is the time the calls have together (75 seconds when it is not
    given): a follow-up decision is not asked for with less than 20 seconds
    left, a question with none, and the bank takes the question's place. No
    database connection is held while Gemini is called.

    Raises PracticeError: 404; 409 when the room is completed or abandoned
    (a room idle for 30 minutes is abandoned by this call and answers 409
    too), has no open question, or `question_number` is not the open
    question (a room stuck on a stranded answer is picked up by this call,
    and the answer is a 409 as well: the next question is new to the
    candidate); 400 when the answer is blank, over 2,000 characters or has
    a NUL or another character that cannot be saved (a late answer to a
    quick question too). An answer to a quick question that is later than
    its 60 seconds and 5 of grace is stored as "(no answer: time ran out)"."""
    budget = Budget() if budget is None else budget
    room = find_room(user, room_id)
    now = utcnow()
    abandon_if_idle(room, now)
    if room.status not in OPEN_STATUSES:
        raise PracticeError(409, closed_message(room))
    question = interview.pending_question(room)
    if question is None:
        if recover_stranded(room, now):
            if room.status not in OPEN_STATUSES:
                raise PracticeError(409, closed_message(room))
            raise PracticeError(409, _l(
                'The next question is ready. Reload the room to see it.'))
        raise PracticeError(409, _l(
            'The interviewer is still preparing the next question.'))
    if (question_number is not None
            and as_number(question_number) != question.number):
        raise PracticeError(409, _l(
            'That question is no longer the open one. Reload the room to '
            'see the question that is.'))
    answer, late = interview.record_answer(room, question, text, now)
    if interview.advance(room, question, answer, late, budget):
        complete(room_id, utcnow())
    return room


def finish_room(user, room_id):
    """End a room early, or end it after its last answer: an in_progress room
    becomes completed and its report is queued. Returns the room. Raises 404,
    or 409 for a room that has no answer yet or is already completed or
    abandoned."""
    room = find_room(user, room_id)
    now = utcnow()
    abandon_if_idle(room, now)
    if room.status != IN_PROGRESS or not complete(room_id, now):
        raise PracticeError(409, closed_message(room))
    return room


def sweep_idle(now=None):
    """Abandon every open room with no activity for 30 minutes, and delete
    the placeholder of a start that died without giving its slot back: the
    idle half of the practice job. Returns {'abandoned': how many}."""
    cutoff = (now or utcnow()) - timedelta(minutes=IDLE_MINUTES)
    abandoned = db.session.execute(
        sa.update(PracticeRoom)
        .where(PracticeRoom.status.in_(OPEN_STATUSES),
               PracticeRoom.last_activity_at <= cutoff)
        .values(status=ABANDONED)
        .execution_options(synchronize_session=False)).rowcount
    db.session.execute(
        sa.delete(PracticeRoom)
        .where(PracticeRoom.status == CREATING,
               PracticeRoom.last_activity_at <= cutoff)
        .execution_options(synchronize_session=False))
    db.session.commit()
    return {'abandoned': abandoned}
