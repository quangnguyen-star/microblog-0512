"""The double-entry ledger: the payments core card fills in the bodies."""


def post(group_key, rows):
    """Write the `rows` of one money event, which sum to zero, under
    `group_key`. Posting the same group again writes nothing. A row is a dict
    with account, user_id (or None), type, amount_cents, idem_key,
    provider_ref and related_id."""
    raise NotImplementedError
