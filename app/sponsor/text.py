"""The text a brand or a client sends: names, briefs and words.

Every text field of the package goes through `clean_text`, so what reaches the
database is text it can store (PostgreSQL cannot store a NUL character, and no
UTF-8 database stores a lone surrogate, which the driver fails on with a 500)
and what a notice later shows holds no control character or bidirectional
override that could make it read in another order than it is stored. Text with
such a character is refused with a 400, never cleaned.
"""
import unicodedata
from flask_babel import lazy_gettext as _l
from app.sponsor import SponsorError

LINE_BREAKS = '\n\t'
# The embeddings, overrides and isolates of the Unicode bidirectional
# algorithm.
BIDI_CONTROLS = frozenset('‪‫‬‭‮'
                          '⁦⁧⁨⁩')


def is_refused(char, line_breaks):
    """True for a character no text may hold: a control character (category
    Cc, NUL included; a newline and a tab are let through when
    `line_breaks`), a surrogate (category Cs, which does not encode to UTF-8)
    or a bidirectional override or isolate."""
    if line_breaks and char in LINE_BREAKS:
        return False
    return (unicodedata.category(char) in ('Cc', 'Cs')
            or char in BIDI_CONTROLS)


def clean_text(value, field, limit, line_breaks=False):
    """The stripped text of a field: a string that is not blank, at most
    `limit` characters, and without a character that `is_refused`. Only a
    brief keeps `line_breaks`."""
    text = value.strip() if isinstance(value, str) else ''
    if not text or len(text) > limit:
        raise SponsorError(400, _l(
            'The %(field)s is 1 to %(limit)d characters.', field=field,
            limit=limit))
    if any(is_refused(char, line_breaks) for char in text):
        raise SponsorError(400, _l(
            'The %(field)s has a character that is not allowed.',
            field=field))
    return text
