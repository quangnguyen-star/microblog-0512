"""Payment error codes and messages.

Every message is lazy: the payment and ledger services run without a request
(jobs, tests), so a message is only turned into a string inside one, by the
API error handler. Nothing here puts a card number, a token or a name in a
message. `code` is the short machine-readable reason a Payment row keeps in
its `error` column, which is a plain string and never a lazy one.
"""
from flask_babel import lazy_gettext as _l
from app.payments import PaymentError

CARD_DECLINED = 'card_declined'
CARD_REMOVED = 'card_removed'


def declined():
    return PaymentError(402, _l('Your card was declined.'))


def unknown_card_number():
    return PaymentError(400, _l(
        'That card number is not accepted. Use one of the test cards.'))


def bad_card_number():
    return PaymentError(400, _l('Enter a valid card number.'))


def bad_expiry():
    return PaymentError(400, _l('Enter a valid expiry date.'))


def expired_card():
    return PaymentError(400, _l('That card has expired.'))


def bad_cvc():
    return PaymentError(400, _l('Enter the 3 or 4 digit security code.'))


def card_not_found():
    return PaymentError(404, _l('Card not found.'))


def payment_not_found():
    return PaymentError(404, _l('Payment not found.'))


def refund_too_large():
    return PaymentError(409, _l('That is more than was charged.'))


def key_in_use():
    return PaymentError(409, _l(
        'That request key was already used for something else.'))


def insufficient_funds():
    return PaymentError(409, _l('There is not enough money in that account.'))
