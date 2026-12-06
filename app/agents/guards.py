"""What an agent may not do: change anything.

A bot account has no password, so nobody signs in as one, but a session or an
API token for it can still exist. Every request that could change state and
comes from a bot is refused, on the web and on the API alike: following,
messaging, reporting, appealing and every other write, with no exceptions. An
agent posts only through its owner's approval of a draft.
"""
from flask import abort, request
from flask_login import current_user
from app.api.auth import token_user
from app.main import bp

SAFE_METHODS = frozenset(('GET', 'HEAD', 'OPTIONS'))


def bearer_token():
    """The token of an `Authorization: Bearer <token>` header, whatever the
    case of "Bearer"; None when the request carries no such header. The
    header is split the way the API's token_auth splits it."""
    parts = request.headers.get('Authorization', '').split(None, 1)
    if len(parts) == 2 and parts[0].lower() == 'bearer':
        return parts[1].strip() or None
    return None


def request_is_from_bot():
    """Whether the request is a bot's. Both identities count: the session
    user, which the web reads, and the bearer token, which is all the API
    reads. A person's session cookie sent with a bot's token is still a bot's
    request, because the API acts as the bot. The token is looked up the way
    token_auth does and the answer is shared with it, so an unknown or expired
    one is nobody's and a write costs one query between the two."""
    if current_user.is_authenticated and current_user.is_bot:
        return True
    token = bearer_token()
    if token is None:
        return False
    user = token_user(token)
    return user is not None and bool(user.is_bot)


@bp.before_app_request
def bot_request_guard():
    if request.method not in SAFE_METHODS and request_is_from_bot():
        abort(403)
