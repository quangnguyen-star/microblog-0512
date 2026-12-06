"""Files the app keeps for a user, such as a finished export, and the signed
links that let one user read one of them.

The bytes live in the `stored_file` table as a LargeBinary, like the image of
a direct message. `put` and `delete` stage their change in the session and
the caller commits it, in the same transaction as the row that points at the
file, so a failure leaves neither a file nobody points at nor a pointer to a
file that is gone.
"""
import math
import time
from flask import current_app
from itsdangerous import BadData, URLSafeSerializer
import sqlalchemy as sa
from app import db
from app.models import StoredFile

# Ids beyond the database integer range cannot match a row, and sqlite raises
# on them instead of answering with no rows.
MAX_ID = 2 ** 63 - 1
KIND_MAX = 32
FILENAME_MAX = 255
CONTENT_TYPE_MAX = 100
TOKEN_MAX = 512
TOKEN_SALT = 'stored-file'


def valid_id(value):
    """True for an id a row can have: an integer from 1 to MAX_ID. A bool, 0,
    a negative number, a string and a number beyond the range name no row."""
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= MAX_ID)


def check_text(value, name, limit):
    """`value` when it is 1 to `limit` characters of text with no control
    character (a filename ends up in a response header, and Postgres cannot
    store a NUL). Raises ValueError otherwise."""
    if (not isinstance(value, str) or not value or len(value) > limit
            or any(char < ' ' or char == '\x7f' for char in value)):
        raise ValueError(
            '%s is 1 to %d characters of text without control characters'
            % (name, limit))
    return value


def put(kind, owner_id, filename, content_type, data):
    """Keep `data` for the user `owner_id` and return the StoredFile row,
    flushed so that it has its id. The caller commits. `kind` says what the
    file is (`export`), `data` is bytes. Raises ValueError for an argument no
    row can hold."""
    check_text(kind, 'kind', KIND_MAX)
    check_text(filename, 'filename', FILENAME_MAX)
    check_text(content_type, 'content_type', CONTENT_TYPE_MAX)
    if '/' not in content_type:
        raise ValueError('content_type is a media type such as text/csv')
    if not valid_id(owner_id):
        raise ValueError('owner_id is the id of a user')
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError('data is bytes')
    data = bytes(data)
    stored = StoredFile(
        kind=kind, owner_id=owner_id, filename=filename,
        content_type=content_type, size=len(data), data=data)
    db.session.add(stored)
    db.session.flush()
    return stored


def get(id):
    """The StoredFile with `id`, or None when there is none, which includes
    an `id` that no row can have."""
    if not valid_id(id):
        return None
    return db.session.get(StoredFile, id)


def delete(id):
    """Delete the StoredFile with `id` and return True, or return False when
    there was none. The caller commits."""
    if not valid_id(id):
        return False
    result = db.session.execute(
        sa.delete(StoredFile).where(StoredFile.id == id))
    return result.rowcount == 1


def serializer():
    return URLSafeSerializer(
        current_app.config['SECRET_KEY'], salt=TOKEN_SALT)


def signed_token(file_id, user_id, ttl=86400):
    """A token that lets `user_id` read the file `file_id` for `ttl` seconds
    (a day by default). It is signed with SECRET_KEY and carries its own
    expiry, so nothing is stored for it, and it does not say whether the file
    still exists: `get` does. The expiry is kept in whole seconds, rounded up,
    so a token is good for `ttl` seconds and never for less. Raises ValueError
    for an id no row can have or a `ttl` below one second."""
    if not valid_id(file_id) or not valid_id(user_id):
        raise ValueError('file_id and user_id are ids')
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 1:
        raise ValueError('ttl is a number of seconds, at least 1')
    expires_at = math.ceil(time.time() + ttl)
    return serializer().dumps([file_id, user_id, expires_at])


def read_token(token, user_id):
    """The (file_id, user_id) a valid token names, or None when it is
    unreadable, signed with another key, expired, or made for a user other
    than `user_id`. `user_id` is the signed-in user and is required: a
    `user_id` that is not an id (None for a visitor who is not signed in, 0,
    a bool) matches no token. Never raises on a bad token, whatever it is."""
    if not valid_id(user_id):
        return None
    if not isinstance(token, str) or not 0 < len(token) <= TOKEN_MAX:
        return None
    try:
        payload = serializer().loads(token)
    except BadData:
        return None
    if not isinstance(payload, list) or len(payload) != 3:
        return None
    file_id, owner_id, expires_at = payload
    if (not valid_id(file_id) or not valid_id(owner_id)
            or not isinstance(expires_at, int) or isinstance(expires_at, bool)
            or time.time() >= expires_at):
        return None
    if owner_id != user_id:
        return None
    return file_id, owner_id
