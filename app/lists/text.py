"""The one text check for what a list takes as text: its name and description,
the username of an account to add and the handles of a CSV.

A control character (category Cc, which includes NUL) or a surrogate (Cs,
which in a Python str is always a lone one) never belongs in any of them:
PostgreSQL refuses a NUL and a surrogate cannot be encoded as UTF-8, so either
one that reaches a query is a 500. Check the raw value, before it is stripped,
since str.strip() removes some control characters and would hide them.

is_plain walks every character, so a caller checks the length of the raw value
first with exceeds_raw_limit: a value far past its field's limit is refused
without being walked.
"""
import unicodedata

REFUSED_CATEGORIES = frozenset(('Cc', 'Cs'))
# Embeddings, overrides and isolates reorder the text around them, so a name
# could be shown as something other than what it is.
BIDI_CONTROLS = frozenset(
    '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069')
# A value may be padded with blanks that stripping removes, so the raw value is
# allowed this many times the field's limit before it is refused outright.
RAW_LIMIT_FACTOR = 10


def exceeds_raw_limit(value, limit):
    """Whether the raw `value` is longer than RAW_LIMIT_FACTOR times the
    field's `limit`, too long for any stripped value to fit, so it is refused
    before is_plain walks it."""
    return len(value) > limit * RAW_LIMIT_FACTOR


def is_plain(value, allow=''):
    """Whether `value` has no control or surrogate character, apart from
    those in `allow`."""
    return all(char in allow
               or unicodedata.category(char) not in REFUSED_CATEGORIES
               for char in value)


def has_override(value):
    """Whether `value` has a bidirectional embedding, override or isolate."""
    return not BIDI_CONTROLS.isdisjoint(value)
