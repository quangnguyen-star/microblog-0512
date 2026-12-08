"""Reports of lists and collections, the moderator queue and the decisions.

The shape is the one of post reports (`app/moderation/reports.py` and
`decisions.py`), in code of its own over `content_report`: `target_type` is
'list' or 'collection' and `target_id` has no foreign key, because the target
is one of two tables.

Filing. A list or collection the reporter may not see (private, removed,
blocked, unknown or an id beyond the database range) is a 404, so a report
never says that it exists, and the owner's own is a 403. Then the reason (one
of REPORT_REASONS) and the note (at most REPORT_NOTE_MAX characters, no
control character, surrogate or text direction override) are checked, each a
400. The table holds one report per reporter and target for good: a second
request while the report is open answers with it and files nothing (`created`
False), also when two requests race, since the loser of the UNIQUE constraint
reads the winner's row; once a moderator has decided it, the same reporter
gets a 409. A reporter may file DAY_CAP reports a day (UTC), counting only
reports that are filed; the next is a 429 with retry_after. A report tells
nobody: not the owner, not the members, not the followers.

Deciding. A moderator or an admin (anybody else gets a 403) dismisses the open
reports of a target or removes the target. Removing sets `moderation_status`
to 'removed', which makes it a 404 for everyone and takes it out of its owner's
count, and sends the owner a `list_removed` or `list_collection_removed`
notice with the reason and the moderator's note. Every open report of the
target closes under that one decision, `actioned` for a removal and
`dismissed` otherwise. Nobody decides on their own list or collection, and
reporters get no notice. A moderator reads a target only while it has an open
report.

A deleted target. The owner can delete a list or collection that has open
reports (`delete_list` and `delete_collection` leave `content_report` alone),
and a report can be filed just as a moderator removes the target. Such a
report is moot, so it is closed as `dismissed` with no `decided_by_id`:
`close_orphans` does it with one UPDATE per target type, every time the queue
is read or a decision is made, and records one `list_decision_dismiss` audit
row that says how many it closed. The queue never lists one in any case.

Every function that writes commits once and raises ListError. Messages are
lazy, so str() one only inside a request; the text of a removal notice is
stored, so it is plain English made here.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import math
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db, usage
from app.lists import ListError
from app.lists import collections as collection_service
from app.lists import lists as list_service
from app.lists.members import members_query
from app.lists.suggest import seconds_until_tomorrow
from app.lists.text import has_override, is_plain
from app.models import (
    AuditLog, Collection, ContentReport, Notice, User, UserList)
from app.moderation import utcnow
from app.moderation.rules import REPORT_NOTE_MAX, REPORT_REASONS

SCOPE = 'list_report'
DAY_CAP = 20
ACTIONS = ('dismiss', 'remove')
STATUS_AFTER = {'dismiss': 'dismissed', 'remove': 'actioned'}
# kind -> (model, notice kind of a removal)
TARGETS = {
    'list': (UserList, 'list_removed'),
    'collection': (Collection, 'list_collection_removed'),
}
NOTICE_TEXT_MAX = 200
PREVIEW_LIMIT = 20
REASON_WORDS = {
    'spam': 'spam',
    'harassment': 'harassment',
    'false_information': 'false information',
    'other': 'other',
}
SLOW_DOWN = _l('You have sent all the reports you can for today. '
               'Try again tomorrow.')
OWN = {
    'list': _l('You cannot report your own list.'),
    'collection': _l('You cannot report your own collection.'),
}
DECIDED = {
    'list': _l('A moderator has already looked at your report of this list.'),
    'collection': _l('A moderator has already looked at your report of this '
                     'collection.'),
}
NOTHING_OPEN = {
    'list': _l('This list has no open reports to decide on.'),
    'collection': _l('This collection has no open reports to decide on.'),
}


@dataclass
class QueueRow:
    kind: str
    target: object
    owner_name: str
    reasons: Counter
    count: int
    oldest_report_at: datetime

    @property
    def age_hours(self):
        age = utcnow() - self.oldest_report_at
        return round(age.total_seconds() / 3600, 1)


@dataclass
class QueuePage:
    """One page of the queue, with the parts of a Flask-SQLAlchemy Pagination
    that a page needs."""
    rows: list
    page: int
    per_page: int
    total: int

    @property
    def pages(self):
        return max(math.ceil(self.total / self.per_page), 1)

    @property
    def has_next(self):
        return self.page < self.pages

    @property
    def has_prev(self):
        return self.page > 1

    @property
    def next_num(self):
        return self.page + 1

    @property
    def prev_num(self):
        return self.page - 1


def not_found(kind):
    if kind == 'collection':
        return collection_service.not_found()
    return list_service.not_found()


def require_moderator(user):
    """Who reads and decides on reported lists and collections: an admin or a
    moderator, as for post reports."""
    if not user.can_moderate():
        raise ListError(403, _l(
            'Only moderators can handle list and collection reports.'))


def clean_reason(value):
    if not isinstance(value, str) or value not in REPORT_REASONS:
        raise ListError(400, _l('Pick a reason for the report.'))
    return value


def clean_note(value):
    """The stored note: None when it is missing or blank. A line feed and a
    tab are allowed in it; the check runs on the raw value, since stripping
    removes some control characters."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ListError(400, _l('The note must be text.'))
    if not is_plain(value, allow='\n\t') or has_override(value):
        raise ListError(400, _l(
            'A note cannot hold control characters or text direction '
            'overrides.'))
    note = value.strip()
    if len(note) > REPORT_NOTE_MAX:
        raise ListError(400, _l('The note can be at most %(max)s characters.',
                                max=REPORT_NOTE_MAX))
    return note or None


