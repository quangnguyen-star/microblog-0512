"""Digest delivery figures of one ISO week."""
import sqlalchemy as sa
from app import db
from app.models import Digest, DigestClick, DigestOpen


def week_metrics(week_key):
    """The figures of the digests of ISO week `week_key` ('YYYY-Www').

    sent, failed and skipped count the digests by how they ended. opened is
    the number of digests opened at least once, however often; clicked the
    number with a counted click and clicks the counted clicks themselves.
    unsubscribes counts the digests the reader unsubscribed from, and the
    summaries_ keys the summaries that were refused by the checks or that
    Gemini failed to give."""
    in_week = Digest.week_key == week_key
    statuses = dict(db.session.execute(
        sa.select(Digest.status, sa.func.count()).where(in_week)
        .group_by(Digest.status)).all())
    summaries = dict(db.session.execute(
        sa.select(Digest.summary_status, sa.func.count())
        .where(in_week, Digest.summary_status.is_not(None))
        .group_by(Digest.summary_status)).all())
    week_ids = sa.select(Digest.id).where(in_week)
    opened = db.session.scalar(
        sa.select(sa.func.count()).select_from(DigestOpen)
        .where(DigestOpen.digest_id.in_(week_ids)))
    clicked, clicks = db.session.execute(
        sa.select(sa.func.count(sa.distinct(DigestClick.digest_id)),
                  sa.func.count())
        .where(DigestClick.digest_id.in_(week_ids),
               DigestClick.counted.is_(True))).one()
    unsubscribes = db.session.scalar(
        sa.select(sa.func.count()).select_from(Digest)
        .where(in_week, Digest.unsubscribed_at.is_not(None)))
    return {
        'week': week_key,
        'sent': statuses.get('sent', 0),
        'failed': statuses.get('failed', 0),
        'skipped': statuses.get('skipped', 0),
        'opened': opened,
        'clicked': clicked,
        'clicks': clicks,
        'unsubscribes': unsubscribes,
        'summaries_dropped': summaries.get('dropped', 0),
        'summaries_failed': summaries.get('failed', 0)}
