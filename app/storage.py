"""Stored files and their signed links: the platform runtime card fills in
the bodies."""


def put(kind, owner_id, filename, content_type, data):
    """Keep `data` for `owner_id` and return the StoredFile row."""
    raise NotImplementedError


def get(id):
    """The StoredFile with `id`, or None."""
    raise NotImplementedError


def delete(id):
    """Delete the StoredFile with `id`."""
    raise NotImplementedError


def signed_token(file_id, user_id, ttl=86400):
    """A token that lets `user_id` read the file for `ttl` seconds."""
    raise NotImplementedError


def read_token(token):
    """The (file_id, user_id) a valid token names, or None when it is
    unreadable or expired."""
    raise NotImplementedError
