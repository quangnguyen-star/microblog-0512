"""Routes for a user's notices."""
from datetime import datetime, timezone
import json
from flask import render_template, url_for, current_app
from flask_login import current_user, login_required
from flask_babel import _, lazy_gettext as _l
import sqlalchemy as sa
from app import db
from app.main import bp
from app.models import Event, Notice
from app.moderation import utcnow
from app.moderation.rules import NOTICE_KINDS, REASON_LABELS
from app.pagination import requested_page, last_page_redirect

EVENT_KINDS = ('event_reminder', 'event_cancelled', 'event_updated',
               'event_waitlist_promoted')

# One generic line per feed and creator kind. It never repeats post text, an
# article title or an agent name, so it is safe whatever data the notice has.
FEED_NOTICE_TEXTS = {
    'article_returned_to_draft': _l('Your article was returned to draft.'),
    'agent_paused': _l('One of your agents was paused.'),
    'content_warning_added': _l('A content warning was added to your post.'),
    'content_warning_removed': _l(
        'A content warning was removed from your post.'),
    'practice_report_ready': _l('Your practice interview report is ready.'),
    'practice_report_failed': _l(
        'Your practice interview report could not be scored. You can try '
        'again.'),
}

# The kinds of the room, subscription, payment, brand, offer, list and export
# families. Each may carry {text, url}; the inbox shows a clean text and links
# a site-relative url, else this line, so a notice never fails to render.
CREATOR_NOTICE_PREFIXES = ('room_', 'sub_', 'payment_', 'brand_', 'offer_',
                           'list_', 'export_')
CREATOR_NOTICE_TEXT_MAX = 200
GENERIC_NOTICE_TEXT = _l('You have a new notification.')


