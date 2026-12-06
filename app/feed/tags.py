"""Tags of a post: the tagging card fills this in. create_app imports this
module so that the listener below is attached, and the tagging card gives
sync_post_tags its body."""
from app import db


def sync_post_tags(session, flush_context, instances):
    """Keep post_tag in step with the body of every post a flush adds or
    changes. It does nothing until the tagging card gives it a body."""
    return None


db.event.listen(db.session, 'before_flush', sync_post_tags)


def backfill_tags():
    """Tag every post that has no tags yet."""
    raise NotImplementedError
