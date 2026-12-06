"""Web routes for blocking and unblocking a user."""
from flask import flash, redirect, url_for
from flask_login import current_user, login_required
from flask_babel import _
import sqlalchemy as sa
from app import db
from app.main import bp
from app.main.forms import EmptyForm
from app.messaging import MessagingError
from app.messaging.blocks import block_user as block, \
    unblock_user as unblock
from app.models import User


@bp.route('/block/<username>', methods=['POST'])
@login_required
def block_user(username):
    form = EmptyForm()
    if not form.validate_on_submit():
        return redirect(url_for('main.index'))
    target = db.first_or_404(sa.select(User).where(User.username == username))
    try:
        block(current_user, target)
    except MessagingError as error:
        flash(str(error.message), 'danger')
    else:
        flash(_('User blocked.'))
    return redirect(url_for('main.user', username=target.username))


@bp.route('/unblock/<username>', methods=['POST'])
@login_required
def unblock_user(username):
    form = EmptyForm()
    if not form.validate_on_submit():
        return redirect(url_for('main.index'))
    target = db.first_or_404(sa.select(User).where(User.username == username))
    try:
        unblock(current_user, target)
    except MessagingError as error:
        flash(str(error.message), 'danger')
    else:
        flash(_('User unblocked.'))
    return redirect(url_for('main.user', username=target.username))
