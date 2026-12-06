"""Routes for the public transparency page."""
from flask import render_template
from flask_babel import _
from app.main import bp
from app.moderation.rules import REASON_LABELS, TARGET_HOURS
from app.moderation.stats import monthly_stats


@bp.route('/transparency')
def transparency():
    return render_template('transparency.html', title=_('Transparency report'),
                           months=monthly_stats(),
                           reason_labels=REASON_LABELS,
                           target_hours=TARGET_HOURS)
