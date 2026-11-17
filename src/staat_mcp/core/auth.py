"""Entra ID authentication.

Inbound   EntraJWTVerifier validates the user's bearer token (audience = this server, required
          scopes in `scp`). FastMCP answers 401 for anything else.
Outbound  TokenBroker gets backend tokens with MSAL: On-Behalf-Of the user, or for this server
          itself (client credentials). MSAL caches them per user assertion and scope.
"""

import re
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import anyio
import httpx2
import msal
import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, RemoteAuthProvider
from fastmcp.server.auth.providers.azure import AzureJWTVerifier
from fastmcp.server.dependencies import get_access_token
from pydantic import AnyHttpUrl

from ..settings import AuthSettings, Settings
from .http import ssl_verify
from .tokens import describe, peek

log = structlog.get_logger(__name__)


class EntraJWTVerifier(AzureJWTVerifier):
    """AzureJWTVerifier whose JWKS download honours tls.verify, that also accepts v1 tokens, and that
    says why a token was rejected (the base class logs most reasons only at DEBUG)."""

    def __init__(self, auth: AuthSettings, verify: bool | ssl.SSLContext):
        super().__init__(
            client_id=auth.client_id,
            tenant_id=auth.tenant_id,
            required_scopes=auth.required_scopes or None,
            identifier_uri=auth.identifier_uri or None,
            base_authority=auth.authority_host,
        )
        # AzureJWTVerifier has no http_client parameter; JWTVerifier keeps it here for JWKS fetches.
        self._http_client = httpx2.AsyncClient(verify=verify, timeout=httpx2.Timeout(10.0))
        if auth.accept_v1_tokens and isinstance(self.issuer, str):
            self.issuer = [self.issuer, f"https://sts.windows.net/{auth.tenant_id}/"]

    async def verify_token(self, token: str) -> AccessToken | None:
        access = await super().verify_token(token)
        if access is None:
            claims = peek(token) or {}
            log.warning(
                "bearer token rejected (401)",
                token=describe(token),
                iss=claims.get("iss"),
                expected_aud=self.audience,
                expected_iss=self.issuer,
                required_scopes=self.required_scopes,
            )
        return access


def build_auth_provider(settings: Settings) -> RemoteAuthProvider | None:
    """Resource-server auth for the MCP endpoint, or None when auth is disabled."""
    auth = settings.auth
    if not auth.enabled:
        return None
    verifier = EntraJWTVerifier(auth, ssl_verify(settings.tls.verify))
    return RemoteAuthProvider(
        token_verifier=verifier,
        authorization_servers=[AnyHttpUrl(f"{auth.authority}/v2.0")],
        base_url=settings.server.public_url,
        resource_name=settings.server.name,
    )


# What the common AADSTS codes usually mean, said the way the person fixing it needs to hear it.
AADSTS_HINTS = {
    50013: "The user's token was not issued for this server (wrong audience); the agent must request "
    "api://<this client_id>/access_as_user.",
    500131: "The user's token was not issued for this server (assertion audience mismatch).",
    500133: "The user's token has expired; the agent must refresh it before calling.",
    65001: "Admin consent is missing for this server's app registration on the backend API scope.",
    70011: "The backend scope is invalid; for OBO and app tokens use api://<backend>/.default or a "
    "delegated scope the backend exposes.",
    7000215: "Invalid client secret: check auth.client_secret (it may have expired).",
    7000222: "The client secret has expired: create a new one in the app registration.",
    700016: "auth.client_id is not found in the tenant: check auth.client_id and auth.tenant_id.",
    90002: "auth.tenant_id is not found.",
    50076: "The backend requires MFA/conditional access that the user's token does not satisfy.",
    50079: "The backend requires MFA enrolment for this user.",
}


class TokenError(ToolError):
    """Entra ID refused, or could not be reached for, a token request."""

    def __init__(self, message: str, *, codes: list[int] | None = None, correlation_id: str | None = None):
        super().__init__(message)
        self.codes = codes or []
        self.correlation_id = correlation_id


