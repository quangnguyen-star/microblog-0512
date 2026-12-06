"""The settings page: a shell with one section per feature."""
from flask import render_template
from flask_login import login_required
from flask_babel import _
from app.main import bp


@bp.route('/settings')
@login_required
def settings():
    return render_template('settings.html', title=_('Settings'))
