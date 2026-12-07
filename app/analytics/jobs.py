"""The analytics purge job: raw events are kept for RAW_DAYS days, the rollups
made from them are kept for good."""
import sqlalchemy as sa
from app import db
from app.analytics.events import raw_cutoff
from app.models import AnalyticsEvent
from app.moderation import utcnow

PURGE_CHUNK = 5000
PURGE_LIMIT = 200000


def purge_job(now=None):
    """Delete the raw events that happened more than RAW_DAYS days before
    `now` (the current time when None), in chunks that each commit, and at
    most PURGE_LIMIT of them in one run so that a long backlog is worked off
    over several runs. Rollups stay. Returns {'deleted': n}."""
    cutoff = raw_cutoff(now or utcnow())
    deleted = 0
    while deleted < PURGE_LIMIT:
        ids = list(db.session.scalars(
            sa.select(AnalyticsEvent.id)
            .where(AnalyticsEvent.occurred_at < cutoff)
            .order_by(AnalyticsEvent.id).limit(PURGE_CHUNK)))
        if not ids:
            break
        db.session.execute(
            sa.delete(AnalyticsEvent).where(AnalyticsEvent.id.in_(ids)))
        db.session.commit()
        deleted += len(ids)
    return {'deleted': deleted}
