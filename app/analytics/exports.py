"""Analytics exports: a creator asks for a file of their daily rollups or of
the stats of each of their posts over a range of days, the job builds it into
storage, and a link signed for a day lets that creator, and nobody else,
download it.

An export moves queued -> running -> ready, or failed, and a ready one becomes
expired after KEEP_DAYS days, when its file is deleted. Everything that decides
the state is a conditional UPDATE, so a job that runs again, or two runners at
once, builds a file once and emails once.

The daily file has one row for every day of the range, a day with no activity
as zeros; its earnings are read from the ledger over the creator's own days,
as the dashboard does, not from the rollup. The posts file has one row for
each post that had activity in the range and that a reader can see, with its
totals over the range; it carries no post text, so a locked post's text is
never in a file and no cell can be read as a spreadsheet formula.
"""
import csv
from datetime import datetime, time, timedelta, timezone
import io
import json
import math
from urllib.parse import urlencode
from flask import Response, current_app, render_template
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from app import db, storage, usage
from app.analytics import AnalyticsError, dashboard, ranges
from app.analytics.events import as_utc, day_bounds
from app.email import send_email
from app.models import (
    AnalyticsExport, AuditLog, LedgerEntry, Notice, Post, RollupDay,
    RollupPostDay, User)
from app.moderation import utcnow
from app.moderation.author import MODERATED_STATUSES
from app.payments import ledger

KINDS = ('daily', 'posts')
FORMATS = ('csv', 'json')
CONTENT_TYPES = {'csv': 'text/csv', 'json': 'application/json'}
KIND_LABELS = {'daily': 'daily totals', 'posts': 'stats of each post'}
# At most this many days from the first to the last, both included, and a
# range is the dashboard's custom range: none of it before 2000 or after the
# creator's today (app/analytics/ranges.py).
MAX_RANGE_DAYS = ranges.MAX_DAYS
# Requests a creator may make in a UTC day, counted by the usage counter.
DAILY_LIMIT = 3
LIMIT_SCOPE = 'analytics_export'
# How long a signed link works, and how long a ready export is kept.
LINK_SECONDS = 86400
KEEP_DAYS = 7
# A run that started this long ago and never finished is given up on and the
# export is queued again.
STALE_RUNNING = timedelta(minutes=15)
# A ready export is emailed, and a send that failed is tried again on the next
# runs, until this long after it became ready.
EMAIL_WINDOW = timedelta(hours=1)
BATCH = 20
EXPIRE_BATCH = 200
LIST_LIMIT = 50
DASHBOARD_URL = '/creator/analytics'
DOWNLOAD_PATH = DASHBOARD_URL + '/exports/%d/download'
EMAIL_SUBJECT = '[Microblog] Your analytics export is ready'

DAILY_COLUMNS = (
    'day', 'followers_gained', 'followers_lost', 'post_views',
    'profile_visits', 'likes', 'replies', 'reposts', 'link_clicks', 'tips',
    'new_subscribers', 'earnings_cents')
ROLLUP_COLUMNS = tuple(column for column in DAILY_COLUMNS[1:]
                       if column != 'earnings_cents')
POST_COLUMNS = ('post_id', 'posted_at', 'views', 'likes', 'replies',
                'reposts', 'link_clicks', 'tips')
COLUMNS = {'daily': DAILY_COLUMNS, 'posts': POST_COLUMNS}


def seconds_to_next_day(now):
    """Whole seconds from `now` to the start of the next UTC day, at least 1:
    the day's count of requests starts again then."""
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time.min)
    return max(1, math.ceil((tomorrow - now).total_seconds()))


def request_export(user, kind, fmt, first, last, now=None):
    """Queue an export of `kind` (daily or posts) in `fmt` (csv or json) of
    the days `first` to `last` (YYYY-MM-DD, both included) for the creator
    `user`, and return the AnalyticsExport. Commits.

    Raises AnalyticsError: 400 for a kind, format or date that is not valid,
    a last day before the first, a range of more than MAX_RANGE_DAYS days, a
    first day before 2000 or a last day after today in the creator's zone (the
    checks of the dashboard's custom range);
    429 (with the seconds until the next UTC day as retry_after) for the
    request after the DAILY_LIMIT-th of the UTC day. A request that is refused
    for its fields does not count towards the limit, but one that is accepted
    does, whether or not its file is built afterwards: a failed build keeps the
    slot. The messages are lazy: str() them only inside a request.
    """
    if kind not in KINDS:
        raise AnalyticsError(400, _l('kind is daily or posts'))
    if fmt not in FORMATS:
        raise AnalyticsError(400, _l('format is csv or json'))
    now = as_utc(now) if now else utcnow()
    chosen = ranges.custom_range(first, last, ranges.today_of(user, now))
    first, last = chosen.start, chosen.end
    if not usage.reserve(LIMIT_SCOPE, user.id, DAILY_LIMIT, 'day'):
        raise AnalyticsError(
            429, _l('you can ask for %(limit)d exports a day',
                    limit=DAILY_LIMIT),
            retry_after=seconds_to_next_day(now))
    export = AnalyticsExport(
        creator_id=user.id, kind=kind, format=fmt, range_start=first,
        range_end=last, status='queued', created_at=now)
    db.session.add(export)
    AuditLog.record(user, 'export_requested', target=export, kind=kind,
                    format=fmt, range_start=first.isoformat(),
                    range_end=last.isoformat())
    db.session.commit()
    return export


