import time

import jwt

from staat_mcp.core import tokens


def make_jwt(**claims: object) -> str:
    return jwt.encode({"exp": int(time.time()) + 3600, **claims}, "k" * 32, algorithm="HS256")


def test_describe_shows_who_and_what_not_the_token() -> None:
    token = make_jwt(aud="api://mcp", scp="access_as_user", upn="jane@example.com")
    text = tokens.describe(token)
    assert "aud=api://mcp" in text
    assert "scp=access_as_user" in text
    assert "upn=jane@example.com" in text
    assert "exp_in=59m" in text or "exp_in=60m" in text
    assert token not in text
    assert text.startswith(f"…{token[-6:]}")


def test_describe_opaque_and_expired() -> None:
    assert "opaque" in tokens.describe("not-a-jwt-token")
    assert "EXPIRED" in tokens.expires_in({"exp": time.time() - 600})


def test_mask_header() -> None:
    token = make_jwt(aud="x")
    masked = tokens.mask_header("Authorization", f"Bearer {token}")
    assert masked.startswith("Bearer …")
    assert token not in masked
    assert tokens.mask_header("X-Api-Key", "supersecretvalue") == "***alue"
    assert tokens.mask_header("Accept", "application/json") == "application/json"
    assert tokens.mask_header("Authorization", f"Bearer {token}", show_tokens=True) == f"Bearer {token}"


def test_summary_picks_key_claims() -> None:
    summary = tokens.summary(make_jwt(aud="a", tid="t", oid="o", other="x"))
    assert summary["aud"] == "a"
    assert summary["tid"] == "t"
    assert "other" not in summary
