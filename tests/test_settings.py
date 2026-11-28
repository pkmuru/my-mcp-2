from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from staat_mcp.settings import Settings, load_settings

BASE = """
auth:
  enabled: true
  tenant_id: base-tenant
  client_id: base-client
logging:
  level: info
backends:
  orders:
    base_url: https://orders.example/
    auth: obo
    scopes: [api://orders/.default]
    timeout_seconds: 10
    endpoints:
      order: /orders/{order_id}
      search: /orders
"""


def write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


def test_layers_deep_merge_local_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    main = write(tmp_path / "config.yaml", BASE)
    write(
        tmp_path / "config.local.yaml",
        "auth:\n  client_secret: s3cret\nbackends:\n  orders:\n    timeout_seconds: 5\n",
    )
    monkeypatch.setenv("STAAT_MCP__BACKENDS__ORDERS__BASE_URL", "https://orders.override")
    monkeypatch.setenv("STAAT_MCP__AUTH__REQUIRED_SCOPES", "read,write")
    monkeypatch.setenv("STAAT_MCP__BACKENDS__ORDERS__ENDPOINTS__ORDER", "/v2/orders/{order_id}")

    settings = load_settings(main)

    orders = settings.backends["orders"]
    assert orders.base_url == "https://orders.override"  # env wins
    assert orders.timeout_seconds == 5  # local overlay wins over the main file
    assert orders.scopes == ["api://orders/.default"]  # untouched keys survive the merge
    # One endpoint moved by the environment; the others stay as configured.
    assert orders.endpoints == {"order": "/v2/orders/{order_id}", "search": "/orders"}
    assert settings.auth.client_secret.get_secret_value() == "s3cret"
    assert settings.auth.tenant_id == "base-tenant"
    assert settings.auth.required_scopes == ["read", "write"]
    assert settings.logging.level == "INFO"
    assert settings.files == [tmp_path / "config.local.yaml", main]


def test_misspelled_key_is_an_error(tmp_path: Path) -> None:
    main = write(
        tmp_path / "config.yaml", "backends:\n  orders:\n    base_url: https://x\n    timout_seconds: 3\n"
    )
    with pytest.raises(ValidationError) as caught:
        load_settings(main)
    assert "timout_seconds" in str(caught.value)


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"nope.yaml"):
        load_settings(tmp_path / "nope.yaml")


def test_base_url_must_be_absolute() -> None:
    with pytest.raises(ValidationError, match=r"absolute http"):
        Settings(backends={"x": {"base_url": "orders.internal"}})


def test_tls_verify_from_env_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAAT_MCP__TLS__VERIFY", "false")
    assert Settings().tls.verify is False
    monkeypatch.setenv("STAAT_MCP__TLS__VERIFY", "TRUE")
    assert Settings().tls.verify is True


def test_tls_verify_bundle_must_exist() -> None:
    with pytest.raises(ValidationError, match=r"CA bundle not found"):
        Settings(tls={"verify": "/does/not/exist.pem"})


def test_problems() -> None:
    settings = Settings(
        auth={"enabled": True, "client_id": "c"},
        backends={
            "a": {"base_url": "https://a", "auth": "obo"},
            "b": {"base_url": "https://b", "auth": "api_key"},
        },
    )
    problems = settings.problems()
    errors = [m for level, m in problems if level == "error"]
    warnings = [m for level, m in problems if level == "warning"]
    assert errors == [
        "auth.enabled is true but auth.tenant_id is empty. Set it in config.local.yaml, "
        "or set auth.enabled: false for local development without Entra ID."
    ]
    assert any("client_secret is empty" in w for w in warnings)
    assert any("backends.a: auth obo needs scopes" in w for w in warnings)
    assert any("backends.b: auth api_key needs api_key" in w for w in warnings)


def test_user_scopes() -> None:
    auth = Settings(auth={"client_id": "abc", "required_scopes": ["access_as_user"]}).auth
    assert auth.user_scopes == ["api://abc/access_as_user"]


def test_catalog_needs_the_client_secret() -> None:
    # With every backend in the catalog (as on Azure), only the catalog needs the secret.
    settings = Settings(
        auth={"enabled": True, "tenant_id": "t", "client_id": "c"},
        catalog={"enabled": True, "base_url": "https://api", "scopes": ["api://api/.default"]},
    )
    warnings = [m for level, m in settings.problems() if level == "warning"]
    assert any(w.startswith("auth.client_secret is empty; catalog cannot get tokens") for w in warnings)


def test_shipped_config_is_valid() -> None:
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / "config.yaml")
    assert {"orders", "assistant"} <= set(settings.backends)
    # Read without the developer's config.local.yaml: diagnostics must be off in the committed file.
    shipped = yaml.safe_load((root / "config.yaml").read_text())
    assert shipped["features"]["diagnostics"] is False
    # The file release builds ship to Azure must load too: a typo there would stop the server there.
    # Every tool there comes from the catalog; no Python feature is on.
    azure = load_settings(root / "config.azure.yaml")
    assert azure.catalog.enabled
    assert not any(azure.features.values())


def test_admin_users_must_be_quoted_gpns(tmp_path: Path) -> None:
    """An unquoted GPN is a YAML number (012323 even reads as octal 5331): startup stops."""
    main = write(tmp_path / "config.yaml", "catalog:\n  admin_users: ['12345678', 012323, 4711]\n")
    with pytest.raises(ValidationError, match=r"GPNs must be quoted strings.*not text: 5331, 4711"):
        load_settings(main)
    main = write(tmp_path / "config.yaml", "catalog:\n  admin_users: ['12345678', '012323']\n")
    assert load_settings(main).catalog.admin_users == ["12345678", "012323"]


def test_admin_users_from_an_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAAT_MCP__CATALOG__ADMIN_USERS", "012323, 12345678")
    assert Settings().catalog.admin_users == ["012323", "12345678"]
