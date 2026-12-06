"""The offer expiry job: the offers card fills this in."""


def sponsor_offers_job(now=None):
    """Expire sent offers after 72 hours. Returns a dict of counts."""
    raise NotImplementedError