def get_target(kind, target_id, viewer):
    """The list or collection as `viewer` may see it, else a 404."""
    if kind == 'collection':
        return collection_service.get_collection(target_id, viewer)
    if kind == 'list':
        return list_service.get_list(target_id, viewer)
    raise not_found('list')


def report_of(reporter_id, kind, target_id):
    return db.session.scalar(sa.select(ContentReport).where(
        ContentReport.reporter_id == reporter_id,
        ContentReport.target_type == kind,
        ContentReport.target_id == target_id))


def repeat(report, kind):
    """What a second request for the same report answers: the open report
    itself, or a 409 once it was decided."""
    if report.status != 'open':
        raise ListError(409, DECIDED[kind])
    return report, False


def file_report(reporter, kind, target_id, reason, note=None):
    """Report a list or collection. Answers (report, created): asking again
    while the report is open changes nothing and answers the open report.

    The order of the checks is the one of post reports: what the reporter may
    see (404), their own (403), the reason and the note (400), the quota
    (429). usage.reserve commits and expires the session, so the ids are read
    as plain ints first.
    """
    target = get_target(kind, target_id, reporter)
    if target.owner_id == reporter.id:
        raise ListError(403, OWN[kind])
    reason = clean_reason(reason)
    note = clean_note(note)
    reporter_id, target_id = reporter.id, target.id
    existing = report_of(reporter_id, kind, target_id)
    if existing is not None:
        return repeat(existing, kind)
    if not usage.reserve(SCOPE, reporter_id, DAY_CAP, 'day'):
        raise ListError(429, SLOW_DOWN, retry_after=seconds_until_tomorrow())
    report = ContentReport(reporter_id=reporter_id, target_type=kind,
                           target_id=target_id, reason=reason, note=note)
    try:
        # the savepoint takes only the insert with it when it fails
        with db.session.begin_nested():
            db.session.add(report)
            db.session.flush()
    except IntegrityError:
        # a concurrent request filed the same report between our lookup and
        # our insert: answer as if it was filed already
        existing = report_of(reporter_id, kind, target_id)
        if existing is None:
            raise ListError(409, _l('Try again in a moment.')) from None
        return repeat(existing, kind)
    AuditLog.record(reporter, 'list_report_filed', target=report,
                    reason=reason, kind=kind, item_id=target_id)
    db.session.commit()
    return report, True


def live_target(viewer_id):
    """The condition that an open report's target is there, not removed and
    not the viewer's own."""
    return sa.or_(*[
        sa.and_(ContentReport.target_type == kind, sa.exists().where(
            model.id == ContentReport.target_id,
            model.moderation_status != 'removed',
            model.owner_id != viewer_id))
        for kind, (model, _notice) in TARGETS.items()])


