"""Errors a tool raises.

ToolError messages reach the agent even when internal error details are masked, so they are written
for the LLM: which service, what it said, and what to change where that is knowable. They never
carry URLs, configuration or tokens; those are logged under the reference the message ends with.
"""

import json
from typing import Any

import structlog
from fastmcp.exceptions import ToolError


def with_reference(message: str) -> str:
    """The message plus the tool call's request id, so a person can find the details in the log."""
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    return f"{message} (reference {request_id})" if request_id else message


class BackendError(ToolError):
    """A backend answered with an error status, or could not be reached (status None).

    Tools can inspect `.status`, e.g. to turn a 404 into a "not found" answer instead of an error.
    """

    def __init__(self, backend: str, message: str, *, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.backend = backend
        self.status = status
        self.body = body


def problem_text(body: str) -> str | None:
    """A readable message from a problem+json (or similar) error body; None if it is not one."""
    try:
        problem: Any = json.loads(body)
    except ValueError:
        return None
    if not isinstance(problem, dict):
        return None
    parts = [
        str(problem[key]) for key in ("title", "detail", "message", "error_description") if problem.get(key)
    ]
    errors = problem.get("errors")
    if isinstance(errors, dict):
        for field, messages in errors.items():
            listed = messages if isinstance(messages, list) else [messages]
            parts.append(f"{field}: {' '.join(str(m) for m in listed)}")
    elif isinstance(problem.get("error"), str):
        parts.append(problem["error"])
    return " | ".join(parts) or None
