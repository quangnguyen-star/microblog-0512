"""The Earnings page of a creator: what is pending, available and paid out, by
week, with a CSV of the weeks and a refund button on each recent charge.

app/creator/earnings.py owns the figures and app/creator/refunds.py the rules
of a refund; these routes show them. Only a creator sees the page and the CSV.
"""
from datetime import timedelta
from flask import Response, abort, redirect, render_template, url_for
from flask_babel import _
from flask_login import current_user, login_required
from app import db
from app.creator import earnings, refunds
from app.main import bp
from app.main.creator_web import creator_page, expired_form, refuse, say
from app.main.forms import EmptyForm
from app.models import Payment
from app.moderation import utcnow
from app.payments import ledger
from app.services import RetryableError


def is_refundable(creator_id, payment, now):
    """Whether the creator may still refund `payment`, a row of the overview:
    not refunded, within the refund window and, as refunds.refund_payment
    allows, a tip or the last subscription charge of its payer."""
    if (payment['refunded']
            or now - payment['created_at']
            > timedelta(days=refunds.REFUND_DAYS)):
        return False
    return payment['kind'] == 'tip' or refunds.is_last_subscription_charge(
        db.session.get(Payment, payment['payment_id']), creator_id)


@bp.route('/earnings')
@creator_page
def earnings_page():
    figures = earnings.overview(current_user.id)
    now = utcnow()
    for payment in figures['payments']:
        payment['refundable'] = is_refundable(current_user.id, payment, now)
    return render_template(
        'creator/earnings.html', title=_('Earnings'), figures=figures,
        refund_days=refunds.REFUND_DAYS, form=EmptyForm())


@bp.route('/earnings.csv')
@creator_page
def earnings_csv():
    return Response(
        earnings.weeks_csv(current_user.id), mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename="earnings.csv"',
                 'Cache-Control': 'no-store'})


@bp.route('/payments/<int:payment_id>/refund', methods=['POST'])
@login_required
def refund_payment(payment_id):
    """Refund the whole of a tip or subscription charge the signed-in creator
    earned. A payment that is not theirs is a 404, as for the API."""
    back = url_for('main.earnings_page')
    if not 0 < payment_id <= ledger.MAX_ROW_ID:
        abort(404)
    if expired_form():
        return redirect(back)
    try:
        refunds.refund_payment(current_user, payment_id)
    except RetryableError as error:
        return refuse(error, back)
    say(_('The payment was refunded.'))
    return redirect(back)
