"""The test-mode payment provider: the payments core card fills in the
bodies."""
from dataclasses import dataclass
from typing import Optional


@dataclass
class CardToken:
    token: str
    last4: str


@dataclass
class ChargeResult:
    status: str
    provider_ref: Optional[str]


def tokenize(number, exp_month, exp_year, cvc, user):
    """Exchange a card for a CardToken. The number is never stored."""
    raise NotImplementedError


def charge(token, cents, idem_key, kind):
    """Charge `cents` to `token`; `kind` is initial, renewal or change. A
    repeated `idem_key` returns the first ChargeResult."""
    raise NotImplementedError


def refund(provider_ref, cents, idem_key):
    """Give `cents` of the charge `provider_ref` back."""
    raise NotImplementedError


def payout(user, cents, idem_key):
    """Pay `cents` out to `user`."""
    raise NotImplementedError
