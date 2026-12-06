"""What a user does that says what they like, for the For you ranking."""

SIGNAL_KINDS = ('follow_author', 'like', 'bookmark', 'show_less',
                'follow_tag')


def record_signal(user_id, kind, *, post=None, author_id=None, tag_ids=()):
    """Note that `user_id` did `kind`, one of SIGNAL_KINDS, to `post` or its
    author or the tags with `tag_ids`. It does nothing until the ranking card
    gives it a body, so callers can already call it."""
    return None
