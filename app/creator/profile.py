"""Creator mode and its terms.

A user turns Creator mode on (user.is_creator) only after accepting the
terms, which is recorded once in user.creator_terms_at and kept when the mode
is turned off, so turning it back on needs no second acceptance. Turning it
off leaves the tiers and subscriptions as they are.

Messages use lazy_gettext, because service code runs without a request, so
str() them only inside one.
"""
from flask_babel import lazy_gettext as _l
from app import db
from app.creator import CreatorError
from app.moderation import utcnow


def profile_of(user):
    """What a user's Creator mode is: {'is_creator': bool, 'terms_at': the
    moment the terms were accepted, or None}."""
    return {'is_creator': user.is_creator, 'terms_at': user.creator_terms_at}


def flag(value, what):
    """`value`, which must be True, False or None; anything else is a 400, so
    the text "false" never turns the mode on."""
    if value is not None and not isinstance(value, bool):
        raise CreatorError(400, _l('%(what)s must be true or false.',
                                   what=what))
    return value


def update_profile(user, is_creator=None, accept_terms=None):
    """Turn Creator mode on or off (`is_creator`; None leaves it) and record
    the acceptance of the terms (`accept_terms` true). Turning it on while the
    terms were never accepted, in this call or before, is a 400 and changes
    nothing."""
    is_creator = flag(is_creator, 'is_creator')
    accept_terms = flag(accept_terms, 'accept_terms')
    if is_creator is None and accept_terms is None:
        raise CreatorError(
            400, _l('Say what to change: is_creator or accept_terms.'))
    accepted = user.creator_terms_at is not None or bool(accept_terms)
    if is_creator and not accepted:
        raise CreatorError(
            400, _l('Accept the creator terms to turn on Creator mode.'))
    if accept_terms and user.creator_terms_at is None:
        user.creator_terms_at = utcnow()
    if is_creator is not None:
        user.is_creator = is_creator
    db.session.commit()
    return profile_of(user)
