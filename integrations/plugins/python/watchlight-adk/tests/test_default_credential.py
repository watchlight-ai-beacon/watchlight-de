"""The plugin loads the default Watchlight credential the same way the other
plugins do (watchlight_core.load_default_credential): a credential that is
present but incomplete stops construction and names what is missing, instead
of degrading to an unauthenticated client whose 401 hides the cause."""

from __future__ import annotations

import logging

import pytest

from watchlight_core import CredentialNotFound
from watchlight_core import _wire
from watchlight_adk.plugin import WatchlightPlugin

TOKEN = f"{_wire.PLUGIN_CREDENTIAL_PREFIX}aHR0cHM6Ly9hLmIvY3JlZGJ5dGVzMzJiaXRzcmFuZG9tCg"

_CRED_ENV = (
    "WATCHLIGHT_PLUGIN_TOKEN",
    "WATCHLIGHT_SERVICE_TOKEN",
    "WATCHLIGHT_APDP_TOKEN",
    "WL_APDP_BEARER",
    "WL_STAGING_APDP_TOKEN",
    "WATCHLIGHT_TENANT_ID",
    "WATCHLIGHT_CREDENTIAL_FILE",
    "WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID",
)


@pytest.fixture(autouse=True)
def _clean_credential_env(monkeypatch, tmp_path):
    for name in _CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    # A credential file at the host's default path must not leak in.
    import watchlight_core.credentials as credentials_module

    monkeypatch.setattr(
        credentials_module, "_default_file_paths", lambda: [str(tmp_path / "absent-default.cred")]
    )


def _plugin(**kwargs) -> WatchlightPlugin:
    return WatchlightPlugin(
        apdp_url="http://localhost:8081",
        agent_slug="research-analyst",
        root_agent_name="root",
        **kwargs,
    )


def test_a_token_without_a_tenant_raises_and_names_the_tenant(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_PLUGIN_TOKEN", TOKEN)
    with pytest.raises(CredentialNotFound) as err:
        _plugin()
    assert "WATCHLIGHT_TENANT_ID" in str(err.value)
    assert "watchlight_adk" in str(err.value)
    assert TOKEN not in str(err.value)
    assert err.value.__cause__ is None


def test_a_complete_environment_credential_sends_its_bearer(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_PLUGIN_TOKEN", TOKEN)
    monkeypatch.setenv("WATCHLIGHT_TENANT_ID", "acme")
    headers = _plugin().apdp.client.headers
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["X-Wl-Credential-Kind"] == "plugin"


def test_a_malformed_token_in_the_environment_raises(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_PLUGIN_TOKEN", "not-a-token-SECRETVALUE")
    monkeypatch.setenv("WATCHLIGHT_TENANT_ID", "acme")
    with pytest.raises(CredentialNotFound) as err:
        _plugin()
    assert "SECRETVALUE" not in str(err.value)
    assert err.value.__cause__ is None


def test_a_missing_configured_credential_file_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCHLIGHT_CREDENTIAL_FILE", str(tmp_path / "absent.cred"))
    with pytest.raises(CredentialNotFound):
        _plugin()


def test_an_explicit_key_still_wins(monkeypatch):
    # The incomplete environment credential is not read at all.
    monkeypatch.setenv("WATCHLIGHT_PLUGIN_TOKEN", TOKEN)
    plugin = _plugin(apdp_api_key="explicit-key")
    assert plugin.apdp.client.headers["Authorization"] == "Bearer explicit-key"


def test_nothing_configured_sends_no_credential():
    # Unchanged: no credential, so the server refuses the run (fail closed).
    assert "Authorization" not in _plugin().apdp.client.headers


def test_nothing_configured_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING):
        _plugin()
    assert not [r for r in caplog.records if "credential" in r.getMessage().lower()]


def test_an_unreadable_configured_aws_secret_raises(monkeypatch):
    # Reaches no network: the endpoint is a closed local port.
    monkeypatch.setenv("WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID", "no-such-secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "invalid")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "invalid")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("AWS_RETRY_MODE", "standard")
    with pytest.raises(CredentialNotFound) as err:
        _plugin()
    assert err.value.__cause__ is None

