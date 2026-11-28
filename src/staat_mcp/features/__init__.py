"""Feature areas: tools written in Python, one module per business domain, each with its own
FastMCP server called `mcp`. (Tools that are one backend call can be catalog records instead.)

The server's name is the feature's name everywhere: the agent sees its tools as <name>_<function>
(orders_get, orders_search) and config.yaml switches it on under `features: <name>`.
Name features and tools after what they do for the user, never after how they are served.

    orders       reference sample for REST tools (mock backend, not a real service), on locally
    assistant    reference sample for SSE tools, off: the catalog serves assistant_ask/assistant_chat
    diagnostics  troubleshooting tools, off except in config.local.yaml

To add a feature:
  1. copy _template.py to <domain>.py and write its tools,
  2. import it below and add `<domain>.mcp` to FEATURES,
  3. add `<domain>: true` under `features:` in config.yaml, and its backend under `backends:` with
     the paths of the endpoints its tools name under `endpoints:`.
Authentication, middleware, logging and error handling of the main server apply to it automatically.
"""

import structlog
from fastmcp import FastMCP

from ..settings import Settings
from . import assistant, diagnostics, orders

log = structlog.get_logger(__name__)

FEATURES: list[FastMCP] = [
    orders.mcp,
    assistant.mcp,
    diagnostics.mcp,
]


def mount_features(server: FastMCP, settings: Settings) -> list[FastMCP]:
    """Mount the features switched on in the configuration; returns them."""
    available = {feature.name: feature for feature in FEATURES}
    if unknown := sorted(set(settings.features) - set(available)):
        raise ValueError(f"features: unknown {unknown}; available: {sorted(available)}")

    mounted = []
    for name, feature in available.items():
        if name not in settings.features:
            log.warning(f"feature {name} is off: add `{name}: true` under features: in config.yaml")
            continue
        if not settings.features[name]:
            log.info(f"feature {name} is off")
            continue
        # Error masking is decided per server and the feature servers exist before the settings are
        # read, so they take the main server's: a feature must not leak what the main server hides.
        feature._mask_error_details = server._mask_error_details
        server.mount(feature, namespace=name)
        mounted.append(feature)
    return mounted


def describe(intro: str | None, features: list[FastMCP]) -> str:
    """The server instructions the agent reads: the configured intro, then one line per feature.

    Needed because FastMCP does not pass a mounted server's own instructions on to the client.
    """
    lines = [intro] if intro else []
    lines += [
        f"{feature.name}_* tools: {feature.instructions}" for feature in features if feature.instructions
    ]
    return "\n".join(lines)