def get_export(export_id):
    """The AnalyticsExport with `export_id`, None when there is none, which
    includes an id that no row can have."""
    if not storage.valid_id(export_id):
        return None
    return db.session.get(AnalyticsExport, export_id)


def download_token(export, now=None):
    """A fresh token, good for LINK_SECONDS, to download `export`, or None
    when it cannot be downloaded: it is not ready, it has expired or its file
    is gone."""
    now = now or utcnow()
    if (export.status != 'ready' or export.file_id is None
            or export.expires_at is None or export.expires_at <= now):
        return None
    return storage.signed_token(export.file_id, export.creator_id,
                                LINK_SECONDS)


def list_exports(user, now=None):
    """The most recent LIST_LIMIT exports of `user`, newest first, as
    (AnalyticsExport, token) pairs: the token is a fresh signed download
    token for a ready export and None for any other."""
    now = now or utcnow()
    exports = db.session.scalars(
        sa.select(AnalyticsExport).where(AnalyticsExport.creator_id == user.id)
        .order_by(AnalyticsExport.id.desc()).limit(LIST_LIMIT))
    return [(export, download_token(export, now)) for export in exports]


def stamp(moment):
    """A naive-UTC database datetime as an ISO string with its offset, None
    for None."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc).isoformat()


def export_item(export):
    """The JSON of an export, without a download link."""
    return {
        'id': export.id,
        'kind': export.kind,
        'format': export.format,
        'from': export.range_start.isoformat(),
        'to': export.range_end.isoformat(),
        'status': export.status,
        'created_at': stamp(export.created_at),
        'ready_at': stamp(export.ready_at),
        'expires_at': stamp(export.expires_at),
    }


def open_download(user, export_id, token, now=None):
    """The StoredFile that `token` lets `user` download for the export
    `export_id`, or None. None is the one answer to every refusal, so that
    nothing tells a wrong user from a bad signature or an expired link: the
    token is not valid or was made for another user, the export is not
    `user`'s, is not ready or has expired, or its file is not the one the
    token names. An admin has no way in: the token is made for the creator."""
    now = now or utcnow()
    granted = storage.read_token(token, user.id)
    export = get_export(export_id)
    if (granted is None or export is None or export.creator_id != user.id
            or export.status != 'ready' or export.file_id != granted[0]
            or export.expires_at is None or export.expires_at <= now):
        return None
    stored = storage.get(export.file_id)
    if stored is None or stored.owner_id != user.id:
        return None
    return stored


def download_response(stored):
    """The response that sends a StoredFile as a download."""
    response = Response(stored.data, mimetype=stored.content_type)
    response.headers.set('Content-Disposition', 'attachment',
                         filename=stored.filename)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def daily_rows(creator, first, last):
    """One row for each day from `first` to `last`, a day without a rollup as
    zeros. The earnings of a day come from the ledger over the creator's own
    day, as the dashboard has them; the rollup's earnings_cents is not read."""
    stored = {row.day: row for row in db.session.scalars(
        sa.select(RollupDay).where(
            RollupDay.creator_id == creator.id, RollupDay.day >= first,
            RollupDay.day <= last))}
    zone = creator.effective_timezone()
    account = LedgerEntry.account == ledger.user_account(creator.id)
    rows = []
    day = first
    while day <= last:
        row = stored.get(day)
        rows.append({'day': day.isoformat(), **{
            column: getattr(row, column) if row else 0
            for column in ROLLUP_COLUMNS},
            'earnings_cents': dashboard.earned_between(
                *day_bounds(day, zone), account)})
        day += timedelta(days=1)
    return rows


