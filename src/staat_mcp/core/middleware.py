"""MCP middleware: who called which tool, how long it took, and how it ended.

Binds request_id, tool and user into structlog's context variables for the duration of the call,
so every log line underneath (backend calls, token requests, SSE events) carries them.
"""

import json
import time
import uuid
from typing import Any

import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from ..logs import truncate
from ..settings import Settings
from .auth import current_user

log = structlog.get_logger("staat_mcp.tools")


def _dump(value: Any, limit: int) -> str:
    try:
        text = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(value)
    return truncate(text, limit)


class RequestContextMiddleware(Middleware):
    def __init__(self, settings: Settings):
        self._logging = settings.logging

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        tool = context.message.name
        user = current_user()
        with structlog.contextvars.bound_contextvars(
            request_id=uuid.uuid4().hex[:12], tool=tool, user=user.id
        ):
            extra = {"oid": user.oid}
            if self._logging.payloads:
                extra["args"] = _dump(context.message.arguments, self._logging.max_body_chars)
            log.info("tool call", **extra)

            started = time.perf_counter()
            try:
                result = await call_next(context)
            except Exception as exc:
                # A ToolError is an expected, explained failure: its message is the whole story.
                # Anything else is a bug; show the traceback when debugging.
                log.error(
                    "tool failed",
                    ms=round((time.perf_counter() - started) * 1000),
                    error=str(exc),
                    error_type=type(exc).__name__,
                    exc_info=exc if self._logging.debug and not isinstance(exc, ToolError) else None,
                )
                raise

            extra = {}
            if self._logging.payloads:
                structured = getattr(result, "structured_content", None)
                extra["result"] = _dump(
                    structured if structured is not None else str(result), self._logging.max_body_chars
                )
            log.info("tool ok", ms=round((time.perf_counter() - started) * 1000), **extra)
            return result
