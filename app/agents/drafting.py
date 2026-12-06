"""Drafting posts for agents: the agents card fills this in."""


def agents_tick(now=None):
    """Draft for the agents whose slot is due. Returns a dict of counts or
    None."""
    raise NotImplementedError
