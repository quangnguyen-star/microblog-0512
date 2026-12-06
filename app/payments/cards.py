"""Cards on file: the PaymentMethod rows of a user.

A card is added once with its number, which the provider checks and drops;
what is kept is the provider's token and the last four digits. Everything
else (a subscription, a tip, a top-up) names a card by that token, and
`card_for` is how a service finds the user's own card behind it. Like the
rest of the package, nothing here commits.
"""
import sqlalchemy as sa
from app import db
from app.models import PaymentMethod
from app.payments import errors, provider


def add_card(user, number, exp_month, exp_year, cvc):
    """Tokenize the card and keep its token and last four digits for `user`.
    A card the provider refuses (a 400 for a number it does not know or a
    malformed field, a 402 for a declined card) creates nothing."""
    token = provider.tokenize(number, exp_month, exp_year, cvc, user)
    card = PaymentMethod(user_id=user.id, token=token.token,
                         last4=token.last4)
    db.session.add(card)
    db.session.flush()
    return card


def card_for(user, token):
    """The live card of `user` that `token` names. Another user's card, a
    removed card and a token that names nothing are all a 404, so the answer
    does not say whose card a token is. Every service that charges a token a
    client sent must call this first and charge `card.token`:
    `provider.charge` takes any card by its token and never asks whose it is."""
    if not isinstance(token, str) or not token:
        raise errors.card_not_found()
    card = db.session.scalar(sa.select(PaymentMethod).where(
        PaymentMethod.user_id == user.id, PaymentMethod.token == token,
        PaymentMethod.deleted_at.is_(None)))
    if card is None:
        raise errors.card_not_found()
    return card
