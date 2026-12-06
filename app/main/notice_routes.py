"""Routes for a user's notices."""
from datetime import datetime, timezone
import json
from flask import render_template, url_for, current_app
from flask_login import current_user, login_required
from flask_babel import _
import sqlalchemy as sa
from app import db
from app.main import bp
from app.models import Notice
from app.moderation import utcnow
from app.moderation.rules import REASON_LABELS
from app.pagination import requested_page, last_page_redirect


def notice_data(notice):
    """The notice's data as a dict, empty when it cannot be read."""
    try:
        data = json.loads(notice.data_json)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def blocked_until(data):
    """The `until` of a posting_blocked notice as 'YYYY-MM-DD HH:MM' UTC."""
    try:
        until = datetime.fromisoformat(data['until'])
    except (KeyError, TypeError, ValueError):
        return None
    if until.tzinfo is not None:
        until = until.astimezone(timezone.utc)
    return until.strftime('%Y-%m-%d %H:%M')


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
             'created_at': notice.created_at, 'is_new': notice.read_at is None}
            for notice in paged.items]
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
