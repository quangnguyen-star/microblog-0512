"""Digest opens, clicks and unsubscribes. The web routes under /d/<token> call
these and answer 404 for the unknown token or link they report."""
from datetime import timedelta
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.digest.service import TOP_N, as_utc
from app.models import Digest, DigestClick, DigestLink, DigestOpen, User

COUNTED_FOR = timedelta(days=30)
LINK_COUNT = TOP_N + 1


def digest_of(token):
    """The digest a token names, or None."""
    if not isinstance(token, str) or not token:
        return None
    return db.session.scalar(sa.select(Digest).where(Digest.token == token))


def record_open(token, now=None):
    """Note that the digest of `token` was opened. Only the first open is
    kept. False for an unknown token, True otherwise."""
    digest = digest_of(token)
    if digest is None:
        return False
    if db.session.get(DigestOpen, digest.id) is None:
        db.session.add(DigestOpen(digest_id=digest.id,
                                  opened_at=as_utc(now)))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
    return True


def find_link(token, n):
    """The digest of `token` and its link `n`, or None for an unknown token
    or link. It only reads: a HEAD or a prefetch answers from it, and a click
    is counted by count_click once the response is built."""
    digest = digest_of(token)
    if digest is None or not 1 <= n <= LINK_COUNT:
        return None
    link = db.session.get(DigestLink, (digest.id, n))
    if link is None:
        return None
    return digest, link


def count_click(digest, n, now=None):
    """Keep a click on link `n` of `digest`. Every click is kept, and counts
    for the figures only in the first 30 days after the digest was sent."""
    now = as_utc(now)
    sent = digest.sent_at or digest.created_at
    db.session.add(DigestClick(digest_id=digest.id, link_n=n, at=now,
                               counted=now - sent <= COUNTED_FOR))
    db.session.commit()


def record_click(token, n, now=None):
    """Note a click on link `n` of the digest of `token` and return the URL
    to send the reader to; None for an unknown token or link. Every click is
    kept, and counts for the figures only in the first 30 days after the
    digest was sent. A click after that still redirects."""
    found = find_link(token, n)
    if found is None:
        return None
    digest, link = found
    url = link.url
    count_click(digest, n, now)
    return url


def unsubscribe(token, now=None):
    """Turn the digest off for the user the digest of `token` was sent to.
    It works however old the digest is, and again when it is already off.
    False for an unknown token, True otherwise.

    The web route must not call this on a plain GET: mail scanners and link
    previews fetch every link of a message, and would unsubscribe everybody.
    It confirms by POST (docs/digest.md)."""
    digest = digest_of(token)
    if digest is None:
        return False
    user = db.session.get(User, digest.user_id)
    if user is not None:
        user.digest_enabled = False
    if digest.unsubscribed_at is None:
        digest.unsubscribed_at = as_utc(now)
    db.session.commit()
    return True
