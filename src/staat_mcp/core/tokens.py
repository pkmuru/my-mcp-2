"""Reading a JWT for people: who it is for, what it allows, how long it has left.

Display only. The signature is NOT checked here; inbound validation is core.auth's job.
"""

import time
from typing import Any

import jwt

# Claims that answer "why was this token rejected?" first.
KEY_CLAIMS = ("aud", "iss", "scp", "roles", "tid", "appid", "azp", "upn", "preferred_username", "oid", "ver")


def peek(token: str) -> dict[str, Any] | None:
    """The claims of a JWT without verifying it, or None for an opaque token."""
    try:
        return jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None


def expires_in(claims: dict[str, Any]) -> str:
    exp = claims.get("exp")
    if not isinstance(exp, int | float):
        return "?"
    seconds = int(exp - time.time())
    return f"{seconds // 60}m" if seconds >= 0 else f"EXPIRED {-seconds // 60}m ago"


def describe(token: str) -> str:
    """One line: "…a1b2c3 aud=api://x scp=access_as_user upn=jane@x exp_in=54m"."""
    tail = f"…{token[-6:]}"
    claims = peek(token)
    if claims is None:
        return f"{tail} (opaque, not a JWT)"
    parts = [tail]
    for name in ("aud", "scp", "roles", "upn", "preferred_username", "appid", "azp"):
        if claims.get(name):
            parts.append(f"{name}={claims[name]}")
    parts.append(f"exp_in={expires_in(claims)}")
    return " ".join(parts)


def summary(token: str) -> dict[str, Any]:
    """The key claims as a dict, for diagnostics output."""
    claims = peek(token)
    if claims is None:
        return {"jwt": False, "tail": token[-6:]}
    picked = {name: claims[name] for name in KEY_CLAIMS if name in claims}
    picked["expires_in"] = expires_in(claims)
    return picked


SECRET_HEADERS = {"authorization", "proxy-authorization", "x-api-key", "api-key", "ocp-apim-subscription-key"}


def mask_header(name: str, value: str, *, show_tokens: bool = False) -> str:
    """A header value safe to log: bearer tokens described, other secrets reduced to their tail."""
    if show_tokens or name.lower() not in SECRET_HEADERS:
        return value
    scheme, _, credential = value.partition(" ")
    if scheme.lower() == "bearer" and credential:
        return f"Bearer {describe(credential)}"
    return f"***{value[-4:]}" if len(value) > 8 else "***"
