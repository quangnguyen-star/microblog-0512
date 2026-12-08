"""Mint a QA session for the microblog the way its own sign-in leaves one.

Finds or creates the QA user, then prints the value of the app's `session` cookie for them: the
signed Flask session that Flask-Login reads (`_user_id`), made by the app's own session
serializer and SECRET_KEY. Nothing is sent over HTTP and no credential is involved.

Usage, from the app root with the app's env (bin/qa-login feeds it to the running container):
    python - <qa-login-email> [role] < bin/qa-mint.py

Only a qa+* address is accepted. The user gets a password hash that no credential can match,
so nobody can sign in to it. The username is the email itself, which puts the email on the
user's own /edit_profile page: that is what QA_SESSION_CHECK in fleet.conf looks for. The role "admin"
makes the user an admin through the model (User.is_admin), the roles "moderator" and "mod2" make
the user a moderator (User.is_moderator), and the role "creator" turns Creator mode on, with the terms
accepted, through the app's own profile service (app.creator.profile.update_profile). Every other role
name that QA gives out (reporter, authrev, authrem, authout, blocked, notified, and the dm* roles of the
direct message scenarios) is a normal user
of its own: a signed-in scenario that needs a profile, an inbox or a Messages page that no other scenario
writes to takes one of them. bin/qa-seed.py makes the same
users, from the same address, and the rows each of them starts from. The role "user" (or none) leaves
the user as it is.

Stdout is the cookie value and nothing else; everything else goes to stderr.
"""
import re
import sys

import sqlalchemy as sa
from flask_migrate import upgrade

from app import create_app, db
from app.models import User

QA_EMAIL = re.compile(r'^qa\+[^@\s]+@[^@\s]+$', re.IGNORECASE)
UNUSABLE_PASSWORD_HASH = '!'
DIRECT_MESSAGE_ROLES = ('dmstart', 'dmlen', 'dmlist', 'dmread', 'dmseen', 'dmdel', 'dmblock', 'dmunblock',
                        'dmrate', 'dmpriv', 'dmclear', 'dmreport', 'dmimg')
AI_FEED_ROLES = ('aftagf', 'afmute', 'afy', 'afcw', 'aftr', 'aflang', 'afpr',
                  'afdg', 'afart', 'afcp', 'afsc', 'afag', 'afsh')
PLAIN_ROLES = (('reporter', 'authrev', 'authrem', 'authout', 'blocked', 'notified')
               + DIRECT_MESSAGE_ROLES + AI_FEED_ROLES)
BOT_ROLES = ('afbot',)
MODERATOR_ROLES = ('moderator', 'mod2')
ROLES = ('', 'user', 'admin', 'creator') + MODERATOR_ROLES + PLAIN_ROLES + BOT_ROLES


def fail(message):
    sys.stderr.write(f'qa-mint: {message}\n')
    sys.exit(1)


def find_or_create_user(email):
    user = db.session.scalar(
        sa.select(User).where(sa.func.lower(User.email) == email.lower()))
    if user is not None:
        return user
    if len(email) > User.__table__.c.username.type.length:
        fail('the email is too long to be the QA username')
    user = User(username=email, email=email,
                password_hash=UNUSABLE_PASSWORD_HASH)
    db.session.add(user)
    db.session.commit()
    return user


def grant_role(user, role):
    """Give the user the role through the app's own model; the plain roles need nothing."""
    if role == 'admin':
        if not hasattr(User, 'is_admin'):
            fail('the app has no admin role in this tree')
        if not user.is_admin:
            user.is_admin = True
            db.session.commit()
    elif role in MODERATOR_ROLES:
        if not hasattr(User, 'is_moderator'):
            fail('the app has no moderator role in this tree')
        if not user.is_moderator:
            user.is_moderator = True
            db.session.commit()
    elif role in BOT_ROLES:
        if not hasattr(User, 'is_bot'):
            fail('the app has no creator agents in this tree')
        if not user.is_bot:
            user.is_bot = True
            db.session.commit()
    elif role == 'creator':
        try:
            from app.creator import profile
        except ImportError:
            fail('the app has no Creator mode in this tree')
        if not user.is_creator:
            profile.update_profile(user, is_creator=True, accept_terms=True)


def main(args):
    email = args[0] if args else ''
    role = args[1].strip() if len(args) > 1 else ''
    if not QA_EMAIL.match(email):
        fail('the email must be a qa+* address')
    if role not in ROLES:
        fail('the role must be empty, user, admin, creator, a moderator role or a plain persona role')

    app = create_app()
    serializer = app.session_interface.get_signing_serializer(app)
    if serializer is None:
        fail('the app has no SECRET_KEY to sign a session with')

    with app.app_context():
        # A fresh QA database has no schema yet; this is a no-op when the app has already migrated it.
        upgrade()
        user = find_or_create_user(email)
        grant_role(user, role)
        value = serializer.dumps({'_user_id': user.get_id(), '_fresh': True})
    sys.stdout.write(value + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
