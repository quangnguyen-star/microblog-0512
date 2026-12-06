"""The one Gemini call of the AI scoring assistant.

The key and the base URL come from config. Nothing here logs: an exception's
message and the upstream body can carry the request URL or the key, so only
an outcome code and a status ever leave this module.
"""
from dataclasses import dataclass
from typing import Optional
from flask import current_app
import requests

REQUEST_TIMEOUT_SECONDS = 30
OUTCOMES = ('timeout', 'http_error', 'bad_body')
TOKEN_MAX = 2 ** 31 - 1


class GeminiError(Exception):
    """A call that gave no usable answer. `outcome` is one of OUTCOMES and
    `http_status` the upstream status when there was one."""

    def __init__(self, outcome, http_status=None):
        super().__init__(outcome)
        self.outcome = outcome
        self.http_status = http_status


@dataclass
class GeminiResult:
    text: str
    http_status: int
    prompt_tokens: Optional[int]
    output_tokens: Optional[int]


def token_count(usage, name):
    """An optional usageMetadata count: an integer that fits the INTEGER
    column of ai_call_log, or None. A negative or absurd count from a hostile
    body is not stored, so it cannot make the log insert fail."""
    value = usage.get(name) if isinstance(usage, dict) else None
    if (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= TOKEN_MAX):
        return value
    return None


def header_key():
    """The configured key as a header value, or None when it cannot be one.

    Leading and trailing whitespace (a pasted newline) is dropped. http.client
    encodes a header value as Latin-1, so a character outside it, or a control
    character, would raise while sending: such a key is refused up front.
    """
    key = str(current_app.config.get('GEMINI_API_KEY') or '').strip()
    try:
        key.encode('latin-1')
    except UnicodeEncodeError:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in key):
        return None
    return key


def call_gemini(prompt):
    """Send `prompt` and answer a GeminiResult with the model's JSON text.

    Raises GeminiError: `timeout` when the call ran out of time, `http_error`
    for a connection failure, a redirect, a status other than 200 or any other
    exception while calling (logged by class name only: its message can carry
    the URL or the key), `bad_body` when a 200 carries no text in
    candidates[0].content.parts[0].text. Nothing else escapes, so a caller that
    reserved a slot always gets an outcome to record.
    """
    try:
        return send_prompt(prompt)
    except GeminiError:
        raise
    except Exception as exc:
        current_app.logger.warning(
            'Gemini call failed: %s', type(exc).__name__)
        raise GeminiError('http_error') from None


def send_prompt(prompt):
    """The call itself. A redirect is not followed, so the key header never
    goes to another host: a 3xx is a status other than 200."""
    config = current_app.config
    key = header_key()
    if key is None:
        current_app.logger.warning(
            'Gemini call not sent: the key cannot be a header value')
        raise GeminiError('http_error')
    url = '%s/%s:generateContent' % (
        config['GEMINI_API_URL'].rstrip('/'), config['GEMINI_MODEL'])
    body = {
        'contents': [{'parts': [{'text': prompt}]}],
        'generationConfig': {
            'responseMimeType': 'application/json',
            'thinkingConfig': {'thinkingBudget': 0},
        },
    }
    try:
        response = requests.post(
            url, headers={'X-goog-api-key': key}, json=body,
            timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False)
    except requests.Timeout:
        raise GeminiError('timeout') from None
    status = response.status_code
    if status != 200:
        raise GeminiError('http_error', status)
    try:
        payload = response.json()
        text = payload['candidates'][0]['content']['parts'][0]['text']
    except (ValueError, KeyError, IndexError, TypeError):
        raise GeminiError('bad_body', status) from None
    if not isinstance(text, str):
        raise GeminiError('bad_body', status)
    usage = payload.get('usageMetadata')
    return GeminiResult(
        text=text, http_status=status,
        prompt_tokens=token_count(usage, 'promptTokenCount'),
        output_tokens=token_count(usage, 'candidatesTokenCount'))
