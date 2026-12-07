"""The offer expiry job."""
import time
import sqlalchemy as sa
from flask import current_app
from app import db
from app.models import Offer
from app.moderation import utcnow
from app.sponsor import offers

BATCH = 200
# The most offers one run handles, and the seconds of `clock` it may use: the
# rest waits for the next run (the job lease is 600 seconds).
RUN_CAP = 1000
RUN_BUDGET = 240


def due_offers(now):
    """For each kind of offer that expires, the condition that makes it due
    and the column it is worked through oldest first by: a sent offer by its
    `expires_at`, an accepted one or one the brand asked changes to by when
    it last came back to the creator (`responded_at`). Sent offers come
    first, so a flood of old accepted ones cannot keep them waiting."""
    return ((sa.and_(Offer.status == 'sent', Offer.expires_at <= now),
             Offer.expires_at),) + tuple(
        (sa.and_(Offer.status == status, Offer.responded_at <= now - ttl),
         Offer.responded_at)
        for status, ttl in offers.CREATOR_TTLS.items())


def sponsor_offers_job(now=None, clock=time.monotonic, budget=RUN_BUDGET,
                       cap=RUN_CAP):
    """Expire the sent offers whose 72 hours are over and the accepted or
    changes_requested ones whose post has not come within 7 days, and tell
    both sides. Returns {'expired': <count>, 'failed': <count>}. Each offer
    is expired and committed on its own, by a conditional change under the
    campaign's lock, so a second run, or a creator answering at the same
    moment, changes nothing more. An offer that raises is rolled back, logged
    by the name of its error's class and skipped for the rest of the run, so
    it cannot hold the others back; the next run tries it again. A run
    handles at most `cap` offers, the oldest first, and starts none after
    `budget` seconds of `clock`; the rest wait for the next run."""
    now = now or utcnow()
    started = clock()
    counts = {'expired': 0, 'failed': 0}
    handled = 0
    skipped = set()
    for due, oldest in due_offers(now):
        while True:
            room = min(BATCH, cap - handled)
            if room <= 0 or clock() - started >= budget:
                current_app.logger.info(
                    'Offer expiry stopped after %d offers', handled)
                return counts
            query = sa.select(Offer.id).where(due)
            if skipped:
                query = query.where(Offer.id.notin_(list(skipped)))
            ids = db.session.scalars(
                query.order_by(oldest, Offer.id).limit(room)).all()
            if not ids:
                break
            for offer_id in ids:
                if clock() - started >= budget:
                    break
                handled += 1
                try:
                    done = offers.expire(offer_id, now)
                    db.session.commit()
                except Exception as exc:
                    db.session.rollback()
                    counts['failed'] += 1
                    skipped.add(offer_id)
                    current_app.logger.warning(
                        'Expiring offer %s failed: %s', offer_id,
                        type(exc).__name__)
                    continue
                if done:
                    counts['expired'] += 1
                else:
                    skipped.add(offer_id)
    return counts