def close_orphans():
    """Close the open reports whose list or collection is deleted or removed
    already: moot, so `dismissed` with no moderator. Idempotent, and a row
    another request closes meanwhile is simply not found. Answers how many
    it closed."""
    now = utcnow()
    closed = 0
    for kind, (model, _notice) in TARGETS.items():
        closed += db.session.execute(
            sa.update(ContentReport)
            .where(ContentReport.target_type == kind,
                   ContentReport.status == 'open',
                   ~sa.exists().where(
                       model.id == ContentReport.target_id,
                       model.moderation_status != 'removed'))
            .values(status='dismissed', decided_at=now, decided_by_id=None)
            .execution_options(synchronize_session=False)).rowcount
    if closed:
        AuditLog.record(None, 'list_decision_dismiss', reports_closed=closed,
                        cause='target_gone')
    db.session.commit()
    return closed


def queue_rows(groups):
    """The QueueRow of each (target_type, target_id, total, oldest) group,
    with a fixed number of queries however many there are: the targets of
    each type, their owners and the reasons."""
    ids = {kind: [group.target_id for group in groups
                  if group.target_type == kind] for kind in TARGETS}
    targets = {}
    for kind, (model, _notice) in TARGETS.items():
        if ids[kind]:
            for target in db.session.scalars(
                    sa.select(model).where(model.id.in_(ids[kind]))):
                targets[(kind, target.id)] = target
    owners = dict(db.session.execute(sa.select(User.id, User.username).where(
        User.id.in_({target.owner_id for target in targets.values()}))).all())
    reasons = {}
    if groups:
        for kind, target_id, reason, count in db.session.execute(
                sa.select(ContentReport.target_type, ContentReport.target_id,
                          ContentReport.reason, sa.func.count())
                .where(ContentReport.status == 'open', sa.or_(*[
                    sa.and_(ContentReport.target_type == kind,
                            ContentReport.target_id.in_(ids[kind]))
                    for kind in TARGETS if ids[kind]]))
                .group_by(ContentReport.target_type, ContentReport.target_id,
                          ContentReport.reason)):
            reasons.setdefault((kind, target_id), Counter())[reason] = count
    return [QueueRow(
        kind=group.target_type, target=targets[(group.target_type,
                                                group.target_id)],
        owner_name=owners[targets[(group.target_type,
                                   group.target_id)].owner_id],
        reasons=reasons.get((group.target_type, group.target_id), Counter()),
        count=group.total, oldest_report_at=group.oldest)
        for group in groups if (group.target_type, group.target_id)
        in targets]


def queue_page(viewer, page, per_page):
    """One page of the open reports grouped by target, oldest first, as a
    QueuePage. Targets that are gone or removed are never in it, and the
    viewer's own are left out. `page` is read as given (the caller clamps
    it)."""
    require_moderator(viewer)
    viewer_id = viewer.id
    close_orphans()
    groups = (
        sa.select(ContentReport.target_type, ContentReport.target_id,
                  sa.func.count().label('total'),
                  sa.func.min(ContentReport.created_at).label('oldest'))
        .where(ContentReport.status == 'open', live_target(viewer_id))
        .group_by(ContentReport.target_type, ContentReport.target_id))
    total = db.session.scalar(
        sa.select(sa.func.count()).select_from(groups.subquery()))
    found = db.session.execute(
        groups.order_by(sa.func.min(ContentReport.created_at),
                        ContentReport.target_type, ContentReport.target_id)
        .limit(per_page).offset((page - 1) * per_page)).all()
    return QueuePage(queue_rows(found), page, per_page, total)


def open_reports_of(kind, target_id):
    return db.session.scalars(
        sa.select(ContentReport)
        .where(ContentReport.target_type == kind,
               ContentReport.target_id == target_id,
               ContentReport.status == 'open')
        .order_by(ContentReport.created_at, ContentReport.id)).all()


