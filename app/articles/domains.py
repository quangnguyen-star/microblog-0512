"""The domains an article's call to action may link to.

Only an admin changes the list, and each change is audited. An article keeps
the link it was written with when its domain is removed, but it cannot be
published, or go out on schedule, until the link is changed (see
service.validate_cta).
"""
import re
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.articles import ArticleError
from app.models import AuditLog, CtaDomain

DOMAIN_MAX = 255
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
DOMAIN_PATTERN = re.compile(r'(?:%s\.)+%s' % (LABEL, LABEL))


def require_admin(user):
    if not getattr(user, 'is_admin', False):
        raise ArticleError(403, _l(
            'Only an admin can change the list of domains.'))


def clean_domain(value):
    """`value` as a lowercase domain without a leading "*." or a trailing
    dot, or a 400. A domain has at least two labels and a last label that
    is not a number, so an IP address is refused."""
    domain = value.strip().lower() if isinstance(value, str) else ''
    if domain.startswith('*.'):
        domain = domain[2:]
    domain = domain.rstrip('.')
    if (len(domain) > DOMAIN_MAX or not domain.isascii()
            or DOMAIN_PATTERN.fullmatch(domain) is None
            or domain.rsplit('.', 1)[1].isdigit()):
        raise ArticleError(400, _l('Enter a domain such as example.com.'))
    return domain


def list_domains():
    return list(db.session.scalars(
        sa.select(CtaDomain).order_by(CtaDomain.domain)))


def add_domain(admin, value):
    """Put `value` on the list and say so in the audit log. A domain that is
    already there is a 409."""
    require_admin(admin)
    domain = clean_domain(value)
    taken = ArticleError(409, _l('That domain is already on the list.'))
    if db.session.get(CtaDomain, domain) is not None:
        raise taken
    row = CtaDomain(domain=domain, added_by_id=admin.id)
    try:
        with db.session.begin_nested():
            db.session.add(row)
    except IntegrityError:
        raise taken from None
    AuditLog.record(admin, 'cta_domain_added', domain=domain)
    db.session.commit()
    return row


def remove_domain(admin, value):
    """Take `value` off the list and say so in the audit log. A domain that
    is not on it is a 404."""
    require_admin(admin)
    row = db.session.get(CtaDomain, value.strip().lower()) \
        if isinstance(value, str) else None
    if row is None:
        raise ArticleError(404, _l('That domain is not on the list.'))
    domain = row.domain
    db.session.delete(row)
    AuditLog.record(admin, 'cta_domain_removed', domain=domain)
    db.session.commit()
    return domain
