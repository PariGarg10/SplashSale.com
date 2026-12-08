"""Business errors. Each one maps to a fixed HTTP status and a stable error code."""


class AppError(Exception):
    status = 400
    code = "BAD_REQUEST"
    store = True          # saved against the idempotency key; False = a retry runs again
    retry_after_s = 0     # > 0 adds a Retry-After header

    def __init__(self, message: str = "", **details):
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details = details

    def body(self) -> dict:
        return {"error": self.code, "message": self.message, **self.details}


class InvalidRequest(AppError):
    status, code = 422, "INVALID_REQUEST"


class NotFound(AppError):
    status, code = 404, "NOT_FOUND"


class OutOfStock(AppError):
    status, code = 409, "OUT_OF_STOCK"


class ReservationExpired(AppError):
    status, code = 410, "RESERVATION_EXPIRED"


class ReservationUnavailable(AppError):
    status, code = 409, "RESERVATION_ALREADY_USED"


class IdempotencyKeyReused(AppError):
    status, code = 422, "IDEMPOTENCY_KEY_REUSED"


class MissingIdempotencyKey(AppError):
    status, code = 400, "IDEMPOTENCY_KEY_REQUIRED"


class RequestInProgress(AppError):
    status, code = 409, "REQUEST_IN_PROGRESS"


class Busy(AppError):
    """We lost the race for stock on every try, but stock still exists. Not saved against
    the key, so retrying with the same key runs the request again."""
    status, code = 503, "BUSY"
    store = False
    retry_after_s = 1
