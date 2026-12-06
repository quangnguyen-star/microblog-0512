import sqlalchemy as sa
from flask import g, request
from flask_httpauth import HTTPBasicAuth, HTTPTokenAuth
from app import db
from app.models import User
from app.api.errors import error_response

basic_auth = HTTPBasicAuth()
token_auth = HTTPTokenAuth()


@basic_auth.verify_password
def verify_password(username, password):
    user = db.session.scalar(sa.select(User).where(User.username == username))
    if user and user.check_password(password):
        return user


@basic_auth.error_handler
def basic_auth_error(status):
    return error_response(status)


def token_user(token):
    """The user of a bearer token, as User.check_token answers, looked up once
    per request: the bot guard asks about the token of every write before
    token_auth does, and the two share this answer. It is kept on `g` beside
    the request it was read for, because a test client that runs inside an
    app context shares one `g` between its requests, and a token revoked
    between two of them must not still be good."""
    current = request._get_current_object()
    cached = g.get('token_users')
    if cached is None or cached[0] is not current:
        cached = g.token_users = (current, {})
    users = cached[1]
    if token not in users:
        users[token] = User.check_token(token)
    return users[token]


@token_auth.verify_token
def verify_token(token):
    return token_user(token) if token else None


@token_auth.error_handler
def token_auth_error(status):
    return error_response(status)
