"""The weekly digest job: the digest card fills this in."""


def digest_tick(now=None):
    """Send the digests that are due. Returns a dict of counts or None."""
    raise NotImplementedError
