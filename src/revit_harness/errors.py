"""Structured harness errors."""


# Built-in service refusal and failure codes. An embedding port's ApiError or
# an owner's approval prompt can supply an additional domain-specific code.
TURN_ERROR_CODES = frozenset({
    "approval_misconfigured", "approvals_off", "auto_budget", "card_changed", "client_cannot_ask", "client_did_not_show",
    "declined", "document_changed", "excluded_tool", "execution_failed", "form_changed", "grant_budget", "images_disabled",
    "invalid_answers", "invalid_args", "invalid_arguments", "invalid_choice", "invalid_message", "invalid_session",
    "invalid_spec", "invalid_tool_name", "lean_needs_person", "lean_unsupported", "model_call_budget",
    "no_open_form", "no_vision_model", "not_ready", "planner_output_cut", "prompt_too_long", "prompt_unsafe", "revit_unreachable",
    "selection_changed", "selection_target", "sessions_full", "snapshot_failed", "turn_error",
    "turn_in_progress", "turn_interrupted", "unknown_element", "unknown_profile", "unknown_session",
    "unknown_tool",
    # Delegate planning failures also carry the caller's next step in the MCP result.
    "coder_not_configured", "empty_reply", "model_calls", "model_not_configured", "provider_error", "turn_budget",
    # Written code: refusals of the duplicate guard and the checks before a code card.
    "blocked_code", "code_too_long", "compile_failed", "duplicate_code", "scene_literal", "invalid_tool", "name_taken", "helper_name_taken",
    "not_compiled", "secret_in_code", "similar_tools", "unsupported_addin", "write_code_off",
})


class ApiError(Exception):
    """An error with a status, stable code and optional structured details."""

    def __init__(self, status: int, error: str, message: str | None = None, **extra):
        super().__init__(message or error)
        self.status = status
        self.payload: dict = {"error": error}
        if message is not None:
            self.payload["message"] = message
        self.payload.update(extra)


class FieldError(ValueError):
    """Task book 30 L2: a refusal about one rows_from field (map, set, where, cross, join, table.path or rows_from)."""
    def __init__(self, message, field, **details):
        super().__init__(message)
        self.field = field
        self.details = details


class ProjectCheckError(ApiError):
    """A card's project verification failed before execution."""

    FINGERPRINT = "Could not verify the project's fingerprint."
    PROJECT_CHANGED = "The active project changed. Request a new card."
    DOCUMENT_CHANGED = "The active document changed during the batch."
    BETWEEN_WRITES = "The project changed or could not be verified between writes."


def revit_unreachable(exc: BaseException | None = None, **extra) -> ApiError:
    message = (str(exc) or type(exc).__name__) if exc is not None else "Revit add-in not reachable"
    return ApiError(503, "revit_unreachable", message, **extra)


def turn_in_progress() -> ApiError:
    return ApiError(409, "turn_in_progress", "Another turn is still running in this session.")
