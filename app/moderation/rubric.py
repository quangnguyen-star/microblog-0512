"""The moderation rubric: one description per criterion, kept in versions."""
import json
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import AuditLog, RubricVersion
from app.moderation import ModerationError
from app.moderation.rules import CRITERIA, DEFAULT_CRITERIA, DESCRIPTION_MAX

MAX_VERSION = 2 ** 31 - 1


def latest_version():
    return db.session.scalar(
        sa.select(RubricVersion).order_by(RubricVersion.id.desc()).limit(1))


def current_rubric():
    """The highest version. The first call on an empty table creates
    version 1 from DEFAULT_CRITERIA.

    Two callers can both find the table empty. The version number is the
    primary key, so the second insert fails: it rolls back and reads the
    version the first one wrote.
    """
    rubric = latest_version()
    if rubric is not None:
        return rubric
    rubric = RubricVersion(id=1, criteria_json=json.dumps(DEFAULT_CRITERIA))
    db.session.add(rubric)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        rubric = latest_version()
        if rubric is None:
            raise
    return rubric


def clean_descriptions(descriptions):
    """The descriptions with every text stripped, or a 400."""
    if not isinstance(descriptions, dict):
        raise ModerationError(
            400, _l('Send the descriptions as a set of criterion names and '
                    'texts.'))
    unknown = [key for key in descriptions if key not in CRITERIA]
    if unknown:
        raise ModerationError(400, _l('Unknown criterion.'))
    cleaned = {}
    for name, text in descriptions.items():
        text = text.strip() if isinstance(text, str) else ''
        if not text:
            raise ModerationError(
                400, _l('The description of a criterion cannot be blank.'))
        if len(text) > DESCRIPTION_MAX:
            raise ModerationError(
                400, _l('A description can have at most %(max)d characters.',
                        max=DESCRIPTION_MAX))
        cleaned[name] = text
    return cleaned


def publish_rubric(admin, descriptions):
    """Merge `descriptions` over the current rubric and publish the result.

    Answers (version, created). Text that changes nothing writes nothing and
    answers the current version with created False; a change creates the next
    version and one audit entry in a single commit.
    """
    if not getattr(admin, 'is_admin', False):
        raise ModerationError(403, _l('Only admins can edit the rubric.'))
    cleaned = clean_descriptions(descriptions)
    current = current_rubric()
    merged = {**current.criteria, **cleaned}
    if merged == current.criteria:
        return current, False
    version = RubricVersion(id=current.id + 1, created_by=admin,
                            criteria_json=json.dumps(merged))
    db.session.add(version)
    AuditLog.record(admin, 'rubric_published', version=version.id)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ModerationError(
            409, _l('The rubric changed while you were editing it. Reload '
                    'the page and try again.')) from None
    return version, True


def rubric_history():
    """Every version, newest first."""
    return db.session.scalars(
        sa.select(RubricVersion).order_by(RubricVersion.id.desc())).all()


def get_version(number):
    if not isinstance(number, int) or not 0 < number <= MAX_VERSION:
        return None
    return db.session.get(RubricVersion, number)
