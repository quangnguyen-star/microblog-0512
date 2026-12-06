"""The links of a post: the n-th one of them is what /out/<post id>/<n>
redirects to, and the only place a visitor can be sent."""
import re
from urllib.parse import urlsplit

URL = re.compile(r'https?://[^\s<>"\'`]+', re.IGNORECASE)
TRAILING = '.,;:!?)]}'


def post_urls(body):
    """The http and https URLs in `body`, in the order they appear, each with
    a host and without the punctuation that ends a sentence. A body that is
    not a string has none."""
    if not isinstance(body, str):
        return []
    urls = []
    for found in URL.findall(body):
        url = found.rstrip(TRAILING)
        if urlsplit(url).netloc:
            urls.append(url)
    return urls


def nth_url(body, n):
    """The `n`-th URL of `body`, counting from 1, or None when there is no
    such one."""
    urls = post_urls(body)
    return urls[n - 1] if 1 <= n <= len(urls) else None
