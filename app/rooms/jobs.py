"""The audio room job: the rooms core card fills this in."""


def rooms_tick(now=None):
    """Cancel scheduled rooms 30 minutes late and end live rooms with no host
    or co-host for 5 minutes. Returns a dict of counts."""
    raise NotImplementedError
