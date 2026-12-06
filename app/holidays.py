from datetime import datetime
import threading
import requests
from flask import current_app
from app.countries import CODE_PATTERN, country_name
from app.moderation import utcnow
from app.ttl_cache import TTLCache

UPSTREAM_TIMEOUT_SECONDS = 5
CACHE_TTL_SECONDS = 24 * 60 * 60
RETRY_AFTER_FAILURE_SECONDS = 60
NO_HOLIDAYS_STATUSES = (204, 404)
MAX_YEARS_AHEAD = 5
FAILED_KEY = 'failed'

cache = TTLCache(CACHE_TTL_SECONDS)
fetch_lock = threading.Lock()


def reset_cache():
    """Forget every cached answer and the failure marker. For tests."""
    cache.clear()


def parse_holidays(payload):
    """Return the nationwide public holidays of an upstream payload as
    (date, name) pairs in response order, or None when the payload is not a
    list of holiday entries.

    A holiday is nationwide when `global` is not false and, if a `types` list
    is present, it contains "Public".
    """
    if not isinstance(payload, list):
        return None
    found = []
    for entry in payload:
        if not isinstance(entry, dict):
            return None
        if entry.get('global') is False:
            continue
        types = entry.get('types')
        if isinstance(types, list) and 'Public' not in types:
            continue
        date_text = entry.get('date')
        name = entry.get('name')
        if not isinstance(date_text, str) or not isinstance(name, str):
            continue
        if not name.strip():
            continue
        found.append((date_text, name.strip()))
    return found


def fetch_holidays(year, code):
    """Ask the upstream for the holidays of a year. Returns None on failure.

    Only the exception class and the status code are logged: neither the
    exception text nor the upstream body can carry anything we want in a log.
    """
    url = '%s/%d/%s' % (current_app.config['NAGER_HOLIDAYS_URL'].rstrip('/'),
                        year, code)
    try:
        response = requests.get(url, timeout=UPSTREAM_TIMEOUT_SECONDS)
        if response.status_code in NO_HOLIDAYS_STATUSES:
            return []
        if response.status_code != 200:
            current_app.logger.warning(
                'Holiday request failed with status %s', response.status_code)
            return None
        holidays = parse_holidays(response.json())
    except Exception as exc:
        current_app.logger.warning('Holiday request failed: %s',
                                   type(exc).__name__)
        return None
    if holidays is None:
        current_app.logger.warning('Holiday response was not a holiday list')
    return holidays


def get_holidays(year, code):
    """Return the (date, name) pairs of the nationwide holidays of a year in a
    country, or None when the upstream could not say.

    An answer, an empty one included, is kept for a day and only a fresh one
    is served. After any failure the upstream is left alone for a minute for
    every country and year, so a slow upstream stalls one request, not all.
    """
    key = (year, code)
    holidays = cache.get(key)
    if holidays is not None:
        return holidays
    with fetch_lock:
        holidays = cache.get(key)
        if holidays is not None:
            return holidays
        if cache.get(FAILED_KEY) is not None:
            return None
        holidays = fetch_holidays(year, code)
        if holidays is None:
            cache.set(FAILED_KEY, True, ttl=RETRY_AFTER_FAILURE_SECONDS)
            return None
        cache.set(key, holidays)
        return holidays


def valid_country(country):
    return isinstance(country, str) and CODE_PATTERN.fullmatch(country)


def as_date(day):
    return day.date() if isinstance(day, datetime) else day


def year_in_range(year):
    this_year = utcnow().year
    return this_year <= year <= this_year + MAX_YEARS_AHEAD


def holiday_on(day, country):
    """Return the English name of the nationwide public holiday that `day` is
    in the country, or None when it is not one or the upstream cannot say.

    A datetime counts as its date. A year before the current UTC year or more
    than five years after it is not asked about, so an absurd date cannot
    draw an upstream error that pauses every lookup.
    """
    day = as_date(day)
    if not valid_country(country):
        return None
    if not year_in_range(day.year):
        return None
    holidays = get_holidays(day.year, country.upper())
    if holidays is None:
        return None
    wanted = day.isoformat()
    for date_text, name in holidays:
        if date_text == wanted:
            return name
    return None


def holiday_message(day, country):
    """Return "YYYY-MM-DD is <holiday> in <country name>", or None when `day`
    is not a nationwide public holiday there."""
    day = as_date(day)
    name = holiday_on(day, country)
    if name is None:
        return None
    code = country.upper()
    return '%s is %s in %s' % (day.isoformat(), name,
                               country_name(code) or code)
