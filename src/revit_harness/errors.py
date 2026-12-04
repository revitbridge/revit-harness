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


def revit_unreachable(exc: BaseException | None = None, **extra) -> ApiError:
    message = (str(exc) or type(exc).__name__) if exc is not None else "Revit add-in not reachable"
    return ApiError(503, "revit_unreachable", message, **extra)


def turn_in_progress() -> ApiError:
    return ApiError(409, "turn_in_progress", "Another turn is still running in this session.")
