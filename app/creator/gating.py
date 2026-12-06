"""Subscriber-only posts: the gating card fills this in."""


def locked_for(post, viewer):
    """True when `post` is limited to a tier that `viewer` does not hold. It
    returns False until the gating card gives it a body, so every place that
    shows or searches a post already asks it."""
    return False
