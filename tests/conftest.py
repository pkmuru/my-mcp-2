"""Shared fixtures. No network and no Entra ID: backends are served in-process.

- `mock_backend_app`: dev/mock_backend.py (the same stand-in used for manual runs), reached through
  httpx2.ASGITransport, so tool tests exercise real HTTP semantics including SSE.
- `make_settings`: a Settings with test defaults. Of config.yaml it only takes the backends' endpoint
  paths, so the tools are tested against exactly the paths the committed configuration names.
- `FakeTokens`: records token requests and hands out recognisable fake tokens.
"""

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml
from fastmcp import FastMCP

from staat_mcp.app import build_server
from staat_mcp.core.auth import TokenBroker
from staat_mcp.core.runtime import runtime
from staat_mcp.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def _load_mock_backend() -> Any:
    spec = importlib.util.spec_from_file_location("mock_backend", ROOT / "dev" / "mock_backend.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["mock_backend"] = module
    spec.loader.exec_module(module)
    module.DELAY = 0  # pyright: ignore[reportAttributeAccessIssue]  # no pauses in the SSE stream
    return module


mock_backend = _load_mock_backend()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's STAAT_MCP__* variables must not leak into tests."""
    import os

    for name in list(os.environ):
        if name.startswith("STAAT_MCP"):
            monkeypatch.delenv(name)


def _shipped_endpoints(name: str) -> dict[str, str]:
    """backends.<name>.endpoints of the committed config.yaml (not config.local.yaml)."""
    shipped = yaml.safe_load((ROOT / "config.yaml").read_text())
    return shipped["backends"][name]["endpoints"]


def settings_for(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "auth": {"enabled": False},
        "logging": {"level": "DEBUG", "payloads": True},
        "features": {
            "orders": True,
            "assistant": True,
            "contacts": True,
            "insights": True,
            "diagnostics": True,
        },
        "backends": {
            name: {"base_url": "http://mock", "auth": "none", "endpoints": _shipped_endpoints(name)}
            for name in ("orders", "assistant", "contacts", "insights")
        },
    }
    for key, value in overrides.items():
        data[key] = value if not isinstance(value, dict) else {**data.get(key, {}), **value}
    return Settings(**data)


@pytest.fixture
def make_settings() -> Callable[..., Settings]:
    return settings_for


class FakeTokens(TokenBroker):
    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.calls: list[tuple[str, list[str], str | None]] = []

    async def on_behalf_of(self, scopes: list[str], user_assertion: str) -> str:
        self.calls.append(("obo", scopes, user_assertion))
        return f"obo-token-for-{'+'.join(scopes)}"

    async def for_app(self, scopes: list[str]) -> str:
        self.calls.append(("app", scopes, None))
        return f"app-token-for-{'+'.join(scopes)}"


@pytest.fixture
def server() -> FastMCP:
    """The full server (auth disabled) with every backend served by the mock backend."""
    return build_server(settings_for(), transport=httpx2.ASGITransport(app=mock_backend.app))


@pytest.fixture
def fake_tokens(server: FastMCP) -> FakeTokens:
    rt = runtime()
    rt.tokens = FakeTokens(rt.settings)
    return rt.tokens  # type: ignore[return-value]
