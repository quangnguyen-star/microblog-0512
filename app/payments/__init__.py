from app.services import RetryableError


class PaymentError(RetryableError):
    """The error the payment and ledger services raise."""
