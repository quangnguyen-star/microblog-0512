"""Practice interview rooms: the names and limits every module of the part
shares. `rooms.py` has the lifecycle of a room, `interview.py` its turns,
`plan.py` the question plan, `bank.py` the questions that need no Gemini and
`budget.py` the time and the database connection a request gives to Gemini.
"""
from flask_babel import lazy_gettext as _l
from app.services import RetryableError

CREATED = 'created'
IN_PROGRESS = 'in_progress'
COMPLETED = 'completed'
ABANDONED = 'abandoned'
OPEN_STATUSES = (CREATED, IN_PROGRESS)
# A room whose slot of the month is taken and whose first question is still
# being made (see rooms.create_room): nobody can open it yet, and it is
# dropped when its creation fails or is abandoned.
CREATING = 'creating'
IDLE_MINUTES = 30

# The states of a report (the practice_report row of a completed room): see
# app.practice.report.
PENDING = 'pending'
OK = 'ok'
UNAVAILABLE = 'unavailable'
FAILED = 'failed'
STATUSES = (PENDING, OK, UNAVAILABLE, FAILED)

LEVELS = ('junior', 'mid', 'senior')
LENGTHS = (5, 10)
MIN_SKILLS = 3
MAX_SKILLS = 6
# The fixed list a room's skills come from. The keys are what is stored and
# sent to Gemini; the labels are what a page shows.
SKILL_LABELS = {
    'communication': _l('Communication'),
    'problem_solving': _l('Problem solving'),
    'teamwork': _l('Teamwork'),
    'leadership': _l('Leadership'),
    'technical_depth': _l('Technical depth'),
    'time_management': _l('Time management'),
    'adaptability': _l('Adaptability'),
    'customer_focus': _l('Customer focus'),
}
SKILLS = tuple(SKILL_LABELS)


class PracticeError(RetryableError):
    """The error the practice interview services raise. A 429 carries
    `retry_after`, the seconds until the quota it hit starts again, which the
    API sends as Retry-After."""


def storable(text):
    """Whether the database can hold `text`: no NUL, which Postgres refuses
    in text, and nothing that cannot be encoded as UTF-8 (a lone surrogate)."""
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return '\x00' not in text


def scrub(text):
    """`text` without the characters `storable` refuses."""
    return text.encode('utf-8', 'ignore').decode('utf-8').replace('\x00', '')
