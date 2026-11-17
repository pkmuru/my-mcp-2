"""Logging: structlog in front of the standard library, so one format covers everything.

Our own code logs with `structlog.get_logger()`; FastMCP, uvicorn, MSAL and httpx2 log through the
standard library. Both end up in the same handler and renderer:

    console  coloured key=value lines for people (default)
    json     one JSON object per line for log collectors

Every line written while a tool call runs carries that call's request_id, tool and user (bound by
core.middleware), so `grep <request_id>` shows one call end to end, backend traffic included.
"""

import logging
import sys

import structlog

from .settings import LoggingSettings

# Third-party loggers: quiet unless we are debugging. logging.levels in YAML overrides any of these.
_LIBRARY_LEVELS = {
    "httpx2": ("WARNING", "DEBUG"),
    "httpcore": ("WARNING", "INFO"),
    "httpcore2": ("WARNING", "INFO"),
    "msal": ("WARNING", "DEBUG"),
    "urllib3": ("WARNING", "INFO"),
    "fastmcp": ("INFO", "DEBUG"),
    "mcp": ("WARNING", "INFO"),
    "sse_starlette": ("WARNING", "INFO"),
    "docket": ("WARNING", "INFO"),
    "uvicorn": ("INFO", "INFO"),
    "uvicorn.access": ("WARNING", "INFO"),
    "uvicorn.error": ("INFO", "INFO"),
}


def _drop_keys(*keys: str) -> structlog.types.Processor:
    def drop(_: object, __: str, event_dict: structlog.types.EventDict) -> structlog.types.EventDict:
        for key in keys:
            event_dict.pop(key, None)
        return event_dict

    return drop


def setup_logging(cfg: LoggingSettings) -> None:
    shared: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.ExtraAdder(),
        _drop_keys("color_message"),  # uvicorn's ANSI-coloured copy of the message
        structlog.processors.TimeStamper(fmt="iso" if cfg.format == "json" else "%H:%M:%S.%f", utc=False),
        structlog.processors.StackInfoRenderer(),
    ]
    if cfg.format == "json":
        final: list[structlog.types.Processor] = [
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ]
    else:
        final = [
            structlog.dev.ConsoleRenderer(
                colors=sys.stderr.isatty(),
                sort_keys=False,
                # Plain tracebacks: the default Rich formatter prints local variables, which can hold
                # secrets (MSAL's client_credential, tokens) and would put them in the log.
                exception_formatter=structlog.dev.plain_traceback,
            )
        ]

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, *final],
        )
    )

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(cfg.level)

    for name, (normal, debug) in _LIBRARY_LEVELS.items():
        logger = logging.getLogger(name)
        # FastMCP and uvicorn install their own handlers; route them through ours instead.
        logger.handlers = []
        logger.propagate = True
        logger.setLevel(debug if cfg.debug else normal)
    for name, level in cfg.levels.items():
        logging.getLogger(name).setLevel(level.upper())

    logging.captureWarnings(True)


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… <{len(text) - limit} more chars>"
