import re
import threading
import requests
from flask import current_app
from app.ttl_cache import TTLCache

UPSTREAM_TIMEOUT_SECONDS = 5
CACHE_TTL_SECONDS = 24 * 60 * 60
RETRY_AFTER_FAILURE_SECONDS = 60
LIST_KEY = 'countries'
FAILED_KEY = 'failed'
REGIONAL_INDICATOR_A = 0x1F1E6
CODE_PATTERN = re.compile(r'[A-Za-z]{2}')

cache = TTLCache(CACHE_TTL_SECONDS)
fetch_lock = threading.Lock()


def parse_countries(payload):
    """Return the valid (code, name) pairs of an upstream payload sorted by
    name, or None when the payload holds none."""
    if not isinstance(payload, list):
        return None
    found = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        code = entry.get('countryCode')
        name = entry.get('name')
        if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        found.setdefault(code.upper(), name.strip())
    if not found:
        return None
    return sorted(found.items(), key=lambda item: (item[1].casefold(),
                                                   item[0]))


def fetch_countries():
    """Ask the upstream for the country list. Returns None on any failure.

    Only the exception class and the status code are logged: neither the
    exception text nor the upstream body can carry anything we want in a log.
    """
    try:
        response = requests.get(current_app.config['NAGER_API_URL'],
                                timeout=UPSTREAM_TIMEOUT_SECONDS)
        if response.status_code != 200:
            current_app.logger.warning(
                'Country list request failed with status %s',
                response.status_code)
            return None
        countries = parse_countries(response.json())
    except Exception as exc:
        current_app.logger.warning('Country list request failed: %s',
                                   type(exc).__name__)
        return None
    if countries is None:
        current_app.logger.warning('Country list response had no usable '
                                   'entries')
    return countries


def get_countries():
    """Return the (code, name) pairs sorted by name, or None when there is
    no list to offer.

    A fresh list is kept for a day. When the upstream fails, the expired list
    is served if there is one and the upstream is left alone for a minute.
    """
    with fetch_lock:
        countries = cache.get(LIST_KEY)
        if countries is not None:
            return countries
        if cache.get(FAILED_KEY) is None:
            countries = fetch_countries()
            if countries is not None:
                cache.set(LIST_KEY, countries)
                return countries
            cache.set(FAILED_KEY, True, ttl=RETRY_AFTER_FAILURE_SECONDS)
        return cache.get_stale(LIST_KEY)


def country_name(code):
    """Return the name of a country code, or None when it is not known."""
    if not code:
        return None
    countries = get_countries()
    if countries is None:
        return None
    return dict(countries).get(code.upper())


def flag_emoji(code):
    """Return the flag of a two-letter country code, built from regional
    indicator characters, or an empty string for anything else."""
    if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
        return ''
    return ''.join(chr(REGIONAL_INDICATOR_A + ord(letter) - ord('A'))
                   for letter in code.upper())
