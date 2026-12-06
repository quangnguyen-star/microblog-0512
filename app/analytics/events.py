"""Raw analytics events: the analytics events card fills this in."""

EVENT_KINDS = ('post_view', 'profile_visit', 'follow', 'unfollow', 'like',
               'reply', 'repost', 'link_click', 'tip', 'subscriber_new')


def record_event(kind, creator_id, post_id=None, actor_id=None,
                 occurred_at=None):
    """Note that `kind`, one of EVENT_KINDS, happened to `creator_id`'s
    account or to their post `post_id`, done by `actor_id` at `occurred_at`
    (now when None). It does nothing until the analytics events card gives it
    a body, so callers can already call it."""
    return None
