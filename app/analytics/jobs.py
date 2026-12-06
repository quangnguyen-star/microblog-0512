"""The analytics purge job: the analytics events card fills this in."""


def purge_job(now=None):
    """Delete raw events older than 90 days. Returns a dict of counts."""
    raise NotImplementedError
