"""Date ranges of the analytics dashboard and the previous range of the same
length.

A range is a run of whole calendar days in the creator's time zone, first and
last day both included. The ranges on offer are the last 7, 28 and 90 days
(the last day is today) and a custom range of at most 365 days that ends today
or earlier. The previous range is the run of the same number of days that ends
the day before this one starts, so the two never overlap and the numbers of the
dashboard can be set side by side.
"""
from datetime import date, timedelta
import re
from typing import NamedTuple
from flask_babel import lazy_gettext as _l
from app.analytics import AnalyticsError
from app.analytics.events import as_utc, local_day
from app.moderation import utcnow

PRESET_DAYS = (7, 28, 90)
DEFAULT_RANGE = '28'
CUSTOM = 'custom'
MAX_DAYS = 365
# A custom range may not start before this: the date arithmetic of the
# previous range stays far from the edge of what a date can hold.
EARLIEST = date(2000, 1, 1)
DAY_FORMAT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


class DateRange(NamedTuple):
    """`key` is '7', '28', '90' or 'custom'; `start` and `end` are the first
    and the last day of the range."""
    key: str
    start: date
    end: date

    @property
    def days(self):
        return (self.end - self.start).days + 1

    @property
    def previous_end(self):
        return self.start - timedelta(days=1)

    @property
    def previous_start(self):
        return self.previous_end - timedelta(days=self.days - 1)

    def previous(self):
        """The range of the same length just before this one."""
        return DateRange(self.key, self.previous_start, self.previous_end)


def today_of(creator, now=None):
    """The calendar day it is now in the creator's time zone."""
    moment = as_utc(now) if now else utcnow()
    return local_day(moment, creator.effective_timezone())


def parse_day(value, name):
    """The date `value` writes as YYYY-MM-DD, or a 400."""
    if isinstance(value, str) and DAY_FORMAT.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise AnalyticsError(
        400, _l('%(name)s must be a date written YYYY-MM-DD.', name=name))


def custom_range(start, end, today):
    if not start or not end:
        raise AnalyticsError(
            400, _l('A custom range needs a from date and a to date.'))
    start = parse_day(start, 'from')
    end = parse_day(end, 'to')
    if start < EARLIEST:
        raise AnalyticsError(400, _l('A range cannot start before 2000.'))
    if end < start:
        raise AnalyticsError(
            400, _l('The range cannot end before it starts.'))
    if end > today:
        raise AnalyticsError(
            400, _l('The range cannot end in the future.'))
    if (end - start).days + 1 > MAX_DAYS:
        raise AnalyticsError(
            400, _l('A custom range can cover at most %(days)d days.',
                    days=MAX_DAYS))
    return DateRange(CUSTOM, start, end)


def resolve(key, start, end, today):
    """The range a request asks for. `key` is '7', '28', '90' or 'custom'
    (the default range when blank or None); `start` and `end` are the from and
    to dates of a custom range as written, and are not read for another key.
    Raises AnalyticsError(400) for anything else."""
    key = key or DEFAULT_RANGE
    if key == CUSTOM:
        return custom_range(start, end, today)
    if key in [str(days) for days in PRESET_DAYS]:
        return DateRange(key, today - timedelta(days=int(key) - 1), today)
    raise AnalyticsError(400, _l('range must be 7, 28, 90 or custom.'))
