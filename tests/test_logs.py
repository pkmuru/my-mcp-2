"""Logs must help troubleshooting without leaking secrets."""

import logging
import time

import httpx2
import jwt
import pytest
import structlog

from staat_mcp.core.backend import backend
from staat_mcp.core.runtime import Runtime, set_runtime
from staat_mcp.logs import setup_logging
from staat_mcp.settings import LoggingSettings
from tests.conftest import FakeTokens, settings_for


@pytest.fixture(autouse=True)
def _reset_logging():
    yield
    structlog.reset_defaults()
    logging.getLogger().handlers.clear()


def test_tracebacks_do_not_print_local_variables(capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(LoggingSettings(level="DEBUG"))
    client_credential = "super-secret-value"
    try:
        raise ValueError("boom")
    except ValueError as exc:
        structlog.get_logger("test").error("failed", exc_info=exc)
    err = capsys.readouterr().err
    assert "ValueError: boom" in err
    assert client_credential not in err


async def test_http_trace_logs_traffic_with_tokens_masked(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    token = jwt.encode({"aud": "api://orders", "exp": int(time.time()) + 600}, "k" * 32, algorithm="HS256")
    settings = settings_for(
        logging={"level": "INFO", "http_trace": True},
        backends={
            "svc": {"base_url": "https://svc", "auth": "passthrough", "endpoints": {"orders": "/orders"}}
        },
        auth={"enabled": True, "tenant_id": "t", "client_id": "c"},
    )
    setup_logging(settings.logging)
    monkeypatch.setattr("staat_mcp.core.backend.user_assertion", lambda: token)
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, json={"id": 1}))
    set_runtime(Runtime(settings=settings, tokens=FakeTokens(settings), transport=transport))

    await backend("svc").post("orders", json={"q": "x"})

    err = capsys.readouterr().err
    assert "--> POST https://svc/orders" in err
    assert '{"q":"x"}' in err
    assert "<-- 200 POST https://svc/orders" in err
    assert '{"id":1}' in err
    assert "aud=api://orders" in err  # who the token is for ...
    assert token not in err  # ... but not the token itself
