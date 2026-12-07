"""The links of a post: the n-th one of them is what /out/<post id>/<n>
redirects to, and the only place a visitor can be sent.

url_spans is the one place that finds and numbers them; /out and the text a
post is shown with both read their numbers from it, so a link on a page and
the address it goes to cannot drift apart.
"""
import re
from urllib.parse import urlsplit
from flask import url_for
from markupsafe import Markup, escape

URL = re.compile(r'https?://[^\s<>"\'`]+', re.IGNORECASE)
# The punctuation that follows a link in a sentence, and the closing brackets
# with the opening ones they match: the text around a link may have opened a
# bracket that the link does not hold.
SENTENCE_END = '.,;:!?'
CLOSERS = {')': '(', ']': '[', '}': '{'}


def is_trailing(url):
    """Whether the last character of `url` ends the sentence, not the URL: a
    mark of SENTENCE_END, or a closing bracket with no opener inside `url`.
    The brackets of .../Python_(programming_language) and http://[::1] are the
    URL's own, the one in "(see https://a.com/x)" is not."""
    last = url[-1]
    if last in CLOSERS:
        return url.count(last) > url.count(CLOSERS[last])
    return last in SENTENCE_END


def trimmed(url):
    """`url` without the characters at its end that is_trailing names."""
    while url and is_trailing(url):
        url = url[:-1]
    return url


def has_host(url):
    """Whether `url` names a host and can be redirected to. The pattern
    accepts text that urlsplit refuses (an unclosed or non-address `[...]`, a
    name that breaks NFKC), and a redirect reads the port and IDNA-encodes the
    host: a port that is not a number in range, an empty label or one over 63
    characters raises there. A netloc with no host in it (http://:80/,
    http://user@/) has nowhere to go. Such a text is not a link.
    (UnicodeError is a ValueError.)"""
    try:
        parts = urlsplit(url)
        parts.port
        host = parts.hostname
        if host:
            host.encode('idna')
        return bool(host)
    except ValueError:
        return False


def url_spans(body):
    """The http and https URLs in `body`, in the order they appear, as
    (start, end, url): `body[start:end]` is `url`, with a host that parses and
    without the punctuation that ends a sentence. A body that is not a string
    has none, and a text that looks like a URL but does not parse, or has a
    port or host that a redirect cannot use, is skipped, so it takes no
    number."""
    if not isinstance(body, str):
        return []
    spans = []
    for found in URL.finditer(body):
        url = trimmed(found.group())
        if has_host(url):
            spans.append((found.start(), found.start() + len(url), url))
    return spans


def post_urls(body):
    """The URLs of `body` in the order of their numbers, counting from 1."""
    return [url for _, _, url in url_spans(body)]


def nth_url(body, n):
    """The `n`-th URL of `body`, counting from 1, or None when there is no
    such one."""
    urls = post_urls(body)
    return urls[n - 1] if 1 <= n <= len(urls) else None


def link_html(post_id, n, url):
    return Markup('<a href="%s" rel="nofollow noopener" target="_blank">%s</a>'
                  ) % (url_for('main.out', post_id=post_id, n=n), url)


def linkify(body, post_id):
    """`body` as HTML: all of it escaped, with each URL that url_spans numbers
    wrapped in a link to /out/<post_id>/<n> that shows the URL as written. No
    query is made."""
    text = str(body)
    parts, end = [], 0
    for n, (start, stop, url) in enumerate(url_spans(text), 1):
        parts.append(escape(text[end:start]))
        parts.append(link_html(post_id, n, url))
        end = stop
    parts.append(escape(text[end:]))
    return Markup('').join(parts)
