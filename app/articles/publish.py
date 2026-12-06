"""Publishing and scheduling articles: the job that publishes the scheduled
articles that have come due.

Each due article is claimed with a conditional UPDATE, so two runners that
meet on one article publish it once. The status moves an author makes
(schedule, publish, unpublish) live in app.articles.service and are named
here too.
"""
from datetime import datetime, timedelta, timezone
import pytz
from flask import current_app
import sqlalchemy as sa
from app import db
from app.articles import ArticleError
from app.articles.service import (
    finish_publish, publish_article, reindex_companion, schedule_article,
    unpublish_article, unschedule_article, validate_cta)
from app.holidays import holiday_on
from app.models import Article, AuditLog, Notice, User
from app.moderation import utcnow

HOLIDAY_HOPS = 7

__all__ = (
    'articles_job', 'publish_article', 'schedule_article',
    'unpublish_article', 'unschedule_article')


def naive_utc(value):
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def author_zone(author):
    try:
        return pytz.timezone(author.timezone or 'UTC')
    except pytz.UnknownTimeZoneError:
        return pytz.utc


def next_working_day(day, country):
    """The first weekday after `day` that is not a holiday in `country`,
    looking at most HOLIDAY_HOPS days on. A lookup that fails says no
    holiday, so the date stays.

    When none of the HOLIDAY_HOPS days is a working day, the date is the
    last one looked at, the 7th day after `day`. That day is not checked
    again here, and what happens to it depends on what it is. A holiday is
    shifted again: the next run of the job finds the article due on that day
    and moves it on. A weekend that is not a holiday is not shifted: only a
    holiday moves an article, so the article is published on that weekend
    day."""
    for _ in range(HOLIDAY_HOPS):
        day += timedelta(days=1)
        if day.weekday() < 5 and holiday_on(day, country) is None:
            break
    return day


def shifted_time(article, author):
    """When a scheduled article moves to, as a naive-UTC datetime, because
    its date is a public holiday where its author lives; None when it does
    not. The date is the author's own date, and the time of day stays."""
    if not author.country:
        return None
    zone = author_zone(author)
    local = pytz.utc.localize(article.scheduled_for).astimezone(zone)
    if holiday_on(local.date(), author.country) is None:
        return None
    day = next_working_day(local.date(), author.country)
    moved = zone.localize(datetime.combine(day, local.time()))
    return moved.astimezone(pytz.utc).replace(tzinfo=None)


def claim(article, now, **values):
    """Change a scheduled article that is due, and still has the time it
    was read with, in one conditional UPDATE. False when another runner got
    there first or the article was changed meanwhile."""
    result = db.session.execute(
        sa.update(Article)
        .where(Article.id == article.id, Article.status == 'scheduled',
               Article.scheduled_for == article.scheduled_for,
               Article.scheduled_for <= now)
        .values(updated_at=now, **values)
        .execution_options(synchronize_session=False))
    if result.rowcount == 0:
        db.session.rollback()
        return False
    db.session.refresh(article)
    return True


def return_to_draft(article, author, now, reason, **data):
    """Take a due article back to draft with the notice and the audit row,
    and say 'returned'. `reason` goes into both; `data` into the notice.

    The reason is a code: posting_blocked (with `until` in the notice),
    empty_body or cta_not_allowed. The inbox line stays generic ("Your
    article was returned to draft"), so the card on the author's web page
    renders the reason from the notice data to say why."""
    if not claim(article, now, status='draft', scheduled_for=None):
        return None
    Notice.send(author, 'article_returned_to_draft', article_id=article.id,
                title=article.title, reason=reason, **data)
    AuditLog.record(None, 'article_returned_draft', target=article,
                    reason=reason)
    db.session.commit()
    return 'returned'


def unpublishable_reason(article):
    """Why a due article may not go out as it stands, or None. It is what
    publish_article checks, read again now: the link it carries may be on a
    domain an admin has removed since it was scheduled."""
    if not article.body_md.strip():
        return 'empty_body'
    if article.cta_url:
        try:
            validate_cta(article.cta_url)
        except ArticleError:
            return 'cta_not_allowed'
    return None


def move_date(article, moved_to, now):
    if not claim(article, now, scheduled_for=moved_to):
        return None
    db.session.commit()
    return 'moved'


def publish_due(article, author, now):
    if not claim(article, now, status='published', scheduled_for=None,
                 published_at=article.published_at or now):
        return None
    companion = finish_publish(article, author, source='schedule')
    db.session.commit()
    reindex_companion(companion)
    return 'published'


def handle_due(article_id, now):
    """What happened to one due article: 'published', 'moved', 'returned',
    or None when it was not ours to touch any more."""
    article = db.session.get(Article, article_id)
    if (article is None or article.status != 'scheduled'
            or article.scheduled_for is None or article.scheduled_for > now):
        return None
    author = db.session.get(User, article.author_id)
    if author.is_posting_blocked():
        return return_to_draft(
            article, author, now, 'posting_blocked',
            until=author.posting_blocked_until.isoformat())
    reason = unpublishable_reason(article)
    if reason is not None:
        return return_to_draft(article, author, now, reason)
    moved_to = shifted_time(article, author)
    if moved_to is not None:
        return move_date(article, moved_to, now)
    return publish_due(article, author, now)


def articles_job(now=None):
    """Publish the scheduled articles that are due. Returns a dict of counts:
    published; moved, for a date that fell on a holiday and went to the next
    working day; returned, for an author who is blocked from posting, whose
    article goes back to draft with a notice; failed, for an article that
    raised and will be tried again on the next run."""
    now = naive_utc(now) if now is not None else utcnow()
    counts = {'published': 0, 'moved': 0, 'returned': 0, 'failed': 0}
    due = db.session.scalars(
        sa.select(Article.id)
        .where(Article.status == 'scheduled', Article.scheduled_for <= now)
        .order_by(Article.scheduled_for, Article.id)).all()
    for article_id in due:
        try:
            outcome = handle_due(article_id, now)
        except Exception as error:
            db.session.rollback()
            current_app.logger.warning(
                'Scheduled article %s failed: %s', article_id,
                type(error).__name__)
            outcome = 'failed'
        if outcome is not None:
            counts[outcome] += 1
    return counts