def post_rows(creator, first, last):
    """One row for each post with activity from `first` to `last`, the oldest
    post first, with its totals over the range. A post an admin hid, or that
    moderation hid or removed, is left out: the dashboard does not show it."""
    sums = [sa.func.sum(getattr(RollupPostDay, column))
            for column in POST_COLUMNS[2:]]
    found = db.session.execute(
        sa.select(Post.id, Post.timestamp, *sums)
        .join(RollupPostDay, RollupPostDay.post_id == Post.id)
        .where(RollupPostDay.creator_id == creator.id,
               RollupPostDay.day >= first, RollupPostDay.day <= last,
               Post.hidden == sa.false(),
               Post.moderation_status.not_in(MODERATED_STATUSES))
        .group_by(Post.id, Post.timestamp)
        .order_by(Post.timestamp, Post.id))
    return [
        {'post_id': post_id, 'posted_at': posted_at.isoformat() + 'Z',
         **{column: int(total or 0)
            for column, total in zip(POST_COLUMNS[2:], totals)}}
        for post_id, posted_at, *totals in found]


def build_file(export):
    """The (filename, content type, bytes) of the file `export` asks for."""
    creator = db.session.get(User, export.creator_id)
    rows = (daily_rows if export.kind == 'daily' else post_rows)(
        creator, export.range_start, export.range_end)
    first, last = export.range_start.isoformat(), export.range_end.isoformat()
    if export.format == 'json':
        text = json.dumps({'kind': export.kind, 'from': first, 'to': last,
                           'rows': rows}, indent=2)
    else:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=COLUMNS[export.kind])
        writer.writeheader()
        writer.writerows(rows)
        text = buffer.getvalue()
    filename = '%s-%s-%s.%s' % (export.kind, first, last, export.format)
    return filename, CONTENT_TYPES[export.format], text.encode('utf-8')


def set_state(export_id, expected, **values):
    """Move the export from the status `expected` (or one of several, a
    tuple) with the conditional UPDATE that is the guard of every step.
    True when this call made the move."""
    statuses = expected if isinstance(expected, tuple) else (expected,)
    return db.session.execute(
        sa.update(AnalyticsExport)
        .where(AnalyticsExport.id == export_id,
               AnalyticsExport.status.in_(statuses))
        .values(**values).execution_options(synchronize_session=False)
    ).rowcount == 1


def expire_ready(now):
    """Expire the ready exports that are KEEP_DAYS old, at most EXPIRE_BATCH
    in a run, deleting their files. Returns how many."""
    due = db.session.execute(
        sa.select(AnalyticsExport.id, AnalyticsExport.file_id)
        .where(AnalyticsExport.status == 'ready',
               AnalyticsExport.expires_at <= now)
        .order_by(AnalyticsExport.id).limit(EXPIRE_BATCH)).all()
    expired = 0
    for export_id, file_id in due:
        if set_state(export_id, 'ready', status='expired', file_id=None):
            if file_id is not None:
                storage.delete(file_id)
            expired += 1
        db.session.commit()
    return expired


def requeue_stale(now):
    """Queue again the exports a run began and never finished. Returns how
    many."""
    result = db.session.execute(
        sa.update(AnalyticsExport)
        .where(AnalyticsExport.status == 'running',
               AnalyticsExport.started_at <= now - STALE_RUNNING)
        .values(status='queued', started_at=None)
        .execution_options(synchronize_session=False))
    db.session.commit()
    return result.rowcount


def fail_export(export_id, reason):
    """Mark the export failed with `reason` (the name of the exception class,
    never its message), tell its creator and commit."""
    export = get_export(export_id)
    if export is None or not set_state(
            export_id, ('queued', 'running'), status='failed', error=reason):
        db.session.commit()
        return
    creator = db.session.get(User, export.creator_id)
    Notice.send(creator, 'export_failed', url=DASHBOARD_URL,
                text='Your analytics export could not be built.',
                export_id=export_id)
    AuditLog.record(None, 'export_failed', target=export, reason=reason)
    db.session.commit()


def run_export(export_id, now):
    """Build one queued export: 'built', 'failed', or 'skipped' when another
    runner has it or it is not queued any more."""
    if not set_state(export_id, 'queued', status='running', started_at=now):
        db.session.commit()
        return 'skipped'
    db.session.commit()
    export = get_export(export_id)
    if export is None:
        return 'skipped'
    try:
        filename, content_type, data = build_file(export)
        stored = storage.put(
            'export', export.creator_id, filename, content_type, data)
        if not set_state(
                export_id, 'running', status='ready', file_id=stored.id,
                ready_at=now, expires_at=now + timedelta(days=KEEP_DAYS),
                error=None):
            db.session.rollback()
            return 'skipped'
        creator = db.session.get(User, export.creator_id)
        Notice.send(creator, 'export_ready', url=DASHBOARD_URL,
                    text='Your analytics export is ready to download.',
                    export_id=export_id)
        AuditLog.record(None, 'export_ready', target=export,
                        size=len(data))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        reason = type(exc).__name__
        current_app.logger.warning(
            'Analytics export %s failed: %s', export_id, reason)
        fail_export(export_id, reason)
        return 'failed'
    return 'built'