class TokenBroker:
    """Backend tokens from Entra ID via MSAL. One instance per process; MSAL's cache is shared."""

    def __init__(self, settings: Settings):
        self._auth = settings.auth
        self._verify: bool | str = settings.tls.verify
        self._debug = settings.logging.debug
        self._app: msal.ConfidentialClientApplication | None = None
        self._lock = threading.Lock()

    def _client(self) -> msal.ConfidentialClientApplication:
        # Created on first use: the constructor may contact Entra ID for authority discovery.
        with self._lock:
            if self._app is None:
                auth = self._auth
                if not (auth.tenant_id and auth.client_id and auth.client_secret.get_secret_value()):
                    raise TokenError(
                        "This server cannot request tokens: auth.tenant_id, auth.client_id and "
                        "auth.client_secret must all be set (config.local.yaml or STAAT_MCP__AUTH__*)."
                    )
                self._app = msal.ConfidentialClientApplication(
                    client_id=auth.client_id,
                    client_credential=auth.client_secret.get_secret_value(),
                    authority=auth.authority,
                    # Typed bool, but passed to requests, which also takes a CA bundle path.
                    verify=cast(bool, self._verify),
                )
            return self._app

    async def on_behalf_of(self, scopes: list[str], user_assertion: str) -> str:
        """A token for `scopes`, for the user who sent `user_assertion` (their token for this server)."""
        return await self._acquire(
            "obo",
            scopes,
            lambda app: app.acquire_token_on_behalf_of(user_assertion=user_assertion, scopes=scopes),
        )

    async def for_app(self, scopes: list[str]) -> str:
        """A token for `scopes` for this server itself; the backend does not learn who the user is."""
        return await self._acquire("app", scopes, lambda app: app.acquire_token_for_client(scopes=scopes))

    async def _acquire(
        self, kind: str, scopes: list[str], call: Callable[[msal.ConfidentialClientApplication], Any]
    ) -> str:
        try:
            # MSAL is synchronous (requests); keep it off the event loop.
            result: dict[str, Any] = await anyio.to_thread.run_sync(lambda: call(self._client()))
        except TokenError:
            raise
        except Exception as exc:  # network, TLS, authority discovery (e.g. an unknown tenant)
            log.error(
                "token request could not reach Entra ID",
                kind=kind,
                scopes=scopes,
                error=f"{type(exc).__name__}: {exc}",
                exc_info=exc if self._debug else None,
            )
            raise TokenError(
                f"{kind} token request for {scopes} could not reach Entra ID: {type(exc).__name__}: {exc}"
            ) from exc

        if "access_token" in result:
            log.debug(
                "token acquired",
                kind=kind,
                scopes=scopes,
                source=result.get("token_source", "?"),
                expires_in=result.get("expires_in"),
            )
            return result["access_token"]

        codes: list[int] = list(result.get("error_codes") or [])
        if not codes:  # older responses only carry the code inside the description
            codes = [int(c) for c in re.findall(r"AADSTS(\d+)", result.get("error_description", ""))]
        hint = next((AADSTS_HINTS[c] for c in codes if c in AADSTS_HINTS), None)
        log.error(
            "token request rejected by Entra ID",
            kind=kind,
            scopes=scopes,
            error=result.get("error"),
            codes=codes,
            correlation_id=result.get("correlation_id"),
            description=result.get("error_description"),
            hint=hint,
        )
        description = (result.get("error_description") or "").split("\r\n")[0]
        raise TokenError(
            f"{kind} token request for {scopes} was rejected: {result.get('error')} {codes}. "
            f"{hint + ' ' if hint else ''}Entra ID said: {description} "
            f"(correlation_id={result.get('correlation_id')})",
            codes=codes,
            correlation_id=result.get("correlation_id"),
        )


@dataclass(frozen=True)
class User:
    """The caller, from the validated token's claims (or a stand-in when auth is disabled)."""

    id: str
    oid: str | None = None
    name: str | None = None
    claims: dict[str, Any] = field(default_factory=dict)


ANONYMOUS = User(id="anonymous")


def current_user() -> User:
    access = get_access_token()
    if access is None:
        return ANONYMOUS
    claims = access.claims or {}
    user_id = next(
        (str(claims[k]) for k in ("preferred_username", "upn", "email", "unique_name") if claims.get(k)),
        access.subject or access.client_id or "unknown",
    )
    return User(id=user_id, oid=claims.get("oid"), name=claims.get("name"), claims=claims)


def user_assertion() -> str | None:
    """The caller's raw bearer token (validated by EntraJWTVerifier), or None without auth."""
    access = get_access_token()
    return access.token if access else None
