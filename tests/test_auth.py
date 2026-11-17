# pydantic turns the plain dicts passed to Settings(...) into the nested models.
# pyright: reportArgumentType=false

from typing import Any

import pytest

from staat_mcp.core.auth import EntraJWTVerifier, TokenBroker, TokenError, build_auth_provider
from staat_mcp.settings import Settings

AUTH = {"enabled": True, "tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}


class FakeMsal:
    def __init__(self, result: dict[str, Any]):
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def acquire_token_on_behalf_of(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("obo", kwargs))
        return self.result

    def acquire_token_for_client(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("app", kwargs))
        return self.result


def broker_with(result: dict[str, Any]) -> tuple[TokenBroker, FakeMsal]:
    broker = TokenBroker(Settings(auth=AUTH))
    fake = FakeMsal(result)
    broker._app = fake  # type: ignore[assignment]
    return broker, fake


async def test_obo_success() -> None:
    broker, fake = broker_with({"access_token": "backend-token", "token_source": "cache"})
    assert await broker.on_behalf_of(["api://b/.default"], "user-token") == "backend-token"
    assert fake.calls == [("obo", {"user_assertion": "user-token", "scopes": ["api://b/.default"]})]


async def test_rejection_explains_the_aadsts_code() -> None:
    broker, _ = broker_with(
        {
            "error": "invalid_grant",
            "error_codes": [65001],
            "error_description": "AADSTS65001: The user or administrator has not consented.\r\nTrace ID: x",
            "correlation_id": "corr-1",
        }
    )
    with pytest.raises(TokenError) as caught:
        await broker.on_behalf_of(["api://b/.default"], "user-token")
    message = str(caught.value)
    assert "Admin consent is missing" in message
    assert "correlation_id=corr-1" in message and "Trace ID" not in message
    assert caught.value.codes == [65001]


async def test_codes_are_read_from_the_description_when_missing() -> None:
    broker, _ = broker_with(
        {"error": "invalid_client", "error_description": "AADSTS7000215: Invalid secret."}
    )
    with pytest.raises(TokenError, match=r"Invalid client secret"):
        await broker.for_app(["api://b/.default"])


async def test_missing_credentials_are_named() -> None:
    broker = TokenBroker(Settings(auth={"enabled": True, "tenant_id": "t", "client_id": "c"}))
    with pytest.raises(TokenError, match=r"auth.client_secret must all be set"):
        await broker.for_app(["s"])


def test_verifier_accepts_v1_and_v2_issuers_for_this_app() -> None:
    verifier = EntraJWTVerifier(Settings(auth=AUTH).auth, verify=False)
    assert verifier.issuer == ["https://login.microsoftonline.com/tid/v2.0", "https://sts.windows.net/tid/"]
    assert verifier.audience == ["cid", "api://cid"]
    assert verifier.required_scopes == ["access_as_user"]


def test_verifier_v2_only() -> None:
    verifier = EntraJWTVerifier(Settings(auth={**AUTH, "accept_v1_tokens": False}).auth, verify=False)
    assert verifier.issuer == "https://login.microsoftonline.com/tid/v2.0"


def test_no_auth_provider_when_disabled() -> None:
    assert build_auth_provider(Settings(auth={"enabled": False})) is None
    assert build_auth_provider(Settings(auth=AUTH)) is not None
