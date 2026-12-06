"""Who may use the creator and brand features.

A creator is a user who turned on Creator mode and accepted its terms
(user.is_creator); an approved brand is a user an admin approved
(user.brand_status == 'approved'). creator_required and brand_required guard a
web view and an API view alike: on the API blueprint they ask for the bearer
token first, anywhere else for the signed-in session, and a user who lacks the
role gets the 403 page or the JSON 403.
"""
from functools import wraps
from flask import abort, request
from flask_login import current_user, login_required


def is_creator(user):
    """True when `user` is signed in and has Creator mode on."""
    return bool(getattr(user, 'is_authenticated', False)
                and user.is_creator)


def is_approved_brand(user):
    """True when `user` is signed in and an admin approved their brand."""
    return bool(getattr(user, 'is_authenticated', False)
                and user.brand_status == 'approved')


def acting_user():
    """The user a request acts as: the token's user on the API, else the
    session's."""
    if request.blueprint == 'api':
        from app.api.auth import token_auth
        return token_auth.current_user()
    return current_user


def role_required(has_role):
    """A decorator that lets a view run only for a user `has_role` accepts.

    The API authentication is imported when a request needs it, because the
    API package imports its views, and a view may import this module.
    """
    def decorator(view):
        @wraps(view)
        def checked(*args, **kwargs):
            if not has_role(acting_user()):
                abort(403)
            return view(*args, **kwargs)

        @wraps(view)
        def wrapped(*args, **kwargs):
            if request.blueprint == 'api':
                from app.api.auth import token_auth
                return token_auth.login_required(checked)(*args, **kwargs)
            return login_required(checked)(*args, **kwargs)
        return wrapped
    return decorator


creator_required = role_required(is_creator)
brand_required = role_required(is_approved_brand)
