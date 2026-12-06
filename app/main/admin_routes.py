"""Admin routes for granting and revoking moderators."""
from datetime import datetime, timedelta
import json
import re
from flask import current_app, flash, redirect, render_template, request, \
    url_for
from flask_babel import _
from flask_login import current_user
import sqlalchemy as sa
from app import db
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import admin_required
from app.models import AuditLog, User
from app.moderation.rules import AUDIT_ACTIONS
from app.pagination import last_page_redirect, requested_page

DATE_FORMAT = '%Y-%m-%d'
DATE_PATTERN = re.compile(r'\d{4}-\d{2}-\d{2}')


def parse_date(value):
    if not DATE_PATTERN.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, DATE_FORMAT)
    except ValueError:
        return None


def audit_detail_text(log):
    try:
        detail = json.loads(log.detail_json)
    except ValueError:
        return log.detail_json
    if not isinstance(detail, dict):
        return json.dumps(detail)
    return ', '.join(
        '{}: {}'.format(key, value if isinstance(value, str)
                        else json.dumps(value))
        for key, value in detail.items())


@bp.route('/users')
@admin_required
def user_list():
    page = requested_page()
    users = db.paginate(
        sa.select(User).order_by(User.username, User.id),
        page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    out_of_range = last_page_redirect('main.user_list', page, users.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.user_list', page=users.next_num) \
        if users.has_next else None
    prev_url = url_for('main.user_list', page=users.prev_num) \
        if users.has_prev else None
    return render_template('users.html', title=_('Users'),
                           users=users.items, next_url=next_url,
                           prev_url=prev_url, form=EmptyForm())


def set_moderator(username, granted):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    form = EmptyForm()
    if form.validate_on_submit():
        if user.is_moderator != granted:
            user.is_moderator = granted
            AuditLog.record(
                current_user,
                'moderator_granted' if granted else 'moderator_revoked',
                target=user, username=user.username)
            db.session.commit()
        if granted:
            flash(_('%(username)s is now a moderator.',
                    username=user.username))
        else:
            flash(_('%(username)s is no longer a moderator.',
                    username=user.username))
    else:
        flash(_('The moderator role could not be changed. '
                'Please try again.'))
    return redirect(url_for('main.user_list'))


@bp.route('/user/<username>/make_moderator', methods=['POST'])
@admin_required
def grant_moderator(username):
    return set_moderator(username, True)


@bp.route('/user/<username>/remove_moderator', methods=['POST'])
@admin_required
def revoke_moderator(username):
    return set_moderator(username, False)


@bp.route('/audit')
@admin_required
def audit_log():
    moderator = request.args.get('moderator', '').strip()
    action = request.args.get('action', '')
    date_from = parse_date(request.args.get('from', '').strip())
    date_to = parse_date(request.args.get('to', '').strip())
    if action not in AUDIT_ACTIONS:
        action = ''

    query = sa.select(AuditLog)
    if moderator:
        query = query.where(AuditLog.actor_id == sa.select(User.id).where(
            User.username == moderator).scalar_subquery())
    if action:
        query = query.where(AuditLog.action == action)
    if date_from:
        query = query.where(AuditLog.created_at >= date_from)
    if date_to:
        try:
            query = query.where(
                AuditLog.created_at < date_to + timedelta(days=1))
        except OverflowError:
            pass
    query = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())

    filters = {name: value for name, value in (
        ('moderator', moderator),
        ('action', action),
        ('from', date_from.strftime(DATE_FORMAT) if date_from else ''),
        ('to', date_to.strftime(DATE_FORMAT) if date_to else ''),
    ) if value}

    page = requested_page()
    logs = db.paginate(query, page=page,
                       per_page=current_app.config['POSTS_PER_PAGE'],
                       error_out=False)
    out_of_range = last_page_redirect('main.audit_log', page, logs.total,
                                      **filters)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.audit_log', page=logs.next_num, **filters) \
        if logs.has_next else None
    prev_url = url_for('main.audit_log', page=logs.prev_num, **filters) \
        if logs.has_prev else None
    rows = [{'log': log, 'detail': audit_detail_text(log)}
            for log in logs.items]
    return render_template('audit_log.html', title=_('Audit log'),
                           rows=rows, actions=AUDIT_ACTIONS,
                           filters=filters, next_url=next_url,
                           prev_url=prev_url)
