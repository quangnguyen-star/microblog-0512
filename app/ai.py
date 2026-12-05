import requests
from flask import current_app

UPSTREAM_TIMEOUT_SECONDS = 60
DRAFT_LIMIT = 1000
POST_LIMIT = 140
PROMPT = (
    'Rewrite the draft microblog post below so it reads more clearly. '
    'Write it in the same language as the draft and use at most %d '
    'characters. Reply with only the rewritten post, nothing else.\n\n'
    'Draft:\n%s')


def log_failure(reason, detail):
    """Log why the call failed, naming only an exception class or a status.

    An exception's message and the upstream body can carry the request URL or
    the key, so neither is ever passed to the logger.
    """
    current_app.logger.warning('AI improve failed: %s (%s)', reason, detail)


def improve(text):
    """Return a clearer rewrite of `text` of at most 140 characters.

    Returns None when the improver is unavailable: no key, a failed call, an
    unexpected answer or a blank one. Nothing the caller sees can carry the key
    or anything the upstream said.
    """
    api_key = current_app.config.get('GEMINI_API_KEY')
    base_url = current_app.config.get('GEMINI_API_URL')
    model = current_app.config.get('GEMINI_MODEL')
    if not api_key or not base_url or not model:
        return None
    try:
        response = requests.post(
            '%s/%s:generateContent' % (base_url.rstrip('/'), model),
            headers={'X-goog-api-key': api_key},
            json={
                'contents': [{'parts': [{
                    'text': PROMPT % (POST_LIMIT, text[:DRAFT_LIMIT])}]}],
                'generationConfig': {'thinkingConfig': {'thinkingBudget': 0}},
            },
            timeout=UPSTREAM_TIMEOUT_SECONDS)
        if response.status_code != 200:
            log_failure('status', response.status_code)
            return None
        candidate = response.json()['candidates'][0]
        answer = candidate['content']['parts'][0]['text']
    except Exception as error:
        log_failure('error', type(error).__name__)
        return None
    if not isinstance(answer, str):
        log_failure('error', type(answer).__name__)
        return None
    answer = answer.strip()[:POST_LIMIT]
    if not answer:
        log_failure('error', 'blank answer')
        return None
    return answer
