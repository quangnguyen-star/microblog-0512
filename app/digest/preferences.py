"""A user's digest settings: whether the weekly digest is on, the ISO weekday
it comes on and the time zone its 09:00 is read in. The settings page and the
API both change them here."""
from flask_babel import lazy_gettext as _l
import pytz
from app import db
from app.digest import DigestError

# The day names in ISO order, 1 (Monday) to 7 (Sunday).
WEEKDAYS = (_l('Monday'), _l('Tuesday'), _l('Wednesday'), _l('Thursday'),
            _l('Friday'), _l('Saturday'), _l('Sunday'))
KEYS = ('enabled', 'day', 'timezone')


def digest_settings(user):
    """The settings of `user` as {enabled, day, timezone}."""
    return {'enabled': bool(user.digest_enabled), 'day': user.digest_day,
            'timezone': user.timezone}


def checked_enabled(value):
    if not isinstance(value, bool):
        raise DigestError(400, _l('enabled must be true or false.'))
    return value


def checked_day(value):
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 1 <= value <= len(WEEKDAYS):
        raise DigestError(400, _l(
            'day must be a whole number from 1 (Monday) to 7 (Sunday).'))
    return value


def checked_timezone(value):
    """The name of a time zone pytz knows, spelled as pytz spells it."""
    if not isinstance(value, str) or value not in pytz.all_timezones_set:
        raise DigestError(400, _l(
            'timezone must be a time zone name such as Europe/London.'))
    return value


CHECKS = {'enabled': checked_enabled, 'day': checked_day,
          'timezone': checked_timezone}


def update_digest_settings(user, changes):
    """Change the settings of `user` to the ones `changes` names (any of
    enabled, day and timezone; the rest stay as they are), commit, and return
    the settings. Every value is checked before any is applied, and a bad one
    is a 400 that leaves all of them as they were. So is a key that is not a
    setting, which would otherwise be dropped without a word (a misspelt
    `timezoen` saved nothing and answered 200), and a request that names
    none."""
    unknown = sorted(str(key) for key in changes if key not in KEYS)
    if unknown:
        raise DigestError(400, _l(
            'Unknown digest setting: %(names)s. The settings are enabled, '
            'day and timezone.', names=', '.join(unknown)))
    if not changes:
        raise DigestError(400, _l(
            'Send at least one of enabled, day and timezone.'))
    checked = {key: CHECKS[key](changes[key])
               for key in KEYS if key in changes}
    if 'enabled' in checked:
        user.digest_enabled = checked['enabled']
    if 'day' in checked:
        user.digest_day = checked['day']
    if 'timezone' in checked:
        user.timezone = checked['timezone']
    db.session.commit()
    return digest_settings(user)


def selected_timezone(current):
    """The time zone the settings form preselects for a stored `current`: the
    name itself, or UTC when none is stored or it is not a name pytz knows.
    The digest job reads such a user's clock as UTC, so the form shows what
    is in use rather than leaving the choice to the browser, which would
    preselect the first name of the list."""
    return current if current in pytz.all_timezones_set else 'UTC'


def timezone_choices(current):
    """The time zone names the settings page offers: the ones in common use,
    and `current` when it is a zone outside them, so saving the form again
    does not change it."""
    names = list(pytz.common_timezones)
    if current in pytz.all_timezones_set and current not in names:
        names.append(current)
    return names