def notice_data(notice):
    """The notice's data as a dict, empty when it cannot be read."""
    try:
        data = json.loads(notice.data_json)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def utc_minute(value):
    """An isoformat string as 'YYYY-MM-DD HH:MM' UTC, None when unreadable."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime('%Y-%m-%d %H:%M')


def blocked_until(data):
    """The `until` of a posting_blocked notice as 'YYYY-MM-DD HH:MM' UTC."""
    return utc_minute(data.get('until'))


def is_creator_notice(kind):
    """True for the kinds of the creator and live families."""
    return kind in NOTICE_KINDS and kind.startswith(CREATOR_NOTICE_PREFIXES)


def creator_notice_text(data):
    """The `text` a creator notice carries, None when it is missing, not a
    string, blank or longer than CREATOR_NOTICE_TEXT_MAX."""
    text = data.get('text')
    if (not isinstance(text, str) or not text.strip()
            or len(text) > CREATOR_NOTICE_TEXT_MAX):
        return None
    return text


def creator_notice_url(notice):
    """The site-relative `url` a creator notice carries, None for any other
    kind and for a url that is not a path on this site."""
    if not is_creator_notice(notice.kind):
        return None
    url = notice_data(notice).get('url')
    if (isinstance(url, str) and url.isprintable() and url.startswith('/')
            and not url.startswith('//') and '\\' not in url):
        return url
    return None


def event_id_of(data):
    """The event_id of an event notice, None when it is not a whole number."""
    event_id = data.get('event_id')
    if isinstance(event_id, bool) or not isinstance(event_id, int):
        return None
    return event_id


def event_notice_text(kind, data):
    """The sentence of an event notice, None when its event_id, title or
    starts_at is missing or unreadable."""
    title = data.get('title')
    starts = utc_minute(data.get('starts_at'))
    if (event_id_of(data) is None or starts is None
            or not isinstance(title, str) or not title.strip()):
        return None
    if kind == 'event_reminder':
        return _('Reminder: %(title)s starts at %(starts)s UTC.',
                 title=title, starts=starts)
    if kind == 'event_cancelled':
        return _('%(title)s was cancelled.', title=title)
    if kind == 'event_updated':
        return _('%(title)s was updated.', title=title)
    return _('You are now going to %(title)s.', title=title)


def event_link_id(notice):
    """The event an event notice links to, None when the notice shows the
    generic sentence."""
    if notice.kind not in EVENT_KINDS:
        return None
    data = notice_data(notice)
    if event_notice_text(notice.kind, data) is None:
        return None
    return event_id_of(data)


def notice_text(notice):
    """The sentence a notice shows. It never repeats post text or a name.

    An unknown kind, or a missing or unusable data key, gives the generic
    sentence rather than an error.
    """
    data = notice_data(notice)
    kind = notice.kind
    if kind == 'post_removed':
        reason = data.get('reason')
        if isinstance(reason, str) and reason in REASON_LABELS:
            text = _('Your post was removed. Reason: %(reason)s.',
                     reason=str(REASON_LABELS[reason]))
            note = data.get('note')
            if isinstance(note, str) and note.strip():
                text += ' ' + _('Note: %(note)s', note=note)
            return text
    elif kind == 'post_restored':
        return _('Your post was restored after your appeal.')
    elif kind == 'appeal_upheld':
        return _('Your appeal was reviewed and the removal stands.')
    elif kind == 'user_warned':
        return _('You received a warning about your post.')
    elif kind == 'posting_blocked':
        until = blocked_until(data)
        if until is not None:
            return _('You cannot post until %(until)s UTC.', until=until)
    elif kind == 'posting_unblocked':
        return _('You can post again.')
    elif kind == 'report_actioned':
        return _('Action was taken on a post you reported.')
    elif kind == 'report_dismissed':
        return _('No action was taken on a post you reported.')
    elif kind == 'report_overdue':
        return _('A reported post is past the 48-hour review target.')
    elif kind == 'message_removed':
        reason = data.get('reason')
        if isinstance(reason, str) and reason in REASON_LABELS:
            text = _('A message you sent was removed. Reason: %(reason)s.',
                     reason=str(REASON_LABELS[reason]))
            note = data.get('note')
            if isinstance(note, str) and note.strip():
                text += ' ' + _('Note: %(note)s', note=note)
            return text
    elif kind == 'message_warned':
        return _('You received a warning about a message you sent.')
    elif kind == 'message_report_actioned':
        return _('Action was taken on a message you reported.')
    elif kind == 'message_report_dismissed':
        return _('No action was taken on a message you reported.')
    elif kind in EVENT_KINDS:
        text = event_notice_text(kind, data)
        if text is not None:
            return text
    elif kind in FEED_NOTICE_TEXTS:
        return str(FEED_NOTICE_TEXTS[kind])
    elif is_creator_notice(kind):
        return creator_notice_text(data) or str(GENERIC_NOTICE_TEXT)
    return _('You have a new notification.')


@bp.route('/inbox')
@login_required
def notices():
    page = requested_page()
    query = sa.select(Notice).where(
        Notice.user_id == current_user.id).order_by(
        Notice.created_at.desc(), Notice.id.desc())
    paged = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.notices', page, paged.total)
    if out_of_range:
        return out_of_range
    # the page is built before the rows are marked read, so a row that was
    # unread when it was requested still shows its New badge
    rows = [{'id': notice.id, 'text': notice_text(notice),
             'created_at': notice.created_at, 'is_new': notice.read_at is None,
             'event_id': event_link_id(notice), 'event_url': None,
             'url': creator_notice_url(notice)}
            for notice in paged.items]
    event_ids = {row['event_id'] for row in rows
                 if row['event_id'] is not None}
    if event_ids:
        existing = set(db.session.scalars(
            sa.select(Event.id).where(Event.id.in_(list(event_ids)))))
        for row in rows:
            if row['event_id'] in existing:
                row['event_url'] = url_for('main.event_page',
                                           event_id=row['event_id'])
    db.session.execute(
        sa.update(Notice).where(Notice.user_id == current_user.id,
                                Notice.read_at.is_(None)).values(
            read_at=utcnow()))
    db.session.commit()
    next_url = url_for('main.notices', page=paged.next_num) \
        if paged.has_next else None
    prev_url = url_for('main.notices', page=paged.prev_num) \
        if paged.has_prev else None
    return render_template('notices.html', title=_('Notifications'),
                           notices=rows, next_url=next_url, prev_url=prev_url,
                           newer_label=_('Newer notifications'),
                           older_label=_('Older notifications'))
