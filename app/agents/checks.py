"""The checks an agent draft has to pass before it can be posted.

A draft is the JSON Gemini answers with, {text, tags, based_on}. `problems`
returns the codes of the checks it fails, an empty list when it may be posted,
and the same function checks the text an owner edits a draft into.
"""
import json
import re
import sqlalchemy as sa
from app import db
from app.feed.tags import parse_tags
from app.feed.visibility import feed_filter
from app.models import Post, User, UserBlock

TEXT_MAX = 140
BASED_ON_MAX = 20
# Every control character but the line break, the tab and the carriage return
# (normalize_newlines has turned each of those into a line break by the time a
# text is checked), and any surrogate, which in a Python str is always a lone
# one. A NUL cannot be stored by PostgreSQL, a surrogate cannot be encoded as
# UTF-8, and none of them belongs in a post.
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]')

REASONS = {
    'empty': 'the text was empty',
    'too_long': 'the text was longer than %d characters' % TEXT_MAX,
    'control_chars': 'the text had a control character in it',
    'off_list_tag': 'it used a hashtag that is not in the allowed list',
    'missing_post': 'based_on named a post that does not exist or is not '
                    'visible',
    'blocked_mention': 'it mentioned a person who may not be mentioned',
    'avoid_word': 'it used a word the persona must avoid',
    'bad_schema': 'it was not JSON with a text, a tags list and a based_on '
                  'list of post ids',
}


def normalize_newlines(text):
    """`text` with CRLF and a lone CR turned into LF. A browser posts the
    line breaks of a textarea as CRLF, and PostForm stores them as LF: a text
    that reaches a check or a post goes through here first."""
    return text.replace('\r\n', '\n').replace('\r', '\n')


def parse_draft(data):
    """The cleaned draft in the JSON of an answer, or ValueError."""
    if not isinstance(data, dict):
        raise ValueError('the answer is not an object')
    text, tags = data.get('text'), data.get('tags', [])
    based_on = data.get('based_on', [])
    if not isinstance(text, str):
        raise ValueError('text is not a string')
    if not isinstance(tags, list) or not all(
            isinstance(tag, str) for tag in tags):
        raise ValueError('tags is not a list of strings')
    if not isinstance(based_on, list) or not all(
            isinstance(post_id, int) and not isinstance(post_id, bool)
            for post_id in based_on):
        raise ValueError('based_on is not a list of post ids')
    return {'text': normalize_newlines(text).strip(),
            'tags': list(dict.fromkeys(tag_name(tag) for tag in tags)),
            'based_on': list(dict.fromkeys(based_on))}


def tag_name(value):
    """A tag as it is stored: without the #, in lower case."""
    return value.strip().lstrip('#').lower()


def json_list(text):
    """The list a JSON column holds; an empty one when it holds anything
    else."""
    try:
        value = json.loads(text or '[]')
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def allowed_tags(agent):
    """The hashtags the agent may use, the ones it reads its source posts
    from."""
    return [tag_name(tag) for tag in json_list(agent.hashtags_json)
            if isinstance(tag, str)]


def avoid_list(agent):
    """The words the agent never uses."""
    return [word for word in json_list(agent.avoid_json)
            if isinstance(word, str) and word.strip()]


def has_control_characters(text):
    """True when `text` has a control character other than a line break, a
    tab or a carriage return."""
    return CONTROL.search(text) is not None


def source_filter(owner):
    """The conditions on a post an agent may read or build on: strictly
    visible, open to everyone (what an agent drafts is posted for everyone, so
    nothing from a subscriber-only post may go into it), and not by anyone who
    blocked the owner or whom the owner blocked."""
    return [*feed_filter(owner, strict=True, mutes=False, blocks=True),
            Post.required_tier_id.is_(None)]


def blocked_mentions(owner, text):
    """The people `text` mentions with @ who blocked `owner`."""
    if '@' not in text:
        return []
    names = db.session.scalars(
        sa.select(User.username)
        .join(UserBlock, UserBlock.blocker_id == User.id)
        .where(UserBlock.blocked_id == owner.id)).all()
    return [name for name in names if re.search(
        r'(?<![\w@])@%s(?!\w)' % re.escape(name), text, re.IGNORECASE)]


def avoided_words(text, words):
    """The words of `words` that `text` uses, whole words in any case."""
    return [word for word in words if re.search(
        r'(?<!\w)%s(?!\w)' % re.escape(word), text, re.IGNORECASE)]


def visible_post_ids(owner, post_ids):
    """Those of `post_ids` that are posts the owner's agent may build on."""
    if not post_ids:
        return set()
    return set(db.session.scalars(
        sa.select(Post.id).where(
            Post.id.in_(post_ids), *source_filter(owner))))


def problems(owner, text, *, tags=(), based_on=None, allowed=(), avoid=()):
    """The codes of the checks the draft fails. `tags` are the tags the
    answer named, `allowed` the hashtags the agent may use, `avoid` its words
    to avoid. `based_on` is None for a text that names no sources, such as
    one an owner edited."""
    codes = []
    if not text:
        codes.append('empty')
    elif len(text) > TEXT_MAX:
        codes.append('too_long')
    if has_control_characters(text):
        codes.append('control_chars')
    used = {tag_name(tag) for tag in tags}
    used.update(parse_tags(text))
    if not used <= set(allowed):
        codes.append('off_list_tag')
    if based_on is not None and (
            len(based_on) > BASED_ON_MAX
            or not set(based_on) <= visible_post_ids(owner, based_on)):
        codes.append('missing_post')
    if blocked_mentions(owner, text):
        codes.append('blocked_mention')
    if avoided_words(text, avoid):
        codes.append('avoid_word')
    return codes
