"""Publishing and scheduling articles: the articles card fills this in."""


def articles_job(now=None):
    """Publish the scheduled articles that are due. Returns a dict of counts
    or None."""
    raise NotImplementedError
