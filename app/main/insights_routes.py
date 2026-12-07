"""The weekly insights box of the creator dashboard: the helper the fragment
`creator_analytics/_insights.html` reads, and the form that turns the email on
or off."""
from flask import current_app, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user
from app import db
from app.analytics import AnalyticsError, insights
from app.main import bp
from app.main.forms import EmptyForm
from app.roles import creator_required


def insights_box():
    """The insights card of the signed-in user. It never raises: a card that
    cannot be read is `unavailable`, so the page around it still renders with
    every number."""
    try:
        return insights.insights_of(current_user)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            'insights card not read: %s', type(exc).__name__)
        return insights.unavailable_card(current_user)


@bp.app_context_processor
def inject_insights_helpers():
    return {'insights_box': insights_box}


@bp.route('/creator/analytics/insights/email', methods=['POST'])
@creator_required
def settings_insights_email():
    """Set the weekly insights email from the box's form: an unticked box is
    absent from the form, so it means off."""
    if not EmptyForm().validate_on_submit():
        flash(_('Your insights setting could not be saved. '
                'Please try again.'))
    else:
        try:
            insights.set_email(current_user, 'email' in request.form)
        except AnalyticsError as error:
            flash(str(error.message))
        else:
            flash(_('Your insights setting is saved.'))
    return redirect(url_for('main.creator_analytics'))
