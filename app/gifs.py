import re
import requests
from flask import current_app
from app.ttl_cache import TTLCache

MAX_RESULTS = 8
MAX_WORD_LENGTH = 50
MAX_URL_LENGTH = 512
UPSTREAM_TIMEOUT_SECONDS = 5
CACHE_TTL_SECONDS = 600
RATE_LIMIT_PAUSE_SECONDS = 60
PAUSED = 'paused'

# The host is matched label by label, so a port, user info, a backslash or a
# look-alike such as evilgiphy.com or giphy.com.example.com never passes.
GIPHY_URL = re.compile(
    r'https://(?:[a-z0-9-]+\.)*giphy\.com(?:[/?#][^\s\\]*)?', re.IGNORECASE)

results_cache = TTLCache(CACHE_TTL_SECONDS)
rate_limit_pause = TTLCache(RATE_LIMIT_PAUSE_SECONDS, max_entries=1)


class GifUnavailable(Exception):
    pass


def is_giphy_url(url):
    return (isinstance(url, str) and len(url) <= MAX_URL_LENGTH
            and url.isascii() and url.isprintable()
            and GIPHY_URL.fullmatch(url) is not None)


def normalize_word(word):
    return ' '.join(word.split()).lower()[:MAX_WORD_LENGTH].rstrip()


def unavailable(reason):
    # The GIPHY key travels in the request URL, which a requests exception
    # message or an upstream body can repeat. Only a class name or a status
    # code ever reaches the log, never the message or the body.
    current_app.logger.warning('GIF search unavailable: %s', reason)
    return GifUnavailable()


def parse_gifs(payload):
    data = payload['data']
    if not isinstance(data, list):
        raise TypeError('data is not a list')
    found = []
    for item in data:
        url = item['images']['fixed_height']['url']
        if not is_giphy_url(url):
            continue
        title = item.get('title')
        found.append({'id': str(item['id']), 'url': url,
                      'title': title if isinstance(title, str) else ''})
        if len(found) == MAX_RESULTS:
            break
    return found


def fetch(word, api_key):
    try:
        response = requests.get(
            current_app.config['GIPHY_API_URL'],
            params={'api_key': api_key, 'q': word, 'limit': MAX_RESULTS,
                    'rating': 'g'},
            timeout=UPSTREAM_TIMEOUT_SECONDS)
    except Exception as error:
        raise unavailable('request failed: ' + type(error).__name__) from None
    if response.status_code == 429:
        rate_limit_pause.set(PAUSED, True)
    if response.status_code != 200:
        raise unavailable('status %s' % response.status_code)
    try:
        return parse_gifs(response.json())
    except Exception as error:
        raise unavailable('bad response: ' + type(error).__name__) from None


def search(word):
    """Return up to 8 GIFs for `word`, or raise GifUnavailable."""
    word = normalize_word(word)
    if not word:
        return []
    api_key = (current_app.config.get('GIPHY_API_KEY') or '').strip()
    if not api_key or rate_limit_pause.get(PAUSED):
        raise GifUnavailable()
    found = results_cache.get(word)
    if found is None:
        found = fetch(word, api_key)
        results_cache.set(word, found)
    return found
