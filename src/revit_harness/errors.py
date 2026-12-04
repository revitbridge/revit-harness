"""Structured harness errors."""


class ApiError(Exception):
    """An error with a status, stable code and optional structured details."""

    def __init__(self, status: int, error: str, message: str | None = None, **extra):
        super().__init__(message or error)
        self.status = status
        self.payload: dict = {"error": error}
        if message is not None:
            self.payload["message"] = message
        self.payload.update(extra)
