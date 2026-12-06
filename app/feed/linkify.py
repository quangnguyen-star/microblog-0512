"""The tags in a post's text as links to their pages."""
from flask import url_for
from markupsafe import Markup, escape
from app.feed.tags import TAG_NAME, TAG_PATTERN


def tag_matches(text):
    """(match, name) for each tag in `text`, `name` being the stored form
    (the word, lower-case). The rule is the one that tags a post, so a link
    always leads to a tag the post is listed under."""
    for match in TAG_PATTERN.finditer(text):
        name = match.group(1).lower()
        if TAG_NAME.fullmatch(name) is not None:
            yield match, name


def linkify_tags(text):
    """`text` as safe HTML with each tag in it a link to the tag's page. The
    link reads as typed and goes to the lower-case name, so #Python and
    #python lead to the same page.

    Every piece of the text is escaped on its own before it is put into the
    markup: escaping the whole string first would turn an apostrophe into
    &#39;, which the tag pattern then reads as the tag #39."""
    text = '' if text is None else str(text)
    parts, end = [], 0
    for match, name in tag_matches(text):
        parts.append(escape(text[end:match.start()]))
        parts.append(Markup('<a href="{}">{}</a>').format(
            url_for('main.tag_page', name=name), match.group(0)))
        end = match.end()
    parts.append(escape(text[end:]))
    return Markup('').join(parts)


def tag_mentions(text):
    """The tags in `text` as typed ('#Python'), one for each tag in the
    order it first appears: the post card lists them as links under the
    body."""
    mentions = {}
    for match, name in tag_matches('' if text is None else str(text)):
        mentions.setdefault(name, match.group(0))
    return list(mentions.values())
