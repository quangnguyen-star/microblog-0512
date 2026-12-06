"""Tags of a post: the tagging card fills this in, including the listener that
keeps post_tag in step with the body. create_app imports this module so that
listener attaches."""


def backfill_tags():
    """Tag every post that has no tags yet."""
    raise NotImplementedError
