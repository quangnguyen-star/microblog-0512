"""Brand applications and approval.

A user applies to run campaigns as a brand; an admin approves or rejects the
application. brand_status is none, pending, approved or rejected: a user who
was never a brand or who was rejected may apply, a pending or approved brand
may not, and only a pending application can be decided. Like the rest of the
package, nothing here commits.
"""
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.models import AuditLog, Notice, User
from app.roles import is_approved_brand
from app.sponsor import SponsorError
from app.sponsor.rules import BRAND_NAME_MAX
from app.sponsor.text import clean_text

BRAND_URL = '/brand'


def clean_brand_name(value):
    return clean_text(value, 'brand name', BRAND_NAME_MAX)


def require_approved(brand):
    """The 403 of every campaign action of a user an admin has not approved."""
    if not is_approved_brand(brand):
        raise SponsorError(403, _l('Your brand has not been approved.'))


def locked_user(user_id):
    """The user, locked until the transaction ends and read fresh, so two
    decisions on one application are taken one after the other."""
    user = db.session.scalar(
        sa.select(User).where(User.id == user_id).with_for_update()
        .execution_options(populate_existing=True))
    if user is None:
        raise SponsorError(404, _l('User not found.'))
    return user


def apply(user, brand_name):
    """Put the application of `user` under the name `brand_name` for an admin
    to decide. A brand that is pending or approved is a 409."""
    name = clean_brand_name(brand_name)
    user = locked_user(user.id)
    if user.brand_status in ('pending', 'approved'):
        raise SponsorError(409, _l(
            'Your brand application is already %(status)s.',
            status=user.brand_status))
    user.brand_status = 'pending'
    user.brand_name = name
    AuditLog.record(user, 'brand_applied', target=user, brand_name=name)
    db.session.flush()
    return user


def decide(admin, brand_id, approve):
    """Approve or reject the pending application of user `brand_id`, tell
    them and keep the audit row. Any other brand_status is a 409."""
    brand = locked_user(brand_id)
    if brand.brand_status != 'pending':
        raise SponsorError(409, _l(
            'That brand is %(status)s, not waiting for a decision.',
            status=brand.brand_status))
    if approve:
        brand.brand_status = 'approved'
        Notice.send(brand, 'brand_approved', url=BRAND_URL,
                    text='Your brand was approved. You can create campaigns.')
    else:
        brand.brand_status = 'rejected'
        Notice.send(brand, 'brand_rejected', url=BRAND_URL,
                    text='Your brand application was not approved.')
    AuditLog.record(admin, 'brand_approved' if approve else 'brand_rejected',
                    target=brand, brand_name=brand.brand_name)
    db.session.flush()
    return brand


def approve(admin, brand_id):
    return decide(admin, brand_id, True)


def reject(admin, brand_id):
    return decide(admin, brand_id, False)
