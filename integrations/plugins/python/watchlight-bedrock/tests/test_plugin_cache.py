"""The plugin a decorated Lambda handler reuses across invocations.

``watchlight_bedrock_action`` keeps one plugin per configuration, so warm
invocations reuse its HTTP client. Two handlers in one process share a
plugin only when they were given the same server URL, the same tenant id
and the same credential; otherwise each has its own, and each handler's
requests carry the credential that handler was given.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from watchlight_bedrock import watchlight_bedrock_action
from watchlight_bedrock import plugin as plugin_module

KEY_A = "key-A-3f9c1d7e5b2a4c60"
KEY_B = "key-B-8a1e6f4d2c7b9e35"

_CRED_ENV = (
    "WATCHLIGHT_PLUGIN_TOKEN",
    "WATCHLIGHT_APDP_TOKEN",
    "WL_APDP_BEARER",
    "WL_STAGING_APDP_TOKEN",
    "WATCHLIGHT_TENANT_ID",
    "WATCHLIGHT_CREDENTIAL_FILE",
    "WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID",
)

EVENT = {
    "messageVersion": "1.0",
    "agent": {"id": "AGENT12345", "name": "research", "alias": "ALIAS12345"},
    "actionGroup": "research_tools",
    "apiPath": "/search",
    "httpMethod": "GET",
    "parameters": [],
    "sessionId": "bedrock-session",
}


@pytest.fixture(autouse=True)
def _fresh_cache_and_no_ambient_credential(monkeypatch):
    for name in _CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    plugin_module._PLUGIN_CACHE.clear()
    yield
    plugin_module._PLUGIN_CACHE.clear()


@pytest.fixture
def server():
    """In-process stand-in for unit tests only: a loopback HTTP listener
    that records the ``Authorization`` header of every request and answers
    503, so every invocation is refused after its first request."""
    seen: list = []

    class _Capture(BaseHTTPRequestHandler):
        def _answer(self):
            seen.append(self.headers.get("Authorization"))
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_PUT = do_DELETE = _answer

        def log_message(self, *args):  # keep the test output quiet
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _handler(url: str, **kwargs):
    @watchlight_bedrock_action(
        allowed_agent_ids=["AGENT12345"],
        apdp_url=url,
        fallback_agent_slug="research-agent",
        fallback_allowed_actions=["research_tools/search"],
        **kwargs,
    )
    def handler(event, context):
        raise AssertionError("the stand-in allows nothing, so the body must not run")

    return handler


def _invoke(handler, seen: list) -> set:
    """Invoke ``handler`` once and return the ``Authorization`` values its
    requests carried."""
    del seen[:]
    result = handler(dict(EVENT), None)
    assert result["response"]["httpStatusCode"] == 403
    assert seen, "the handler sent no request"
    return set(seen)


def _plugins() -> list:
    return list(plugin_module._PLUGIN_CACHE.values())


def test_two_handlers_with_different_keys_each_send_their_own_credential(server):
    url, seen = server
    first = _handler(url, tenant_id="acme", apdp_api_key=KEY_A)
    second = _handler(url, tenant_id="acme", apdp_api_key=KEY_B)

    assert _invoke(first, seen) == {f"Bearer {KEY_A}"}
    assert _invoke(second, seen) == {f"Bearer {KEY_B}"}
    # And again, warm: each handler keeps its own plugin.
    assert _invoke(first, seen) == {f"Bearer {KEY_A}"}
    assert _invoke(second, seen) == {f"Bearer {KEY_B}"}

    assert len(_plugins()) == 2
    assert _plugins()[0] is not _plugins()[1]


def test_a_handler_with_a_key_does_not_reuse_the_plugin_of_one_without(server):
    url, seen = server
    without_key = _handler(url)
    with_key = _handler(url, apdp_api_key=KEY_A)

    assert _invoke(without_key, seen) == {None}
    assert _invoke(with_key, seen) == {f"Bearer {KEY_A}"}
    assert _invoke(without_key, seen) == {None}

    assert len(_plugins()) == 2


def test_a_handler_without_a_key_does_not_reuse_the_plugin_of_one_with(server):
    url, seen = server
    with_key = _handler(url, apdp_api_key=KEY_A)
    without_key = _handler(url)

    assert _invoke(with_key, seen) == {f"Bearer {KEY_A}"}
    assert _invoke(without_key, seen) == {None}

    assert len(_plugins()) == 2


def test_two_handlers_with_the_same_configuration_share_one_plugin(server):
    url, seen = server
    first = _handler(url, tenant_id="acme", apdp_api_key=KEY_A)
    second = _handler(url, tenant_id="acme", apdp_api_key=KEY_A)

    assert _invoke(first, seen) == {f"Bearer {KEY_A}"}
    assert _invoke(second, seen) == {f"Bearer {KEY_A}"}

    assert len(_plugins()) == 1


def test_two_handlers_without_a_key_share_one_plugin(server):
    url, seen = server
    assert _invoke(_handler(url), seen) == {None}
    assert _invoke(_handler(url), seen) == {None}
    assert len(_plugins()) == 1


@pytest.mark.parametrize("tenants", [(None, ""), ("", None), ("acme", "globex"), ("acme", None)])
def test_each_tenant_id_as_given_has_its_own_plugin(server, tenants):
    url, seen = server
    for tenant in tenants:
        _invoke(_handler(url, tenant_id=tenant, apdp_api_key=KEY_A), seen)

    assert len(_plugins()) == 2
    # Each plugin carries the tenant id its handler was given.
    assert [p.tenant_id for p in _plugins()] == list(tenants)


def test_a_url_and_a_tenant_id_are_never_read_as_one_string():
    # The same characters, split differently between the URL and the tenant.
    one = plugin_module._get_cached_plugin("https://watchlight.test/a|b", "", KEY_A)
    other = plugin_module._get_cached_plugin("https://watchlight.test/a", "b|", KEY_A)
    assert one is not other
    assert (one.tenant_id, other.tenant_id) == ("", "b|")


def test_the_key_is_not_kept_in_the_cache_keys_or_its_repr():
    plugin_module._get_cached_plugin("https://watchlight.test", "acme", KEY_A)
    plugin_module._get_cached_plugin("https://watchlight.test", "acme", KEY_B)

    assert len(plugin_module._PLUGIN_CACHE) == 2
    for secret in (KEY_A, KEY_B):
        assert secret not in repr(plugin_module._PLUGIN_CACHE)
        assert secret not in repr(list(plugin_module._PLUGIN_CACHE))
        for key in plugin_module._PLUGIN_CACHE:
            parts = key if isinstance(key, tuple) else (key,)
            assert all(secret not in str(part) for part in parts)
