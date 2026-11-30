"""Wire names, in one place.

Every literal the SDK sends to, or reads from, the Watchlight server, the
Watchlight proxy and the environment lives here as a named constant: request
paths, header names, credential prefixes, event names and deprecated
environment variable names. The rest of the package imports these names and
never spells the literal out.

This module is private. Its names and values are not part of the public API
and may change in any release.
"""

from __future__ import annotations

# ─── Request paths ──────────────────────────────────────────────────

ROUTE_HEALTH = "/health"
ROUTE_AUTHORIZE = "/authorize"
ROUTE_CONSTRAINT_MANIFEST = "/constraints/manifest"
ROUTE_AGENTS = "/agents"
ROUTE_AGENT_RESOLVE = "/agents/resolve"
ROUTE_SESSIONS = "/sessions"
#: Appended to ``ROUTE_SESSIONS/<session id>``.
SESSION_PLAN_SUFFIX = "/plan"
SESSION_PREFLIGHT_SUFFIX = "/preflight"
SESSION_COMPLETE_SUFFIX = "/complete"
ROUTE_EVENTS = "/v1/events"
ROUTE_SPAWN = "/v1/spawn_subagent"
#: Appended to the proxy's base URL.
ROUTE_PROXY_KILL = "/internal/v1/connect/kill"

# ─── Header names ───────────────────────────────────────────────────

HEADER_RUN_AUTHORIZATION = "X-Wl-Run-Authorization"
HEADER_CREDENTIAL_KIND = "X-Wl-Credential-Kind"

# ─── Credential prefixes ────────────────────────────────────────────

RUN_CREDENTIAL_PREFIX = "sst_"
PLUGIN_CREDENTIAL_PREFIX = "wlpa_"
SERVICE_CREDENTIAL_PREFIX = "wlsa_"
#: The key family this client does not use, and one member of it.
ADMIN_CREDENTIAL_PREFIX = "wlapdp_"
ADMIN_API_KEY_PREFIX = "wlapdp_ak_"

# ─── Event names ────────────────────────────────────────────────────

EVENT_SPAWN_OBSERVED = "agent_spawn_observed"

# ─── Deprecated environment variable names ──────────────────────────

LEGACY_BEARER_ENV = "WL_APDP_BEARER"
LEGACY_STAGING_TOKEN_ENV = "WL_STAGING_APDP_TOKEN"

# ─── Hosts that are never sent through the egress proxy ─────────────

DEFAULT_BYPASS_HOSTS: tuple[str, ...] = (
    "wl-apdp",
    "wl-registry",
    "wl-execution-graph",
    "wl-secrets-broker",
    "wl-drift",
    "wl-discover",
    "wl-auth",
    "wl-license",
    "wl-guardrails",
    "localhost",
    "127.0.0.1",
)
