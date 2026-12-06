"""The analytics jobs: the analytics events card fills this in."""


def analytics_rollup(now=None):
    """Recompute the rollups of every dirty creator and day. Returns a dict of
    counts."""
    raise NotImplementedError


def analytics_purge(now=None):
    """Delete raw events older than 90 days. Returns a dict of counts."""
    raise NotImplementedError
