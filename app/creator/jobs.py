"""The subscription renewal job: the subscriptions card fills this in."""


def renewals_job(now=None):
    """Charge each due period once and move failed ones to past_due or
    cancelled. Returns a dict of counts."""
    raise NotImplementedError