def load_target(kind, target_id):
    """The list or collection for a moderator, whoever owns it and whether it
    is public or not; a 404 for an unknown kind, an id no row can have, a
    missing target and a removed one."""
    if kind not in TARGETS:
        raise not_found('list')
    model = TARGETS[kind][0]
    target = (db.session.get(model, target_id)
              if list_service.is_id(target_id) else None)
    if target is None or target.moderation_status == 'removed':
        raise not_found(kind)
    return target


def review_target(viewer, kind, target_id):
    """(target, open reports) of a target a moderator reviews. A target with
    no open report is a 404, so a moderator never reads one that nobody
    reported; the moderator's own is a 403."""
    require_moderator(viewer)
    close_orphans()
    target = load_target(kind, target_id)
    if target.owner_id == viewer.id:
        raise ListError(403, _l(
            'You cannot decide on reports about your own %(kind)s.',
            kind=kind))
    reports = open_reports_of(kind, target.id)
    if not reports:
        raise not_found(kind)
    return target, reports


def preview(viewer, kind, target):
    """What a moderator reads to judge a target: for a list its accounts, for
    a collection its first posts as `viewer` reads them (a post that cannot be
    read is a placeholder). At most PREVIEW_LIMIT of them. Str() the lazy
    `message` of an item only inside a request."""
    if kind == 'list':
        accounts = db.session.scalars(
            members_query(target).limit(PREVIEW_LIMIT)).all()
        return {'total': list_service.member_count(target),
                'members': [account.username for account in accounts],
                'posts': []}
    items = db.session.scalars(
        collection_service.items_query(target).limit(PREVIEW_LIMIT)).all()
    return {'total': collection_service.item_count(target), 'members': [],
            'posts': collection_service.item_dicts(target, items, viewer)}


def removal_text(kind, name, reason, note):
    """The line of the notice an owner gets for a removal, at most
    NOTICE_TEXT_MAX characters, which is what the inbox shows."""
    text = 'Your %s "%s" was removed by a moderator. Reason: %s.' % (
        kind, name, REASON_WORDS[reason])
    if note:
        note = ' '.join(note.split())
        room = NOTICE_TEXT_MAX - len(text) - len(' Note: ')
        if room > 1:
            text += ' Note: ' + (
                note if len(note) <= room else note[:room - 1].rstrip()
                + '…')
    return text


def decide(moderator, kind, target_id, action, reason=None, note=None):
    """Dismiss the open reports of a list or collection, or remove it, and
    answer how many reports were closed.

    A removal needs a reason from REPORT_REASONS and may carry a note for the
    owner; a dismissal takes neither. The UPDATE that closes the reports is
    the guard: of two moderators deciding at once only one finds open rows,
    and the other gets a 409 and changes nothing.
    """
    require_moderator(moderator)
    if action not in ACTIONS:
        raise ListError(400, _l('Pick a decision.'))
    if action == 'remove' and (
            not isinstance(reason, str) or reason not in REPORT_REASONS):
        raise ListError(400, _l('Pick a reason for the removal.'))
    note = clean_note(note)
    if action != 'remove':
        reason = note = None
    close_orphans()
    target = load_target(kind, target_id)
    if target.owner_id == moderator.id:
        raise ListError(403, _l(
            'You cannot decide on reports about your own %(kind)s.',
            kind=kind))
    now = utcnow()
    closed = db.session.execute(
        sa.update(ContentReport)
        .where(ContentReport.target_type == kind,
               ContentReport.target_id == target.id,
               ContentReport.status == 'open')
        .values(status=STATUS_AFTER[action], decided_at=now,
                decided_by_id=moderator.id)
        .execution_options(synchronize_session=False)).rowcount
    if not closed:
        db.session.rollback()
        raise ListError(409, NOTHING_OPEN[kind])
    if action == 'remove':
        target.moderation_status = 'removed'
        target.updated_at = now
        Notice.send(db.session.get(User, target.owner_id),
                    TARGETS[kind][1],
                    text=removal_text(kind, target.name, reason, note),
                    reason=reason, note=note)
        AuditLog.record(moderator, 'list_decision_remove', target=target,
                        reason=reason, note=note, reports_closed=closed,
                        kind=kind)
    else:
        AuditLog.record(moderator, 'list_decision_dismiss', target=target,
                        reports_closed=closed, kind=kind)
    db.session.commit()
    return closed