def ready_email(export, creator):
    """The (text, html) bodies of the email that says `export` is ready, with
    a link signed for LINK_SECONDS to its download page."""
    base = current_app.config['PUBLIC_BASE_URL'].rstrip('/')
    token = storage.signed_token(export.file_id, creator.id, LINK_SECONDS)
    context = {
        'user': creator, 'export': export,
        'kind_label': KIND_LABELS[export.kind],
        'first': export.range_start.isoformat(),
        'last': export.range_end.isoformat(),
        'keep_days': KEEP_DAYS,
        'download_url': '%s%s?%s' % (
            base, DOWNLOAD_PATH % export.id, urlencode({'token': token})),
        'dashboard_url': base + DASHBOARD_URL}
    return (render_template('email/export_ready.txt', **context),
            render_template('email/export_ready.html', **context))


def release_claim(export_id, claimed_at):
    """Give back the claim that stamped `emailed_at` with `claimed_at`, so a
    later run may send again. True when this call gave it back."""
    released = db.session.execute(
        sa.update(AnalyticsExport)
        .where(AnalyticsExport.id == export_id,
               AnalyticsExport.emailed_at == claimed_at)
        .values(emailed_at=None)
        .execution_options(synchronize_session=False)).rowcount == 1
    db.session.commit()
    return released


def email_ready(now):
    """Email each creator whose export is ready and not yet emailed, once.
    The UPDATE that stamps `emailed_at` is the claim, made before the send:
    whoever gets it sends, and a rerun finds the stamp and does not. A send
    that fails is logged by its class name and its claim is given back, so
    the next run tries again, until EMAIL_WINDOW after the export became
    ready; after that the export is left unemailed (it stays ready, and the
    inbox notice says so either way). Returns {'emailed': n, 'email_failed':
    n}."""
    result = {'emailed': 0, 'email_failed': 0}
    ids = list(db.session.scalars(
        sa.select(AnalyticsExport.id)
        .where(AnalyticsExport.status == 'ready',
               AnalyticsExport.emailed_at.is_(None),
               AnalyticsExport.ready_at >= now - EMAIL_WINDOW,
               AnalyticsExport.expires_at > now)
        .order_by(AnalyticsExport.id).limit(BATCH)))
    for export_id in ids:
        claimed = db.session.execute(
            sa.update(AnalyticsExport)
            .where(AnalyticsExport.id == export_id,
                   AnalyticsExport.status == 'ready',
                   AnalyticsExport.emailed_at.is_(None))
            .values(emailed_at=now)
            .execution_options(synchronize_session=False)).rowcount == 1
        db.session.commit()
        if not claimed:
            continue
        export = get_export(export_id)
        creator = db.session.get(User, export.creator_id)
        try:
            text_body, html_body = ready_email(export, creator)
            send_email(
                EMAIL_SUBJECT, sender=current_app.config['ADMINS'][0],
                recipients=[creator.email], text_body=text_body,
                html_body=html_body, sync=True)
        except Exception as exc:
            db.session.rollback()
            release_claim(export_id, now)
            current_app.logger.warning(
                'Analytics export %s email failed: %s', export_id,
                type(exc).__name__)
            result['email_failed'] += 1
        else:
            result['emailed'] += 1
    return result


def exports_job(now=None):
    """Build the queued exports, oldest first and at most BATCH in a run,
    expire the ready ones that are KEEP_DAYS old, queue again the ones a run
    left half way, and email each creator whose export is ready, once.
    `now` is the current time when None. Returns {'built', 'failed',
    'skipped', 'expired', 'requeued', 'emailed', 'email_failed'}: a count
    for each."""
    now = as_utc(now) if now else utcnow()
    result = {'built': 0, 'failed': 0, 'skipped': 0,
              'expired': expire_ready(now), 'requeued': requeue_stale(now)}
    queued = list(db.session.scalars(
        sa.select(AnalyticsExport.id)
        .where(AnalyticsExport.status == 'queued')
        .order_by(AnalyticsExport.id).limit(BATCH)))
    for export_id in queued:
        result[run_export(export_id, now)] += 1
    result.update(email_ready(now))
    return result
