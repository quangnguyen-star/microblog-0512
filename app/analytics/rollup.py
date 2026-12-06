"""Daily rollups recomputed from raw events: the analytics events card fills
this in."""


def rollup_job(now=None):
    """Recompute the rollups of every dirty creator and day. Returns a dict of
    counts."""
    raise NotImplementedError
