"""The one Gemini client of the feed and creator features.

The key and the base URL come from config. Every call that reaches the network
writes one `gemini_call` row (counts and codes, never the prompt or the
answer), and the log only ever names an exception class, an outcome or a
status: an exception's message and the upstream body can carry the request URL
or the key.
"""
from dataclasses import dataclass
import json
import re
import time
from typing import Optional
from flask import current_app
import requests
from app import db
from app.models import GeminiCall

TOKEN_MAX = 2 ** 31 - 1
FENCE = re.compile(r'\A\s*```[\w-]*[ \t]*\n?(.*?)\s*```\s*\Z', re.DOTALL)
REPAIR_NOTE = (
    '\n\nYour previous reply could not be used: it was not valid JSON of '
    'the requested shape. Reply again with only the JSON that the '
    'instructions above ask for, with no commentary and no code fences.')


class GeminiUnavailable(Exception):
    """No Gemini key is configured."""


class GeminiError(Exception):
    """A Gemini call failed. `outcome` is timeout, http_error, bad_body or
    bad_schema, and `http_status` the upstream status when there was one."""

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


def api_key():
    """The configured key without surrounding whitespace (a pasted newline),
    or None when there is none."""
    return str(current_app.config.get('GEMINI_API_KEY') or '').strip() or None


def gemini_enabled():
    """True when a Gemini key is configured."""
    return api_key() is not None


def token_count(usage, name):
    """An optional usageMetadata count: an integer that fits the INTEGER
    column of gemini_call, or None. A negative or absurd count from a hostile
    body is not stored, so it cannot make the insert fail."""
    value = usage.get(name) if isinstance(usage, dict) else None
    if (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= TOKEN_MAX):
        return value
    return None


def send(prompt, key, json_mode, timeout):
    """The HTTP call itself. A redirect is not followed, so the key header
    never goes to another host: a 3xx is a status other than 200.

    Raises GeminiError: `timeout` when the call ran out of time, `http_error`
    for a connection failure, a status other than 200 or any other exception
    while calling (logged by class name only), `bad_body` when a 200 carries
    no text in candidates[0].content.parts[0].text, or when reading the body
    fails in any way (a body too deeply nested to parse included).
    """
    config = current_app.config
    url = '%s/%s:generateContent' % (
        config['GEMINI_API_URL'].rstrip('/'), config['GEMINI_MODEL'])
    generation = {'thinkingConfig': {'thinkingBudget': 0}}
    if json_mode:
        generation['responseMimeType'] = 'application/json'
    body = {'contents': [{'parts': [{'text': prompt}]}],
            'generationConfig': generation}
    try:
        response = requests.post(
            url, headers={'X-goog-api-key': key}, json=body, timeout=timeout,
            allow_redirects=False)
    except requests.Timeout:
        raise GeminiError('timeout') from None
    except Exception as exc:
        current_app.logger.warning(
            'Gemini call failed: %s', type(exc).__name__)
        raise GeminiError('http_error') from None
    status = response.status_code
    if status != 200:
        raise GeminiError('http_error', status)
    try:
        payload = response.json()
        text = payload['candidates'][0]['content']['parts'][0]['text']
    except Exception as exc:
        current_app.logger.warning(
            'Gemini body not read: %s', type(exc).__name__)
        raise GeminiError('bad_body', status) from None
    if not isinstance(text, str) or not text.strip():
        raise GeminiError('bad_body', status)
    usage = payload.get('usageMetadata')
    return GeminiResult(
        text=text, http_status=status,
        prompt_tokens=token_count(usage, 'promptTokenCount'),
        output_tokens=token_count(usage, 'candidatesTokenCount'))


def record_call(feature, user_id, prompt_version, started, outcome,
                http_status, result):
    """Write the gemini_call row of one call, then commit the session: the
    caller's staged work is committed with it. The row goes in under a
    savepoint, so a failed write is logged by class name and never reaches
    the caller, and never takes the caller's staged work with it. That work
    is flushed first, so an error of its own is raised as what it is."""
    db.session.flush()
    try:
        with db.session.begin_nested():
            db.session.add(GeminiCall(
                feature=feature, user_id=user_id,
                prompt_version=prompt_version,
                duration_ms=int((time.monotonic() - started) * 1000),
                prompt_tokens=result.prompt_tokens if result else None,
                output_tokens=result.output_tokens if result else None,
                http_status=http_status, outcome=outcome))
    except Exception as exc:
        current_app.logger.warning(
            'Gemini call row not written: %s', type(exc).__name__)
    db.session.commit()


def ask(prompt, parse, *, feature, user_id, json_mode, timeout,
        prompt_version):
    """One call with its row. Returns (GeminiResult, what `parse` made of the
    answer); `parse` may be None, and any exception from it is the outcome
    bad_schema (its class name is logged, never its message). The row is
    committed, with whatever else the session holds, before this returns or
    raises."""
    key = api_key()
    if key is None:
        raise GeminiUnavailable()
    started = time.monotonic()
    result = None
    try:
        result = send(prompt, key, json_mode, timeout)
        parsed = None
        if parse is not None:
            try:
                parsed = parse(result.text)
            except Exception as exc:
                current_app.logger.warning(
                    'Gemini answer rejected: %s', type(exc).__name__)
                raise GeminiError('bad_schema', result.http_status) from None
    except GeminiError as error:
        current_app.logger.warning(
            'Gemini call failed: %s %s (%s)', feature, error.outcome,
            error.http_status)
        record_call(feature, user_id, prompt_version, started, error.outcome,
                    error.http_status, result)
        raise
    record_call(feature, user_id, prompt_version, started, 'ok',
                result.http_status, result)
    return result, parsed


def call(prompt, *, feature, user_id=None, json_mode=False, timeout=60,
         prompt_version=None):
    """Send `prompt` and return a GeminiResult. Raises GeminiUnavailable
    without a key (nothing is sent) and GeminiError otherwise; an answer with
    no text counts as bad_body. Writes the call's gemini_call row and commits
    the session, with whatever the caller has staged, on every path: call it
    before staging changes you may still drop."""
    return ask(prompt, None, feature=feature, user_id=user_id,
               json_mode=json_mode, timeout=timeout,
               prompt_version=prompt_version)[0]


def generate_json(prompt, validate, *, feature, user_id=None, timeout=60,
                  prompt_version=None, repair=True):
    """Call in JSON mode and return what `validate` makes of the answer;
    `validate` raises ValueError for a bad shape, though any exception it
    raises counts as one. A ```json fence around the answer is stripped
    before parsing. One repair call is allowed before
    GeminiError('bad_schema'); a valid first answer makes one call. Like
    `call`, it commits the session."""
    def parse(text):
        fenced = FENCE.match(text)
        return validate(json.loads(fenced.group(1) if fenced else text))

    options = {'feature': feature, 'user_id': user_id, 'json_mode': True,
               'timeout': timeout, 'prompt_version': prompt_version}
    try:
        return ask(prompt, parse, **options)[1]
    except GeminiError as error:
        if error.outcome != 'bad_schema' or not repair:
            raise
    return ask(prompt + REPAIR_NOTE, parse, **options)[1]
