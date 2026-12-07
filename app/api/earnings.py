"""API endpoints for tips, refunds, creator earnings and the admin ledger."""
from flask import Response, abort, request
import sqlalchemy as sa
from app import db
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_visible_post_or_404
from app.api.errors import bad_request
from app.api.moderation import iso, json_object
from app.creator import earnings, gating, refunds, tips
from app.models import LedgerEntry, User
from app.payments import ledger
from app.roles import creator_required

MAX_PER_PAGE = 100


def tip_item(tip, count):
    """A tip as its tipper sees it. The amount is the tipper's own; a post
    shows others only `tip_count`."""
    return {
        'id': tip.id,
        'post_id': tip.post_id,
        'amount': tip.amount_cents // 100,
        'amount_cents': tip.amount_cents,
        'note': tip.note,
        'payment_id': tip.payment_id,
        'tip_count': count,
        'created_at': iso(tip.created_at),
    }


def earnings_item(figures):
    """The earnings overview with its dates as ISO strings."""
    return {
        **figures,
        'weeks': [{**week, 'week_start': week['week_start'].isoformat()}
                  for week in figures['weeks']],
        'next_payout_at': iso(figures['next_payout_at']),
        'payments': [{**payment, 'created_at': iso(payment['created_at'])}
                     for payment in figures['payments']],
    }


def ledger_item(entry):
    return {
        'id': entry.id,
        'group_key': entry.group_key,
        'account': entry.account,
        'user_id': entry.user_id,
        'type': entry.type,
        'amount_cents': entry.amount_cents,
        'balance_after': entry.balance_after,
        'idem_key': entry.idem_key,
        'provider_ref': entry.provider_ref,
        'related_id': entry.related_id,
        'created_at': iso(entry.created_at),
    }


@bp.route('/posts/<int:id>/tips', methods=['POST'])
@token_auth.login_required
def tip_post(id):
    """Tip a post from {amount, card_token, note?}: `amount` is whole dollars,
    1 to 200. An Idempotency-Key header (or an `idempotency_key` in the body)
    is required, a 400 without one: a repeat of the request with the same key
    charges once, and a second tip sends a new key. 201 for a new tip, 200 for
    a repeat of a key that already made it."""
    if not 0 < id <= ledger.MAX_ROW_ID:
        abort(404)
    tipper = token_auth.current_user()
    post = get_visible_post_or_404(id, tipper)
    data = json_object()
    key = request.headers.get('Idempotency-Key')
    if key is None:
        key = data.get('idempotency_key')
    tip, created = tips.tip_post(
        tipper, post, data.get('amount'), note=data.get('note'),
        card_token=data.get('card_token'), key=key)
    return tip_item(tip, tips.tip_count(tip.post_id)), 201 if created else 200


@bp.route('/posts/<int:id>/tips', methods=['GET'])
@token_auth.login_required
def get_post_tips(id):
    """How many tips a post has: {tip_count}, paid tips only and never an
    amount. A post the viewer cannot see is a 404, as for a tip."""
    if not 0 < id <= ledger.MAX_ROW_ID:
        abort(404)
    viewer = token_auth.current_user()
    post = get_visible_post_or_404(id, viewer)
    if gating.locked_for(post, viewer):
        abort(404)
    return {'tip_count': tips.tip_count(post.id)}


@bp.route('/payments/<int:id>/refund', methods=['POST'])
@token_auth.login_required
def refund_payment(id):
    """Refund the whole of a tip or subscription charge: the creator who
    earned it within 14 days, an admin at any time."""
    refund = refunds.refund_payment(token_auth.current_user(), id)
    return {'id': refund.id, 'payment_id': id,
            'amount_cents': refund.amount_cents,
            'refunded_at': iso(refund.created_at)}


@bp.route('/me/earnings', methods=['GET'])
@creator_required
def my_earnings():
    return earnings_item(earnings.overview(token_auth.current_user().id))


@bp.route('/me/earnings.csv', methods=['GET'])
@creator_required
def my_earnings_csv():
    return Response(
        earnings.weeks_csv(token_auth.current_user().id), mimetype='text/csv',
        headers={'Content-Disposition':
                 'attachment; filename="earnings.csv"'})


@bp.route('/admin/ledger', methods=['GET'])
@token_auth.login_required
def admin_ledger():
    """The ledger rows of one user's account, newest first, with the account's
    balance and the sum of all its rows, which are always equal."""
    if not token_auth.current_user().is_admin:
        abort(403)
    user_id = request.args.get('user', type=int)
    if user_id is None:
        return bad_request('must include an integer user query parameter')
    if not 0 < user_id <= ledger.MAX_ROW_ID or db.session.get(
            User, user_id) is None:
        abort(404)
    page = max(request.args.get('page', 1, type=int), 1)
    per_page = min(max(request.args.get('per_page', 20, type=int), 1),
                   MAX_PER_PAGE)
    account = ledger.user_account(user_id)
    rows = (LedgerEntry.account == account,)
    total = db.session.scalar(
        sa.select(sa.func.count()).select_from(LedgerEntry).where(*rows))
    entries = db.session.scalars(
        sa.select(LedgerEntry).where(*rows)
        .order_by(LedgerEntry.id.desc())
        .limit(per_page).offset((page - 1) * per_page)).all()
    return {
        'user_id': user_id,
        'balance_cents': ledger.balance(account),
        'entries_sum_cents': db.session.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents),
                                       0)).where(*rows)),
        'items': [ledger_item(entry) for entry in entries],
        'page': page, 'per_page': per_page, 'total': total}
