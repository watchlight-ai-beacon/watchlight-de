"""OpenTelemetry Protocol (OTLP) export for Watchlight execution events.

# Why two streams?

Watchlight maintains two distinct event streams with **different audiences,
different retention, and different IP boundaries**:

1. **Watchlight lineage** — full canonical ``ExecutionEvent`` stream, sent to the
   server. Drives drift detection,
   ABR enforcement, temporal-FSM policy evaluation, graduated containment,
   the hash-chained audit log. **This is the product.** The full event
   shape and all internal scoring details stay inside Watchlight.

2. **OTLP export** — a deliberate **subset + transformation** of the
   lineage stream, exported via standard OpenTelemetry to the customer's
   OTel collector (Datadog, Honeycomb, Grafana Tempo, New Relic, custom
   pipelines). Answers "is my agent healthy / fast / failing" from inside
   the customer's existing observability stack. **Operator/SRE-facing.**

OTLP export is **opt-in** (default ``profile=OFF``). Watchlight never
exfiltrates by default; the customer explicitly turns it on with a
profile + endpoint config.

# Profile ladder

Four presets, monotonic inclusion: each is a strict superset of the prior.

| Profile      | Includes                                                  |
|--------------|-----------------------------------------------------------|
| ``OFF``      | Nothing — exporter is disabled (the default)              |
| ``METRICS``  | Metric family only (counters + histograms; lowest cardinality) |
| ``STANDARD`` | Metrics + per-execution spans (the typical OTel customer pick) |
| ``GOVERNANCE`` | Standard + customer-visible anomaly logs |

# What we export — partitioning rules

The full partitioning table lives in the Watchlight documentation. Summary:

**Exported** (per profile):
- ``ExecutionCompleted/Failed`` → the run's root span, ``agent.completed``
  or ``agent.failed``, spanning the run's ``duration_ms`` (STANDARD+)
- ``ExecutionStarted`` → ``agent.started``, a zero-length child of the
  root (STANDARD+)
- ``ToolCallObserved`` → child spans WITHOUT tool arguments (STANDARD+)
- ``ApiRequestObserved`` → child spans with model identity, NO prompts (STANDARD+)
- ``PolicyDecisionMade`` → a zero-length ``policy.decision`` child span (STANDARD+)
- Intent on ``ExecutionStarted`` → ``wl.intent.category`` (built-in or
  ``custom``), ``wl.intent.provenance`` and ``wl.goal_id`` (STANDARD+)
- ``PlanObserved`` → a zero-length ``plan.observed`` child span with the
  plan kind, the tool count and at most 32 tool names (STANDARD+)
- ``ExecutionQuarantined`` → an ``agent.quarantine`` span (STANDARD+) and a
  log (GOVERNANCE), with the trigger and severity only
- Customer-visible anomalies → OTel logs (GOVERNANCE). Only the closed
  set of known kinds becomes a log: ``token.revoked_use_attempt``,
  ``token.expired_use_attempt``, ``token.tenant_mismatch``,
  ``token.cross_tenant_session``, ``token.geo_shift``,
  ``agent.goal_drift``, ``agent.behavior_outlier``,
  ``agent.subagent_intent_drift`` and ``agent.plan_act_mismatch``; any
  other ``token.``, ``agent.`` or ``policy.`` event type exports nothing.
  An ``agent.`` log carries only the common attributes, its kind and its
  severity (never a score, threshold, feature, goal hash or plan).
  A log's body is its event type, and its severity one of the known levels
  (any other value becomes the kind's default); a ``description`` is never
  exported. It carries ``wl.anomaly.credential_id``,
  ``wl.anomaly.credential_kind``, ``wl.anomaly.asn``,
  ``wl.anomaly.prior_asn`` and ``wl.anomaly.failure_count`` (each an int
  in 0..4294967295), each only when well-formed; never the client IP, the user agent or the ASN's
  organisation.
- Counters: governance decisions on tool and model calls, tool calls,
  lineage emissions — labeled by tenant + authority class (METRICS+)
- Histograms: tool duration (METRICS+). ``wl.authz.duration_ms`` is
  registered but never recorded: no event carries the decision's latency.

# Trace shape

- **One trace per run.** The trace id and the root span id are derived
  from the event's own ``execution_id`` by SHA-256 (domain-separated), and
  every other span id from its ``event_id`` (:func:`_ids`). No per-run
  state: any process, batch or export order gives the same ids, and
  ``TraceIdRatioBased`` samples a whole run alike.
- **The terminal event is the root.** It ends at the event's
  ``timestamp`` and starts ``payload.duration_ms`` before it (clamped to
  7 days). Each exporter allows one root per run (a bounded LRU of
  :attr:`WatchlightOtlpExporter.ROOT_CAPACITY` runs); a later terminal
  event is a zero-length child. A run with no terminal event has no root:
  one is never made up.
- **Children.** Every other span is a child of the run's derived root,
  ending at its event's ``timestamp``. Tool and API spans start
  ``payload.duration_ms`` before that when it is an int of 0 or more;
  the rest are zero-length. A malformed timestamp gives a zero-length span
  at export time. A ``tool_call_observed`` whose ``metadata.phase`` is
  ``started`` makes no span (the call's ``completed`` half does).
  watchlight-langchain records its tool and model calls before they run,
  with no duration, so its spans are parented but zero-length for now.
- **Sub-agents.** A sub-agent's run is its own trace; its root and its
  ``agent.started`` link to the parent run's root (from the envelope
  ``parent_execution_id``).
- **Never the current span.** Every span is started with an explicit
  context and ended at once, so none becomes current, none is parented to
  a span the process has open (the customer's own), and none adds events
  to one. Logs carry the trace id and span id of their span or run root.
- **Decisions.** The ``decision`` label, ``wl.tool.decision`` and
  ``wl.policy.decision`` are ``Allow``, ``Deny``, ``needs_approval`` or
  ``none`` (matching ignores case and ``_``); any other value is ``none``.
  ``wl.authz.requests``: governance decisions on tool and model calls,
  counted from each call's decision record (an unphased or ``started``
  event): tool (``payload.decision``) and model (``metadata.decision``).
  A ``completed`` record is not counted, and ``policy_decision_made`` is
  not counted.
- **Failures.** An ``agent.failed`` span's status description is the fixed
  text ``execution_failed``; ``wl.error.code`` carries the error type when
  it is an identifier of at most 128 characters, else ``unknown_error``.
- **Run attributes.** ``wl.agent_id``, ``wl.execution_id``,
  ``wl.tenant_id``, ``wl.session_id``, ``wl.parent_execution_id``,
  ``wl.source`` and ``wl.authority_class`` are exported only when they
  fullmatch ``[A-Za-z0-9_.:@/-]{1,128}``; any other value is dropped, never
  cut. The ``source`` label is ``other`` when it fails that check, and the
  ``authority_class`` label (and the ``wl.authority_class`` attribute) is
  ``other`` (left out) unless it is a known authority class. A number
  attribute or histogram value is exported only as an int (or finite
  float) in 0..2**63-1. A resource, API path, principal or model name is exported only as
  printable ASCII with no space (at most 512 characters).

**Never exported** (stays in Watchlight lineage):
- Raw ``ExecutionEvent`` stream with all metadata
- Tool arguments / LLM prompts (PII + customer IP)
- An intent's objective, a custom intent category's name, a plan's
  rationale, and a quarantine's reason, policy, score, threshold and
  contributing features
- A failed run's error text (``payload.error``) and a policy decision's
  reason
- Goal-baseline statistics, drift scores
- ABR raw numeric score (operator-private; only ``authority_class`` label exports)
- Failed-auth + kind-mismatch anomalies (security-internal)
- Drift-baseline integrity violations (platform-internal)
- Cedar policy internals (matched policy IDs, evaluation_ms)

The :func:`_redact_event` step enforces this boundary BEFORE any OTel
signal is constructed — forbidden fields cannot leak through the
translator path.

# Plugin-side fabrication detection

Every span carries ``wl.source`` and ``wl.source_credential`` attributes
identifying the plugin + service credential that emitted the underlying
event. A compromised plugin trying to forge events as a different
framework is detectable post-hoc by correlating span sources against
the credential's authorized identity in the audit chain.

# Cold-start cost

The OTel SDK and gRPC dependencies are ~50MB installed; for cold-start-
sensitive environments (AWS Lambda) the customer either installs the
``watchlight-core`` package without the ``otlp`` extra (zero OTel cost,
exporter raises at construction time if invoked) or accepts the larger
package for the observability win.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import math
import os
import re
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import _wire
from .declare_intent import INTENT_CATEGORIES
from .errors import OtlpConfigurationError
from .events_schema import IntentProvenance, PlanKind
from .log import get_logger

logger = get_logger(__name__)


# ─── Profile enum + config ────────────────────────────────────────────


class OtlpProfile(str, enum.Enum):
    """OTLP export profile — monotonic inclusion ladder.

    Each profile is a strict superset of the prior. Moving up only
    *adds* signal types; nothing is removed. This makes "I want my
    agent spans in Datadog" a confident pick — choosing STANDARD
    can't accidentally lose a metric you were already receiving.
    """

    OFF = "off"
    METRICS = "metrics"
    STANDARD = "standard"
    GOVERNANCE = "governance"

    @classmethod
    def from_env(cls, value: Optional[str]) -> "OtlpProfile":
        """Parse a profile from an env-var-style string.

        Accepts any case; recognizes the four named profiles.
        Empty / None / unrecognized values map to ``OFF`` — the
        safe default. We log a warning on unrecognized values so
        operators see the typo rather than silently getting
        no-export behavior.
        """
        if not value:
            return cls.OFF
        normalized = value.strip().lower()
        try:
            return cls(normalized)
        except ValueError:
            logger.warning(
                "WL_OTLP_PROFILE='%s' unrecognized; valid values are %s. "
                "Falling back to OFF (no OTLP export).",
                value,
                [p.value for p in cls],
            )
            return cls.OFF

    def includes_metrics(self) -> bool:
        return self != OtlpProfile.OFF

    def includes_spans(self) -> bool:
        return self in (OtlpProfile.STANDARD, OtlpProfile.GOVERNANCE)

    def includes_anomaly_logs(self) -> bool:
        return self == OtlpProfile.GOVERNANCE


@dataclass
class OtlpConfig:
    """Operator-configurable OTLP export settings.

    Constructed explicitly (e.g. in a service's startup module) OR
    via :meth:`from_env` for the env-var pattern. Default is the
    no-op shape: profile OFF, no endpoint, no headers, full sample
    rate (irrelevant when off).
    """

    profile: OtlpProfile = OtlpProfile.OFF
    """Which preset to use. See the ladder above."""

    endpoint: Optional[str] = None
    """Base URL of the customer's OTLP/HTTP receiver, e.g.
    ``http://otel-collector:4318``. Each signal is sent to its standard
    path under it (``/v1/traces``, ``/v1/metrics``, ``/v1/logs``). A URL
    that already ends in one of those paths is accepted too. Required
    when profile != OFF: construction raises
    :class:`~watchlight_core.errors.OtlpConfigurationError` without it."""

    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    """Headers attached to every OTLP export call (e.g. Datadog
    API key, Honeycomb team token). Sensitive; never logged, and left
    out of the config's ``repr``."""

    sample_rate: float = 1.0
    """Customer-side trace-sampling rate in [0.0, 1.0]. Affects
    OTLP export only — the underlying Watchlight lineage stream is
    always unsampled."""

    resource_attributes: Dict[str, str] = field(default_factory=dict)
    """Tags applied to every emission (e.g.
    ``deployment.environment=prod``). Standard OTel resource
    semantics."""

    governance_anomaly_floor: str = "info"
    """When profile == GOVERNANCE, the minimum severity for
    anomaly logs to be emitted. Valid values: ``debug`` / ``info``
    / ``warn`` / ``error``. Default ``info`` emits all customer-
    visible anomaly classes; setting to ``error`` filters out the
    informational ones (expired-token-use). Operator decides."""

    export_timeout_s: float = 5.0
    """Bound, in seconds, on one export to the receiver, retries
    included (the OTLP/HTTP exporters retry a transient failure within
    it). Clamped to 0.5 to 30. The OpenTelemetry default is 10."""

    @classmethod
    def from_env(cls) -> "OtlpConfig":
        """Build config from canonical environment variables.

        | Env var | Maps to |
        |---|---|
        | ``WL_OTLP_PROFILE`` | ``profile`` |
        | ``WL_OTLP_ENDPOINT`` | ``endpoint`` |
        | ``WL_OTLP_HEADERS`` | ``headers`` (parsed as ``k=v,k2=v2``) |
        | ``WL_OTLP_SAMPLE_RATE`` | ``sample_rate`` (float) |
        | ``WL_OTLP_RESOURCE_ATTRIBUTES`` | ``resource_attributes`` (parsed as ``k=v,k2=v2``) |
        | ``WL_OTLP_GOVERNANCE_ANOMALY_FLOOR`` | ``governance_anomaly_floor`` |
        | ``WL_OTLP_EXPORT_TIMEOUT_SECONDS`` | ``export_timeout_s`` (float) |

        Returns a config with profile=OFF if ``WL_OTLP_PROFILE``
        is unset. Headers / resource_attributes parsing is forgiving
        — malformed entries are dropped with a debug log rather than
        raising at startup (the goal is to never block service
        startup on observability misconfig).
        """
        sample_str = os.environ.get("WL_OTLP_SAMPLE_RATE", "1.0").strip()
        try:
            sample_rate = max(0.0, min(1.0, float(sample_str)))
        except ValueError:
            logger.warning(
                "WL_OTLP_SAMPLE_RATE='%s' is not a valid float; "
                "falling back to 1.0",
                sample_str,
            )
            sample_rate = 1.0

        timeout_str = os.environ.get("WL_OTLP_EXPORT_TIMEOUT_SECONDS", "5").strip()
        try:
            export_timeout_s = float(timeout_str)
        except ValueError:
            logger.warning(
                "WL_OTLP_EXPORT_TIMEOUT_SECONDS='%s' is not a valid number; "
                "falling back to 5",
                timeout_str,
            )
            export_timeout_s = 5.0

        return cls(
            profile=OtlpProfile.from_env(os.environ.get("WL_OTLP_PROFILE")),
            endpoint=os.environ.get("WL_OTLP_ENDPOINT") or None,
            headers=_parse_kv_pairs(os.environ.get("WL_OTLP_HEADERS")),
            sample_rate=sample_rate,
            resource_attributes=_parse_kv_pairs(
                os.environ.get("WL_OTLP_RESOURCE_ATTRIBUTES")
            ),
            governance_anomaly_floor=os.environ.get(
                "WL_OTLP_GOVERNANCE_ANOMALY_FLOOR", "info"
            ).strip().lower(),
            export_timeout_s=export_timeout_s,
        )

    def is_enabled(self) -> bool:
        """True iff the exporter should do anything at all."""
        return self.profile != OtlpProfile.OFF


def _parse_kv_pairs(raw: Optional[str]) -> Dict[str, str]:
    """Parse a ``k=v,k2=v2`` env-var-style string into a dict.

    Forgiving on malformed entries: drops them with a debug log
    rather than raising. Trims whitespace around keys and values.
    Never returns None — empty input yields an empty dict.
    """
    if not raw:
        return {}
    out: Dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        # The entry is never logged: in WL_OTLP_HEADERS it can carry a
        # receiver key.
        if not pair or "=" not in pair:
            if pair:
                logger.debug("OTLP kv-pair: dropping a malformed entry")
            continue
        k, _, v = pair.partition("=")
        k = k.strip()
        v = v.strip()
        if not k:
            logger.debug("OTLP kv-pair: dropping an entry with an empty key")
            continue
        out[k] = v
    return out


#: The standard OTLP/HTTP path of each signal under the receiver's base URL.
_SIGNAL_PATHS: Dict[str, str] = {
    "traces": "/v1/traces",
    "metrics": "/v1/metrics",
    "logs": "/v1/logs",
}


def _validate_endpoint(endpoint: Any, profile: "OtlpProfile") -> str:
    """The endpoint, checked: an ``http://`` or ``https://`` URL with a
    host, and no credentials, query or fragment. A path may end in one
    signal path in lower case (``/v1/traces``); another case of it is
    refused, as the receiver would not route it. Raises
    :class:`~watchlight_core.errors.OtlpConfigurationError` without
    echoing the URL (it may hold a secret)."""
    from urllib.parse import urlsplit

    def refuse(why: str) -> OtlpConfigurationError:
        return OtlpConfigurationError(
            f"OTLP export profile {profile.value!r}: WL_OTLP_ENDPOINT (or "
            f"OtlpConfig.endpoint) {why}. Set it to your OTLP/HTTP receiver's "
            "base URL, such as http://otel-collector:4318, or set "
            "WL_OTLP_PROFILE=off."
        )

    if not (isinstance(endpoint, str) and endpoint.strip()):
        raise refuse("is not set")
    text = endpoint.strip()
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018 — raises on a malformed port
    except ValueError:
        raise refuse("is not a valid URL") from None
    if parts.scheme.lower() not in ("http", "https") or "://" not in text:
        raise refuse("must start with http:// or https://")
    if not parts.hostname:
        raise refuse("has no host")
    if "@" in parts.netloc:
        raise refuse("must not carry credentials; put them in WL_OTLP_HEADERS")
    if parts.query or "?" in text:
        raise refuse("must not have a query")
    if parts.fragment or "#" in text:
        raise refuse("must not have a fragment")
    path = parts.path.rstrip("/")
    for signal_path in _SIGNAL_PATHS.values():
        if path.lower().endswith(signal_path) and not path.endswith(signal_path):
            raise refuse(f"ends in a signal path in the wrong case (use {signal_path})")
    return text


def _signal_endpoint(endpoint: str, signal: str) -> str:
    """The URL a signal is sent to. ``endpoint`` is the receiver's base
    URL (``http://collector:4318``), to which the signal's standard path
    is added, as for ``OTEL_EXPORTER_OTLP_ENDPOINT``. The OTLP/HTTP
    exporters take the full signal URL, so a base URL passed to them as
    is would send every signal to the receiver's root. A URL that already
    ends in a signal path has that path replaced, so one endpoint serves
    every signal."""
    base = endpoint.strip().rstrip("/")
    for path in _SIGNAL_PATHS.values():
        if base.endswith(path):
            base = base[: -len(path)]
            break
    return base + _SIGNAL_PATHS[signal]


# ─── Redaction — the never-export boundary ────────────────────────────


# Wire-name list of fields that MUST NOT appear in OTLP exports, no
# matter the profile. Centralized here so the boundary is one diff
# to audit. If a future event type adds a new sensitive field,
# adding it to this list is the only required guard.
#
# Categories:
#   - PII / customer IP: tool_args, prompts, prompt_summary,
#     input_summary, outcome, intent_objective, raw error messages
#     with structured payloads
#   - Watchlight IP: baseline statistics, drift scores, raw ABR
#     numeric score, FSM internal state, policy match internals
#   - Security-internal: failed-auth thresholds, kind-mismatch
#     internals
_NEVER_EXPORT_PAYLOAD_KEYS: frozenset = frozenset(
    {
        # Tool / LLM call content
        "tool_args",
        "tool_input",
        "input_summary",
        "prompt_summary",
        "prompts",
        "messages",
        "input_str",
        # Cognitive content
        "outcome",
        "intent_objective",
        "rationale",
        "log",
        # Drift / detection internals
        "baseline_id",
        "baseline_signature",
        "drift_score",
        "jsd_score",
        "mann_whitney_p",
        "tool_freq_dist",
        "event_ngram_dist",
        # ABR / scoring internals (numeric score; tier label IS
        # exported via wl.authority_class)
        "blast_radius_score",
        "abr_inputs",
        "abr_computed_at",
        # Policy internals
        "policies_evaluated",
        "policies_matched",
        "determining_policy",
        "evaluation_ms",
        # Auth internals
        "lookup_hash",
        "pepper_version",
        "credential_signature",
    }
)


# Wire-name list of anomaly kinds that are security-internal —
# never exported regardless of profile. The customer-visible ones
# stay in the export path; these don't.
_NEVER_EXPORT_ANOMALY_KINDS: frozenset = frozenset(
    {
        "token.failed_auth.repeated",  # informs attackers via leaky log channels
        "token.kind_mismatch",  # internal mechanics; not customer-actionable
        "baseline.integrity_violation",  # platform-internal tamper detection
    }
)


def _redact_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Strip never-export fields from a canonical ExecutionEvent
    dict before any OTel signal is built from it.

    Returns a new dict; the input is not modified. The mutation-
    free pattern means the redactor is safe to call from any code
    path; the lineage emitter sees the original event unchanged.

    Implementation note: we recurse into the ``payload`` and
    ``metadata`` sub-dicts because some forbidden keys (like
    ``prompt_summary``) live inside metadata. Nested values are
    NOT stripped — only top-level keys in payload/metadata.
    Adding deeper redaction here would be a maintenance burden
    AND wouldn't help, because if you're stuffing PII into
    payload.input_summary.subfield.subfield, you've already
    broken the wire-shape conventions and the translator output
    will be malformed for other reasons.
    """
    if not isinstance(event, dict):
        return {}

    redacted = {k: v for k, v in event.items() if k != "payload" and k != "metadata"}

    payload = event.get("payload")
    if isinstance(payload, dict):
        redacted["payload"] = {
            k: v
            for k, v in payload.items()
            if k not in _NEVER_EXPORT_PAYLOAD_KEYS
        }

    metadata = event.get("metadata")
    if isinstance(metadata, dict):
        redacted["metadata"] = {
            k: v
            for k, v in metadata.items()
            if k not in _NEVER_EXPORT_PAYLOAD_KEYS
        }

    return redacted


# ─── Severity ordering for anomaly log filtering ──────────────────────


_SEVERITY_ORDER: Dict[str, int] = {
    "debug": 0,
    "info": 1,
    "low": 1,  # anomaly severity (expired_use_attempt is "low")
    "warn": 2,
    "warning": 2,
    "high": 3,
    "error": 3,
    "critical": 4,
    "fatal": 4,
}


#: A credential id the exporter accepts. Every pattern here is used with
#: ``fullmatch``: ``$`` would also accept a value ending in ``\n``.
_CREDENTIAL_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}", re.ASCII)
#: The credential kinds (the server's ``CredentialKind`` wire values).
_CREDENTIAL_KINDS = frozenset({"plugin", "service"})
_ASN_MAX = 4_294_967_295
#: ``failure_count`` is a u32 on the server.
_FAILURE_COUNT_MAX = 4_294_967_295

#: The EXPORTABLE anomaly kinds: the only event types that become a log.
#: The server's customer-visible credential anomaly kinds and its agent
#: drift kinds. Its other two credential kinds
#: (:data:`_NEVER_EXPORT_ANOMALY_KINDS`) and any other ``token.``,
#: ``agent.`` or ``policy.`` event type export nothing.
_ANOMALY_LOG_KINDS: frozenset = frozenset(
    {
        "token.geo_shift",
        "token.revoked_use_attempt",
        "token.expired_use_attempt",
        "token.tenant_mismatch",
        "token.cross_tenant_session",
        "agent.goal_drift",
        "agent.behavior_outlier",
        "agent.subagent_intent_drift",
        "agent.plan_act_mismatch",
    }
)

#: A run attribute (an id, ``source`` or ``authority_class``) the exporter
#: accepts. A value that fails is dropped, never cut.
_RUN_ATTR_RE = re.compile(r"[A-Za-z0-9_.:@/-]{1,128}", re.ASCII)
#: An error code (``wl.error.code``) the exporter accepts; any other value
#: is exported as :data:`_UNKNOWN_ERROR_CODE`.
_ERROR_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}", re.ASCII)
_UNKNOWN_ERROR_CODE = "unknown_error"
#: A resource, path, principal or model name: printable ASCII with no
#: space, at most 512 characters. Any other value is dropped.
_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,512}", re.ASCII)
#: An HTTP method.
_HTTP_METHOD_RE = re.compile(r"[A-Za-z]{1,16}", re.ASCII)
#: The server's authority classes: the ``authority_class`` metric label
#: takes one of these, else :data:`_OTHER_LABEL`.
_AUTHORITY_CLASSES = frozenset({"Constrained", "Standard", "Elevated", "Custodial"})
_OTHER_LABEL = "other"


#: The largest integer the exporter exports (a signed 64-bit attribute).
_INT_MAX = 2**63 - 1


def _plain_str(value: Any) -> Optional[str]:
    """``value`` as a plain ``str`` (through ``str.__str__``, so a
    subclass's own methods never run), or None when it is not a str.
    Never raises."""
    try:
        if isinstance(value, str):
            return str.__str__(value)
    except Exception:  # noqa: BLE001 - a hostile value is dropped
        pass
    return None


def _run_attr(value: Any) -> Optional[str]:
    """``value`` as a run attribute when it is an identifier that matches
    :data:`_RUN_ATTR_RE`, else None. Accepted: a str (read as a plain
    str), a plain ``int`` in 0..2**63-1, and a plain ``uuid.UUID``; any
    other type (an int or UUID subclass included) is dropped. Never
    raises."""
    try:
        if type(value) is int:
            text = int.__repr__(value) if 0 <= value <= _INT_MAX else None
        elif type(value) is uuid.UUID:
            text = str(value)
        else:
            text = _plain_str(value)
        if text is not None and _RUN_ATTR_RE.fullmatch(text):
            return text
    except Exception:  # noqa: BLE001 - a hostile value is dropped
        pass
    return None


def _bounded_int(value: Any) -> Optional[int]:
    """``value`` as an int when it is a plain ``int``, or a finite
    ``float``, in 0..2**63-1; else None (a bool, a str, NaN, infinity and
    any subclass included). Never raises."""
    try:
        if type(value) is int:
            return value if 0 <= value <= _INT_MAX else None
        if type(value) is float and math.isfinite(value) and 0 <= value <= _INT_MAX:
            return int(value)
    except Exception:  # noqa: BLE001 - a hostile value is dropped
        pass
    return None


def _token(value: Any) -> Optional[str]:
    """``value`` (as a plain str) when it matches :data:`_TOKEN_RE`, else
    None."""
    text = _plain_str(value)
    if text is not None and _TOKEN_RE.fullmatch(text):
        return text
    return None


def _is_child_label(value: Any) -> bool:
    """True when ``value`` is a valid sub-agent label (the rule
    ``spawn_subagent`` enforces)."""
    from .root_identity import validate_child_label

    text = _plain_str(value)
    if text is None:
        return False
    try:
        validate_child_label(text)
    except ValueError:
        return False
    return True


def _error_code(value: Any) -> str:
    """``value`` when it is an identifier of at most 128 characters,
    else :data:`_UNKNOWN_ERROR_CODE`."""
    text = _plain_str(value)
    if text is not None and _ERROR_CODE_RE.fullmatch(text):
        return text
    return _UNKNOWN_ERROR_CODE


def _present(value: Any) -> bool:
    """True unless ``value`` is None, False or empty (an empty str, a
    zero). Calls none of the value's own methods, so it never raises."""
    if value is None or value is False:
        return False
    if type(value) is int:
        return value != 0
    if isinstance(value, str):
        return str.__len__(value) > 0
    return True


def _source_label(value: Any) -> str:
    """The ``source`` metric label: the value when it is an identifier,
    else :data:`_OTHER_LABEL`."""
    return _run_attr(value) or _OTHER_LABEL


def _authority_class_label(value: Any) -> str:
    """The ``authority_class`` metric label: a known authority class,
    else :data:`_OTHER_LABEL`."""
    return _authority_class(value) or _OTHER_LABEL


def _authority_class(value: Any) -> Optional[str]:
    """``value`` when it is one of :data:`_AUTHORITY_CLASSES`, else None."""
    text = _plain_str(value)
    return text if text is not None and text in _AUTHORITY_CLASSES else None


def _plain_int(value: Any) -> Optional[int]:
    """``value`` when it is a plain ``int`` (not a bool or a subclass)."""
    return value if type(value) is int else None


def _anomaly_identifier_attrs(payload: Dict[str, Any]) -> Dict[str, str]:
    """The identifiers an anomaly log exports, each only when well-formed:
    ``credential_id`` (an identifier of at most 128 characters),
    ``credential_kind`` (a known kind), ``asn`` and ``prior_asn`` (an int
    in 0..4294967295) and ``failure_count`` (an int in 0..4294967295). A value
    that fails its check is dropped, never cut or replaced. The client IP,
    the user agent, the ASN's organisation, the description and any other
    key are never exported."""
    attrs: Dict[str, str] = {}
    credential_id = payload.get("credential_id")
    if isinstance(credential_id, str) and _CREDENTIAL_ID_RE.fullmatch(credential_id):
        attrs["wl.anomaly.credential_id"] = credential_id
    credential_kind = payload.get("credential_kind")
    if isinstance(credential_kind, str) and credential_kind in _CREDENTIAL_KINDS:
        attrs["wl.anomaly.credential_kind"] = credential_kind
    for key in ("asn", "prior_asn"):
        asn = _plain_int(payload.get(key))
        if asn is not None and 0 <= asn <= _ASN_MAX:
            attrs[f"wl.anomaly.{key}"] = str(asn)
    failure_count = _plain_int(payload.get("failure_count"))
    if failure_count is not None and 0 <= failure_count <= _FAILURE_COUNT_MAX:
        attrs["wl.anomaly.failure_count"] = str(failure_count)
    return attrs


def _known_severity(value: Any) -> Optional[str]:
    """``value`` as one of the known levels (the keys of
    :data:`_SEVERITY_ORDER`, any case), else None."""
    text = _plain_str(value)
    if text is not None and len(text) <= 32:
        folded = text.strip().lower()
        if folded in _SEVERITY_ORDER:
            return folded
    return None


def _anomaly_passes_floor(anomaly_severity: str, floor: str) -> bool:
    """True iff the anomaly's severity is at or above the
    configured floor for the GOVERNANCE profile."""
    a = _SEVERITY_ORDER.get((anomaly_severity or "").lower(), 1)
    f = _SEVERITY_ORDER.get((floor or "info").lower(), 1)
    return a >= f


# ─── Translation: ExecutionEvent → OTel signal kind ────────────────────


def _event_otel_kind(event: Dict[str, Any]) -> str:
    """Classify a (redacted) canonical event by which OTel signal
    kind it produces.

    Returns one of:
      * ``"span_root"``     — execution_started / completed / failed (the
                              run's lifecycle: the root span and
                              ``agent.started`` under it)
      * ``"span_child"``    — tool_call_observed, api_request_observed,
                              and the sub-agent spawn event
      * ``"span_event"``    — policy_decision_made (a ``policy.decision`` span)
      * ``"plan"``          — plan_observed (a ``plan.observed`` span)
      * ``"span_and_log"``  — execution_quarantined (a span, plus a log
                              under GOVERNANCE)
      * ``"log"``           — anomaly events of a known kind
                              (:data:`_ANOMALY_LOG_KINDS`, severity-gated)
      * ``"none"``          — emitted by lineage but NOT by OTLP
                              (e.g. internal drift signals)
    """
    event_type = event.get("event_type", "")
    if event_type in ("execution_started", "execution_completed", "execution_failed"):
        return "span_root"
    if event_type in ("tool_call_observed", "api_request_observed", _wire.EVENT_SPAWN_OBSERVED):
        return "span_child"
    if event_type == "policy_decision_made":
        return "span_event"
    if event_type == "plan_observed":
        return "plan"
    if event_type == "execution_quarantined":
        return "span_and_log"
    if event_type in _ANOMALY_LOG_KINDS:
        return "log"
    return "none"


# ─── Allow-listed attributes: intent, plan, quarantine ─────────────────
#
# These read only the fields named here. Nothing else on the payload is
# copied, so a field added to the wire later is never exported by accident.

#: A plan tool name the exporter accepts (the plan_observed wire rule).
_PLAN_TOOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)
#: At most this many plan tool names are exported, each at most
#: :data:`PLAN_TOOL_EXPORT_MAX_CHARS` characters.
PLAN_TOOLS_EXPORT_MAX: int = 32
PLAN_TOOL_EXPORT_MAX_CHARS: int = 64
#: ``goal_id`` is exported only when it looks like an identifier.
_GOAL_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}", re.ASCII)

_PLAN_KINDS = frozenset(k.value for k in PlanKind)
_INTENT_PROVENANCES = frozenset(p.value for p in IntentProvenance)
_BUILTIN_INTENT_CATEGORIES = frozenset(INTENT_CATEGORIES)

#: The fixed status description of an ``agent.failed`` span.
_FAILED_STATUS_DESCRIPTION = "execution_failed"

#: Severity of the quarantine log, and its fixed body.
_QUARANTINE_SEVERITY = "high"
_QUARANTINE_BODY = "execution_quarantined"


def _intent_attrs(payload: Dict[str, Any]) -> Dict[str, Any]:
    """``wl.intent.category`` (a built-in category, ``custom`` for a
    custom one, else ``unknown``), ``wl.intent.provenance`` (the enum
    value, else ``unknown``) and ``wl.goal_id`` when it is an identifier.
    Never the objective, and never a custom category's name."""
    category = payload.get("intent_category")
    if isinstance(category, str) and category.strip() in _BUILTIN_INTENT_CATEGORIES:
        category_attr = category.strip()
    elif (isinstance(category, dict) and "custom" in category) or (
        isinstance(category, str) and category.strip().startswith("custom:")
    ):
        category_attr = "custom"
    else:
        category_attr = "unknown"
    provenance = payload.get("intent_provenance")
    if isinstance(provenance, enum.Enum):
        provenance = provenance.value
    attrs: Dict[str, Any] = {
        "wl.intent.category": category_attr,
        "wl.intent.provenance": provenance if provenance in _INTENT_PROVENANCES else "unknown",
    }
    goal_id = payload.get("goal_id")
    if isinstance(goal_id, str) and _GOAL_ID_RE.fullmatch(goal_id):
        attrs["wl.goal_id"] = goal_id
    return attrs


#: The event types the exporter knows; any other is ``<other>`` in its
#: own debug log.
_KNOWN_EVENT_TYPES: frozenset = frozenset(
    {
        "execution_started",
        "execution_completed",
        "execution_failed",
        "tool_call_observed",
        "api_request_observed",
        _wire.EVENT_SPAWN_OBSERVED,
        "policy_decision_made",
        "plan_observed",
        "execution_quarantined",
    }
) | _ANOMALY_LOG_KINDS | _NEVER_EXPORT_ANOMALY_KINDS


def _event_type_for_log(event: Any) -> str:
    """The event's type when it is a known one, else ``<other>``. Never
    raises."""
    try:
        event_type = _plain_str(event.get("event_type")) if isinstance(event, dict) else None
        if event_type is not None and event_type in _KNOWN_EVENT_TYPES:
            return event_type
    except Exception:  # noqa: BLE001
        pass
    return "<other>"


def _plan_kind(payload: Dict[str, Any]) -> str:
    kind = payload.get("plan_kind")
    if isinstance(kind, enum.Enum):
        kind = kind.value
    return kind if kind in _PLAN_KINDS else "unknown"


def _plan_attrs(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The plan's kind, its true tool count, and its tool names: valid
    names only, duplicates removed in order, at most
    :data:`PLAN_TOOLS_EXPORT_MAX`, each cut to
    :data:`PLAN_TOOL_EXPORT_MAX_CHARS`. ``wl.plan.tools_truncated`` is
    True when a name was dropped as invalid, the list was capped, or a
    name was cut. Never the rationale."""
    raw = payload.get("intended_tools")
    names = list(raw) if isinstance(raw, (list, tuple)) else []
    truncated = False
    seen = set()
    tools: List[str] = []
    for name in names:
        if not isinstance(name, str) or not _PLAN_TOOL_RE.fullmatch(name):
            truncated = True
            continue
        if name in seen:
            continue
        seen.add(name)
        tools.append(name)
    if len(tools) > PLAN_TOOLS_EXPORT_MAX:
        tools = tools[:PLAN_TOOLS_EXPORT_MAX]
        truncated = True
    cut = []
    for name in tools:
        if len(name) > PLAN_TOOL_EXPORT_MAX_CHARS:
            name = name[:PLAN_TOOL_EXPORT_MAX_CHARS]
            truncated = True
        cut.append(name)
    return {
        "wl.plan.kind": _plan_kind(payload),
        "wl.plan.tool_count": len(names),
        "wl.plan.tools": cut,
        "wl.plan.tools_truncated": truncated,
    }


def _quarantine_trigger(payload: Dict[str, Any]) -> str:
    model_version = payload.get("model_version")
    return "anomaly_model" if isinstance(model_version, str) and model_version.strip() else "policy"


def _quarantine_attrs(payload: Dict[str, Any]) -> Dict[str, Any]:
    """``wl.quarantine.trigger`` and ``wl.quarantine.severity`` only:
    never the reason, the policy, the score, the threshold or the
    contributing features."""
    return {
        "wl.quarantine.trigger": _quarantine_trigger(payload),
        "wl.quarantine.severity": _QUARANTINE_SEVERITY,
    }


# ─── Trace shape: derived ids, times, labels ───────────────────────────
#
# Every id is derived from the event, so any process, any batch and any
# export order computes the same trace for a run, with no per-run state.

_TRACE_ID_DOMAIN = b"wl-otlp-trace-v1\x00"
_ROOT_SPAN_ID_DOMAIN = b"wl-otlp-root-v1\x00"
_SPAN_ID_DOMAIN = b"wl-otlp-span-v1\x00"

#: A span's duration is clamped to this many milliseconds (7 days).
MAX_SPAN_DURATION_MS: int = 7 * 24 * 60 * 60 * 1000

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _derived_id(domain: bytes, value: str, nbytes: int) -> int:
    """The first ``nbytes`` of ``sha256(domain + value)`` as an integer;
    1 when that is zero (zero is the invalid id in OpenTelemetry)."""
    digest = hashlib.sha256(domain + value.encode("utf-8", "surrogatepass")).digest()
    return int.from_bytes(digest[:nbytes], "big") or 1


def _ids(execution_id: str) -> Tuple[int, int]:
    """The trace id and the root span id of the run ``execution_id``."""
    return (
        _derived_id(_TRACE_ID_DOMAIN, execution_id, 16),
        _derived_id(_ROOT_SPAN_ID_DOMAIN, execution_id, 8),
    )


def _span_id_for(event_id: str) -> int:
    """The span id of the span built from the event ``event_id``."""
    return _derived_id(_SPAN_ID_DOMAIN, event_id, 8)


def _id_field(event: Dict[str, Any], key: str) -> Optional[str]:
    value = event.get(key)
    return value if isinstance(value, str) and value else None


def _timestamp_ns(value: Any) -> Optional[int]:
    """The envelope ``timestamp`` in nanoseconds since the epoch, or None
    when it is missing or malformed. A time with no offset is UTC."""
    try:
        if isinstance(value, datetime):
            moment = value
        elif isinstance(value, str) and value.strip():
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        else:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        delta = moment - _EPOCH
    except (ValueError, TypeError, OverflowError):
        return None
    ns = (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
    return ns if ns > 0 else None


def _duration_ms(value: Any) -> Optional[int]:
    """A span's length: ``value`` when it is a plain ``int`` of 0 or more
    (not a bool or a subclass), else None. :func:`_span_times` clamps it;
    it is never exported as a number (attributes and histogram points use
    :func:`_bounded_int`)."""
    if type(value) is not int or value < 0:
        return None
    return value


def _span_times(event: Dict[str, Any], duration_ms: Optional[int]) -> Tuple[int, int]:
    """The (start, end) of a span, in nanoseconds. The end is the event's
    ``timestamp``; the start is ``duration_ms`` (clamped to
    :data:`MAX_SPAN_DURATION_MS`) before it, or the end itself without a
    duration. A malformed timestamp gives a zero-length span at the time
    of export: timing never comes from the order of export."""
    end = _timestamp_ns(event.get("timestamp"))
    if end is None:
        now = time.time_ns()
        return now, now
    if not duration_ms:
        return end, end
    length = min(duration_ms, MAX_SPAN_DURATION_MS) * 1_000_000
    return max(0, end - length), end


#: The decisions ``wl.authz.requests`` counts.
_DECISION_LABELS = ("Allow", "Deny", "needs_approval")
#: The decision of a call with no readable decision.
_NO_DECISION = "none"


def _decision_label(value: Any) -> str:
    """``Allow``, ``Deny``, ``needs_approval`` or ``none``: the closed set
    of the ``decision`` metric label, ``wl.tool.decision`` and
    ``wl.policy.decision``. Matching ignores case, surrounding space and
    ``_``: ``needs_approval``, ``NeedsApproval`` and ``needsapproval`` are
    all ``needs_approval``. Any other value is ``none``."""
    try:
        if isinstance(value, enum.Enum):
            value = value.value
    except Exception:  # noqa: BLE001 - a hostile value is no decision
        return _NO_DECISION
    text = _plain_str(value)
    if text is not None and len(text) <= 32:
        folded = text.strip().lower().replace("_", "")
        if folded == "allow":
            return "Allow"
        if folded == "deny":
            return "Deny"
        if folded == "needsapproval":
            return "needs_approval"
    return _NO_DECISION


def _phase(event: Dict[str, Any]) -> Optional[str]:
    """``metadata.phase``, read as a classifier only (never exported)."""
    metadata = event.get("metadata")
    if isinstance(metadata, dict):
        phase = metadata.get("phase")
        if isinstance(phase, str):
            return phase
    return None


def _make_id_generator() -> Any:
    """An OpenTelemetry id generator that returns the ids the exporter
    derived for the span being started, and random ids otherwise.

    The exporter sets the pending ids on its own thread right before the
    synchronous ``start_span`` call and clears them in a ``finally``."""
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

    class _WlIdGenerator(RandomIdGenerator):
        def __init__(self) -> None:
            self._pending = threading.local()

        def set_pending(self, trace_id: Optional[int], span_id: Optional[int]) -> None:
            self._pending.trace_id = trace_id
            self._pending.span_id = span_id

        def clear_pending(self) -> None:
            self._pending.trace_id = None
            self._pending.span_id = None

        def pending(self) -> Tuple[Optional[int], Optional[int]]:
            return (
                getattr(self._pending, "trace_id", None),
                getattr(self._pending, "span_id", None),
            )

        def generate_trace_id(self) -> int:
            trace_id = getattr(self._pending, "trace_id", None)
            return trace_id if trace_id else super().generate_trace_id()

        def generate_span_id(self) -> int:
            span_id = getattr(self._pending, "span_id", None)
            return span_id if span_id else super().generate_span_id()

        def is_trace_id_random(self) -> bool:
            # A derived trace id is a hash, not a random id.
            return not getattr(self._pending, "trace_id", None)

    return _WlIdGenerator()


# ─── Exporter ──────────────────────────────────────────────────────────


class WatchlightOtlpExporter:
    """Translates Watchlight canonical execution events into
    OpenTelemetry signals (spans, metrics, logs) and exports them
    via the OTel SDK to the customer's collector.

    **Always best-effort**: export failures never propagate to the
    request path. The underlying Watchlight lineage stream is
    completely independent — a failing OTLP export does NOT mean
    a missing audit row.

    Construction:

        exporter = WatchlightOtlpExporter.from_env()   # one per process
        # or explicitly:
        exporter = WatchlightOtlpExporter(OtlpConfig(...))

    A governed run publishes through :func:`publish_and_export`, which
    exports a batch only once the backend accepted it.

    The OpenTelemetry SDK is an optional dependency. If it's not
    installed (``pip install 'watchlight-agent-sdk[otlp]'`` to get it),
    construction with a non-OFF profile raises a clear ImportError
    at startup rather than silently failing later. A non-OFF profile
    with no endpoint raises
    :class:`~watchlight_core.errors.OtlpConfigurationError`.

    Each exporter remembers the ``event_id`` of the last
    :data:`DEDUPE_CAPACITY` events it exported and skips an event it
    has already seen, so a batch that reaches it twice (a plugin's own
    export and the run handle's) is exported once. An event without an
    ``event_id`` is always exported.
    """

    #: How many recent ``event_id`` values each exporter remembers.
    DEDUPE_CAPACITY: int = 4096

    #: How many recent runs each exporter remembers having emitted a root
    #: span for. A terminal event of a run still remembered becomes a
    #: zero-length child; past this bound a second root can appear.
    ROOT_CAPACITY: int = 4096

    _from_env_lock = threading.Lock()
    _from_env_instance: Optional["WatchlightOtlpExporter"] = None

    def __init__(self, config: OtlpConfig):
        self._config = config
        self._tracer = None
        self._meter = None
        self._logger = None
        self._tracer_provider: Any = None
        self._meter_provider: Any = None
        self._logger_provider: Any = None
        self._counters: Dict[str, Any] = {}
        self._histograms: Dict[str, Any] = {}
        self._seen: "OrderedDict[str, None]" = OrderedDict()
        self._seen_lock = threading.Lock()
        # Runs whose root span this exporter emitted (bounded LRU).
        self._roots: "OrderedDict[str, None]" = OrderedDict()
        self._roots_lock = threading.Lock()
        self._id_generator: Any = None
        # Flush state: one flush in flight at most, and a cool-down after
        # one that failed or ran past its bound.
        self._flush_lock = threading.Lock()
        self._flush_inflight = False
        self._flush_dirty = False
        self._flush_retry_at = 0.0
        self._flush_backoff_s = 0.0
        self._clock = time.monotonic
        _LIVE_EXPORTERS.add(self)

        if not config.is_enabled():
            logger.info("OTLP exporter disabled (profile=off)")
            return

        _validate_endpoint(config.endpoint, config.profile)

        # Defer SDK import until we actually need it. Lets
        # watchlight-core install cleanly without the OTel SDK
        # weight; only customers who opt into OTLP pay the cost.
        try:
            self._init_otel_sdk()
        except ImportError as exc:
            raise ImportError(
                "Watchlight OTLP export requires the OpenTelemetry SDK. "
                "Install with: pip install 'watchlight-agent-sdk[otlp]'"
            ) from exc

    @property
    def enabled(self) -> bool:
        """True when the profile is not ``off``."""
        return self._config.is_enabled()

    @classmethod
    def from_env(cls) -> "WatchlightOtlpExporter":
        """The process's exporter for the ``WL_OTLP_*`` environment.

        Built once per process (thread-safe) and returned on every later
        call. With ``WL_OTLP_PROFILE`` unset or ``off`` it is a disabled
        exporter, and OpenTelemetry is never imported.

        Raises :class:`~watchlight_core.errors.OtlpConfigurationError` for
        a profile with no ``WL_OTLP_ENDPOINT``, and :class:`ImportError`
        for a profile without the ``[otlp]`` extra. Nothing is cached
        after a raise, so every later call raises again.
        """
        instance = cls._from_env_instance
        if instance is not None:
            return instance
        with cls._from_env_lock:
            if cls._from_env_instance is None:
                cls._from_env_instance = cls(OtlpConfig.from_env())
            return cls._from_env_instance

    @classmethod
    def _reset_from_env(cls) -> None:
        """Forget the process's environment exporter, and a failed build
        of it (for tests)."""
        global _env_build_failed
        with cls._from_env_lock:
            cls._from_env_instance = None
            _env_build_failed = None

    def _reset_flush_state_after_fork(self) -> None:
        """In a forked child, the parent's flush thread does not exist:
        clear the in-flight flag and the cool-down, with fresh locks (the
        parent's may have been held when it forked)."""
        self._flush_lock = threading.Lock()
        self._seen_lock = threading.Lock()
        self._roots_lock = threading.Lock()
        self._flush_inflight = False
        self._flush_retry_at = 0.0
        self._flush_backoff_s = 0.0

    def _init_otel_sdk(self) -> None:
        """Build the OTel TracerProvider, MeterProvider, and
        LoggerProvider. Wires the OTLP exporter for each signal
        type the active profile requires.

        OTel Python's log API stabilized in 2025 but the import
        paths still live under ``_logs`` (note leading underscore).
        We import logs imports lazily inside the log-emission code
        path to keep this method resilient if the customer's
        OTel SDK version lacks the log API entirely — they'll
        still get spans + metrics."""
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

        endpoint = str(self._config.endpoint)

        # Resource: identifies "this is Watchlight signal data" plus
        # any operator-supplied tags.
        resource_attrs = {
            "service.name": "watchlight",
            "service.namespace": "watchlight.ai",
            **self._config.resource_attributes,
        }
        resource = Resource.create(resource_attrs)

        # ── Spans ──
        if self._config.profile.includes_spans():
            sampler = TraceIdRatioBased(self._config.sample_rate)
            self._id_generator = _make_id_generator()
            tracer_provider = TracerProvider(
                resource=resource, sampler=sampler, id_generator=self._id_generator
            )
            span_exporter = OTLPSpanExporter(
                endpoint=_signal_endpoint(endpoint, "traces"),
                timeout=self._export_timeout_s(),
                headers=self._config.headers,
            )
            tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
            self._tracer_provider = tracer_provider
            self._tracer = tracer_provider.get_tracer("watchlight")

        # ── Metrics ──
        if self._config.profile.includes_metrics():
            metric_exporter = OTLPMetricExporter(
                endpoint=_signal_endpoint(endpoint, "metrics"),
                timeout=self._export_timeout_s(),
                headers=self._config.headers,
            )
            metric_reader = PeriodicExportingMetricReader(metric_exporter)
            meter_provider = MeterProvider(
                resource=resource, metric_readers=[metric_reader]
            )
            self._meter_provider = meter_provider
            self._meter = meter_provider.get_meter("watchlight")
            self._setup_metric_instruments()

        # ── Logs (anomaly events) ──
        if self._config.profile.includes_anomaly_logs():
            try:
                from opentelemetry.exporter.otlp.proto.http._log_exporter import (
                    OTLPLogExporter,
                )
                from opentelemetry.sdk._logs import LoggerProvider
                from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

                log_exporter = OTLPLogExporter(
                    endpoint=_signal_endpoint(endpoint, "logs"),
                    timeout=self._export_timeout_s(),
                    headers=self._config.headers,
                )
                logger_provider = LoggerProvider(resource=resource)
                logger_provider.add_log_record_processor(
                    BatchLogRecordProcessor(log_exporter)
                )
                self._logger_provider = logger_provider
                self._logger = logger_provider.get_logger("watchlight.anomaly")
            except ImportError as exc:  # OTel log API not present in this SDK version
                logger.warning(
                    "OTLP governance profile selected but OpenTelemetry log API "
                    "is unavailable in this SDK version (%s). Spans + metrics will "
                    "still export; anomaly logs will be skipped. Upgrade "
                    "opentelemetry-sdk to enable log export.",
                    exc,
                )
                self._logger = None

    def _setup_metric_instruments(self) -> None:
        """Pre-create the metric instruments. Recording into a
        non-existent instrument is silent in the OTel SDK; pre-
        creating them at startup means a typo in the recording
        call surfaces as an AttributeError instead."""
        if self._meter is None:
            return
        self._counters["authz_requests"] = self._meter.create_counter(
            name="wl.authz.requests",
            description=(
                "Governance decisions on tool and model calls, counted from each "
                "call's decision record (an unphased or `started` event)."
            ),
            unit="1",
        )
        self._counters["tool_calls"] = self._meter.create_counter(
            name="wl.tool.calls",
            description="Tool invocations observed",
            unit="1",
        )
        self._counters["lineage_events"] = self._meter.create_counter(
            name="wl.lineage.events_published",
            description="Execution events published from plugins",
            unit="1",
        )
        self._counters["quarantine_events"] = self._meter.create_counter(
            name="wl.quarantine.events",
            description="Runs quarantined, by trigger",
            unit="1",
        )
        self._counters["plan_events"] = self._meter.create_counter(
            name="wl.plan.events",
            description="Plans observed, by plan kind",
            unit="1",
        )
        # Registered but never recorded: no event carries the decision's
        # latency (``evaluation_ms`` is never exported), and a value is
        # never made up.
        self._histograms["authz_duration_ms"] = self._meter.create_histogram(
            name="wl.authz.duration_ms",
            description="Authorization decision latency",
            unit="ms",
        )
        self._histograms["tool_duration_ms"] = self._meter.create_histogram(
            name="wl.tool.duration_ms",
            description="Tool invocation duration",
            unit="ms",
        )

    # ── Public API ──

    def export_events(self, events: List[Dict[str, Any]]) -> int:
        """Translate and export a batch of canonical execution
        events. Best-effort: failures logged at debug, no raises.

        Returns the count of events that produced an OTel signal
        (some events emit no signal under the active profile —
        e.g. an anomaly log under STANDARD profile). Used for
        observability / test assertions.

        An event whose ``event_id`` this exporter already exported (one
        of the last :data:`DEDUPE_CAPACITY`) is skipped. Every event is
        redacted by :func:`_redact_event` before any signal is built.
        """
        if not self._config.is_enabled() or not events:
            return 0
        emitted = 0
        for raw_event in events:
            try:
                if self._already_exported(raw_event):
                    continue
                redacted = _redact_event(raw_event)
                if self._export_one(redacted):
                    emitted += 1
                    self._flush_dirty = True
            except Exception as exc:  # noqa: BLE001 — best-effort
                # Never the exception text or a raw event type: either
                # could carry free text from the event.
                logger.debug(
                    "OTLP export skipped event %s due to %s",
                    _event_type_for_log(raw_event),
                    type(exc).__name__,
                )
        return emitted

    def _already_exported(self, event: Any) -> bool:
        """Record ``event``'s ``event_id``; True when it was already
        recorded. An event without a string ``event_id`` is never a
        duplicate."""
        event_id = event.get("event_id") if isinstance(event, dict) else None
        if not isinstance(event_id, str) or not event_id:
            return False
        with self._seen_lock:
            if event_id in self._seen:
                self._seen.move_to_end(event_id)
                return True
            self._seen[event_id] = None
            while len(self._seen) > self.DEDUPE_CAPACITY:
                self._seen.popitem(last=False)
        return False

    #: First cool-down after a flush fails or runs past its bound, in
    #: seconds; it doubles on each further failure up to the cap. A flush
    #: that succeeds clears it.
    FLUSH_BACKOFF_INITIAL_S: float = 30.0
    FLUSH_BACKOFF_MAX_S: float = 300.0

    def _export_timeout_s(self) -> float:
        try:
            value = float(self._config.export_timeout_s)
        except (TypeError, ValueError):
            value = 5.0
        return max(0.5, min(30.0, value))

    def _flush_failed_locked(self) -> None:
        """Start or lengthen the cool-down. Hold ``_flush_lock``."""
        if self._flush_backoff_s <= 0:
            self._flush_backoff_s = self.FLUSH_BACKOFF_INITIAL_S
        else:
            self._flush_backoff_s = min(self._flush_backoff_s * 2, self.FLUSH_BACKOFF_MAX_S)
        self._flush_retry_at = self._clock() + self._flush_backoff_s
        self._flush_dirty = True  # what was buffered may still be there

    def _begin_flush(
        self, timeout_s: float, on_done: Optional[Any] = None
    ) -> Optional[threading.Event]:
        """Start a flush on a daemon thread and return an event set when
        it ends, or ``None`` when no flush starts: the exporter is off,
        nothing was exported since the last flush that succeeded, a flush
        is still in flight, or the cool-down after a failed flush has not
        passed. Never more than one flush thread per exporter.

        ``on_done(ok)`` is called on the flush thread when it ends."""
        if not self._config.is_enabled():
            return None
        providers = [
            p
            for p in (self._tracer_provider, self._meter_provider, self._logger_provider)
            if p is not None
        ]
        if not providers:
            return None
        try:
            bound = max(0.0, float(timeout_s))
        except (TypeError, ValueError):
            bound = 2.0
        with self._flush_lock:
            if (
                self._flush_inflight
                or not self._flush_dirty
                or self._clock() < self._flush_retry_at
            ):
                return None
            self._flush_inflight = True
            self._flush_dirty = False
            attempt = {"penalised": False}
        done = threading.Event()

        def _run() -> None:
            ok = True
            deadline = time.monotonic() + bound
            for provider in providers:
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                try:
                    if provider.force_flush(timeout_millis=remaining_ms) is False:
                        ok = False
                except Exception as exc:  # noqa: BLE001 — best-effort
                    ok = False
                    logger.debug("OTLP flush failed: %s", type(exc).__name__)
            with self._flush_lock:
                self._flush_inflight = False
                if ok:
                    self._flush_backoff_s = 0.0
                    self._flush_retry_at = 0.0
                elif not attempt["penalised"]:
                    self._flush_failed_locked()
            done.ok = ok  # type: ignore[attr-defined]
            done.set()
            if on_done is not None:
                try:
                    on_done(ok)
                except Exception:  # noqa: BLE001 — best-effort
                    pass

        def _timed_out() -> None:
            """The caller stopped waiting: back off now, so later closes
            skip at once rather than each waiting out the bound."""
            with self._flush_lock:
                if self._flush_inflight and not attempt["penalised"]:
                    attempt["penalised"] = True
                    self._flush_failed_locked()

        done.timed_out = _timed_out  # type: ignore[attr-defined]
        try:
            threading.Thread(target=_run, name="watchlight-otlp-flush", daemon=True).start()
        except Exception as exc:  # noqa: BLE001 — best-effort
            with self._flush_lock:
                self._flush_inflight = False
                self._flush_failed_locked()
            logger.debug("OTLP flush not started: %s", type(exc).__name__)
            return None
        return done

    def flush(self, timeout_s: float = 2.0) -> bool:
        """Push what the exporter has buffered to the receiver, waiting
        at most ``timeout_s`` seconds. Never raises.

        The flush runs on a daemon thread, so a receiver that does not
        answer holds the caller for ``timeout_s`` at most and never holds
        up the process's exit. At most one flush is in flight per
        exporter. After a flush that fails or runs past its bound, later
        flushes are skipped for a cool-down (30 seconds, doubling to 5
        minutes) or until the flush in flight succeeds, so a receiver
        that is down costs one wait, not one per call.

        True when there was nothing to flush or every provider flushed in
        time; False when the flush was skipped, failed or timed out.
        """
        if not self._config.is_enabled():
            return True
        with self._flush_lock:
            nothing_to_do = not self._flush_dirty and not self._flush_inflight
        if nothing_to_do:
            return True
        try:
            bound = max(0.0, float(timeout_s))
        except (TypeError, ValueError):
            bound = 2.0
        done = self._begin_flush(bound)
        if done is None:
            return False
        if not done.wait(bound):
            done.timed_out()  # type: ignore[attr-defined]
            logger.debug("OTLP flush did not finish within %.1fs", bound)
            return False
        return bool(getattr(done, "ok", False))

    def _export_one(self, event: Dict[str, Any]) -> bool:
        """Export one redacted event. Returns True if a signal
        was emitted under the active profile."""
        kind = _event_otel_kind(event)
        if kind == "none":
            return False

        # The metric (counter) is recorded whether or not a span or log
        # follows, so the METRICS profile gets its counters. Each emitter
        # below checks its own provider.
        recorded = False
        if self._meter is not None:
            recorded = self._record_metrics(event)

        emitted = False
        if kind == "span_root":
            emitted = self._emit_root_span(event)
        elif kind == "span_child":
            emitted = self._emit_child_span(event)
        elif kind == "span_event":
            emitted = self._emit_span_event(event)
        elif kind == "plan":
            emitted = self._emit_plan(event)
        elif kind == "span_and_log":
            emitted = self._emit_quarantine(event)
        elif kind == "log":
            emitted = self._emit_anomaly_log(event)
        return emitted or recorded

    # ── Span emission ──
    #
    # Each span is started with ``start_span`` and an explicit context and
    # ended at once with an explicit end time. None ever becomes the
    # current span, and none is parented to a span the process has open
    # (the customer's own, say): a run's root has an empty context, and
    # every other span's parent is the run's derived root.

    def _claim_root(self, execution_id: str) -> bool:
        """True when this is the first root span for ``execution_id`` (of
        the last :data:`ROOT_CAPACITY` runs), recording it."""
        with self._roots_lock:
            if execution_id in self._roots:
                self._roots.move_to_end(execution_id)
                return False
            self._roots[execution_id] = None
            while len(self._roots) > self.ROOT_CAPACITY:
                self._roots.popitem(last=False)
        return True

    def _release_root(self, execution_id: str) -> None:
        with self._roots_lock:
            self._roots.pop(execution_id, None)

    @staticmethod
    def _parent_links(event: Dict[str, Any]) -> List[Any]:
        """A link to the parent run's root span, from the envelope
        ``parent_execution_id``. Links carry no attributes."""
        parent = _id_field(event, "parent_execution_id")
        if parent is None or parent == _id_field(event, "execution_id"):
            return []
        from opentelemetry.trace import Link, SpanContext, TraceFlags

        trace_id, root_span_id = _ids(parent)
        return [
            Link(
                SpanContext(
                    trace_id,
                    root_span_id,
                    is_remote=True,
                    trace_flags=TraceFlags(TraceFlags.SAMPLED),
                )
            )
        ]

    def _emit_span(
        self,
        name: str,
        event: Dict[str, Any],
        attrs: Dict[str, Any],
        *,
        root: bool,
        duration_ms: Optional[int] = None,
        links: Sequence[Any] = (),
        status: Any = None,
    ) -> Any:
        """Start and end one span for ``event``; returns the span.

        ``root``: the run's root span, with the trace id and span id
        derived from the event's ``execution_id``. Otherwise a child of
        that root, with its span id derived from the event's ``event_id``.
        An event with no ``execution_id`` gets a root span with random ids.
        """
        from opentelemetry import context as otel_context
        from opentelemetry import trace as otel_trace

        execution_id = _id_field(event, "execution_id")
        event_id = _id_field(event, "event_id")
        start_ns, end_ns = _span_times(event, duration_ms)
        pending_trace: Optional[int] = None
        pending_span: Optional[int] = None
        context = otel_context.Context()  # empty: never the current span
        if execution_id is None:
            pending_span = _span_id_for(event_id) if event_id else None
        elif root:
            pending_trace, pending_span = _ids(execution_id)
        else:
            trace_id, root_span_id = _ids(execution_id)
            parent = otel_trace.NonRecordingSpan(
                otel_trace.SpanContext(
                    trace_id,
                    root_span_id,
                    is_remote=True,
                    trace_flags=otel_trace.TraceFlags(otel_trace.TraceFlags.SAMPLED),
                )
            )
            context = otel_trace.set_span_in_context(parent, otel_context.Context())
            pending_span = _span_id_for(event_id) if event_id else None

        generator = self._id_generator
        if generator is not None:
            generator.set_pending(pending_trace, pending_span)
        try:
            span = self._tracer.start_span(  # type: ignore[union-attr]
                name,
                context=context,
                attributes=attrs,
                links=list(links) or None,
                start_time=start_ns,
            )
        finally:
            if generator is not None:
                generator.clear_pending()
        if status is not None:
            span.set_status(status)
        span.end(end_time=end_ns)
        return span

    def _emit_root_span(self, event: Dict[str, Any]) -> bool:
        """The run's lifecycle events.

        * ``execution_completed`` / ``execution_failed``: the run's root
          span (``agent.completed`` / ``agent.failed``), ending at the
          event's timestamp and starting ``payload.duration_ms`` before
          it. Only the first one per run is the root; a later one is a
          zero-length child with its own name.
        * ``execution_started``: ``agent.started``, a zero-length child
          of the root carrying the intent attributes.

        A sub-agent's root and its ``agent.started`` link to the parent
        run's root. No root is ever made up: a run whose terminal event
        never arrives has no root span.
        """
        if self._tracer is None:
            return False
        from opentelemetry.trace import Status, StatusCode

        attrs = self._common_span_attrs(event)
        event_type = event.get("event_type", "")
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        span_name = f"agent.{event_type.replace('execution_', '')}"
        execution_id = _id_field(event, "execution_id")

        if event_type == "execution_started":
            attrs.update(_intent_attrs(payload))
            self._emit_span(
                span_name,
                event,
                attrs,
                root=execution_id is None,
                links=self._parent_links(event),
            )
            return True

        status = None
        if event_type == "execution_completed":
            # A missing count is 0; one that is not an int (or finite
            # float) in 0..2**63-1 is left out.
            for key in ("duration_ms", "actions_taken", "actions_denied"):
                raw = payload.get(key)
                count = _bounded_int(0 if raw is None else raw)
                if count is not None:
                    attrs[f"wl.execution.{key}"] = count
            status = Status(StatusCode.OK)
        elif event_type == "execution_failed":
            # ``error_type`` is the canonical field; ``error_code`` is
            # the legacy key some emitters used before the payload
            # shape was pinned — read both so events already in
            # flight from an older plugin still carry the category.
            # The status description is fixed text: ``payload.error`` is
            # free text (an exception message, say) and is never exported.
            # A code that is not an identifier of at most 128 characters
            # is exported as ``unknown_error``.
            error_code = payload.get("error_type") or payload.get("error_code")
            if error_code:
                attrs["wl.error.code"] = _error_code(error_code)
            status = Status(StatusCode.ERROR, description=_FAILED_STATUS_DESCRIPTION)

        duration = _duration_ms(payload.get("duration_ms"))
        if execution_id is None:
            self._emit_span(span_name, event, attrs, root=True, duration_ms=duration, status=status)
        elif self._claim_root(execution_id):
            try:
                self._emit_span(
                    span_name,
                    event,
                    attrs,
                    root=True,
                    duration_ms=duration,
                    links=self._parent_links(event),
                    status=status,
                )
            except BaseException:
                self._release_root(execution_id)
                raise
        else:
            # The run already has its root: a later terminal event is a
            # zero-length child.
            self._emit_span(span_name, event, attrs, root=False, status=status)
        return True

    def _emit_child_span(self, event: Dict[str, Any]) -> bool:
        if self._tracer is None:
            return False

        attrs = self._common_span_attrs(event)
        event_type = event.get("event_type", "")
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        duration: Optional[int] = None

        if event_type == "tool_call_observed":
            # The pre-call half of a two-phase tool call: its decision is
            # counted, but the call's one span is the completed event's.
            if _phase(event) == "started":
                return False
            tool = payload.get("tool", {})
            # Canonical ``ResourceRef`` carries the namespaced URI on
            # ``endpoint``; ``resource`` is the legacy flattened key some
            # emitters used before the payload shape was pinned. Read
            # both so in-flight events from an older plugin still land a
            # resource attribute. Same precedence as conformance
            # invariant 4.
            resource = (
                (tool.get("endpoint") or tool.get("resource"))
                if isinstance(tool, dict)
                else None
            )
            attrs["wl.tool.resource"] = _token(resource) or "unknown"
            action = payload.get("action", {})
            action_name = (
                _run_attr(action.get("action")) if isinstance(action, dict) else None
            )
            if isinstance(action, dict):
                attrs["wl.tool.action"] = action_name or ""
            if payload.get("decision"):
                attrs["wl.tool.decision"] = _decision_label(payload["decision"])
            tool_ms = _bounded_int(payload.get("duration_ms"))
            if tool_ms is not None:
                attrs["wl.tool.duration_ms"] = tool_ms
            duration = _duration_ms(payload.get("duration_ms"))
            span_name = f"tool.{action_name or 'invoke'}"
        elif event_type == "api_request_observed":
            resource_obj = payload.get("resource", {})
            resource = (
                (resource_obj.get("endpoint") or resource_obj.get("resource"))
                if isinstance(resource_obj, dict)
                else None
            )
            attrs["wl.api.resource"] = _token(resource) or "unknown"
            method = payload.get("method", "POST")
            if isinstance(method, str) and _HTTP_METHOD_RE.fullmatch(method):
                attrs["wl.api.method"] = method
            path = payload.get("path", "")
            attrs["wl.api.path"] = _token(path) or ""
            # OTel semantic convention for LLM calls
            metadata = event.get("metadata", {})
            model = _token(metadata.get("model")) if isinstance(metadata, dict) else None
            if model:
                attrs["gen_ai.request.model"] = model
                attrs["gen_ai.system"] = "watchlight"
            duration = _duration_ms(payload.get("duration_ms"))
            span_name = "api.request"
        elif event_type == _wire.EVENT_SPAWN_OBSERVED:
            attrs["wl.spawn.agent_id"] = _run_attr(payload.get("spawned_agent_id")) or ""
            attrs["wl.spawn.principal"] = _token(payload.get("spawned_principal")) or ""
            # A labelled sub-agent's label: evidence, set by the server.
            # Exported only when it is a valid child label.
            label = payload.get("spawned_label")
            if isinstance(label, str) and _is_child_label(label):
                attrs["wl.spawn.label"] = label
            span_name = "agent.spawn"
        else:
            return False

        self._emit_span(span_name, event, attrs, root=False, duration_ms=duration)
        return True

    def _emit_span_event(self, event: Dict[str, Any]) -> bool:
        """policy_decision_made → a zero-length ``policy.decision`` span,
        a child of the run's root."""
        if self._tracer is None:
            return False

        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        attrs = {
            "wl.policy.action": _token(payload.get("action")) or "",
            "wl.policy.resource": _token(payload.get("resource")) or "",
            "wl.policy.decision": _decision_label(payload.get("decision")),
        }
        # The decision's reason is free text and is never exported.
        span_attrs = {**self._common_span_attrs(event), **attrs}
        self._emit_span("policy.decision", event, span_attrs, root=False)
        return True

    def _emit_plan(self, event: Dict[str, Any]) -> bool:
        """plan_observed → a zero-length ``plan.observed`` span, a child
        of the run's root."""
        if self._tracer is None:
            return False

        payload = event.get("payload")
        attrs = {
            **self._common_span_attrs(event),
            **_plan_attrs(payload if isinstance(payload, dict) else {}),
        }
        self._emit_span("plan.observed", event, attrs, root=False)
        return True

    def _emit_quarantine(self, event: Dict[str, Any]) -> bool:
        """execution_quarantined → a zero-length ``agent.quarantine`` span
        with status ERROR (STANDARD+), and a log under GOVERNANCE at or
        above the anomaly floor, correlated with that span. Both carry
        only the allow-listed attributes."""
        payload = event.get("payload")
        attrs = {
            **self._common_span_attrs(event),
            **_quarantine_attrs(payload if isinstance(payload, dict) else {}),
        }
        emitted = False
        span = None
        if self._tracer is not None:
            from opentelemetry.trace import Status, StatusCode

            span = self._emit_span(
                "agent.quarantine",
                event,
                attrs,
                root=False,
                status=Status(StatusCode.ERROR, description=_QUARANTINE_BODY),
            )
            emitted = True
        if self._emit_anomaly_log(
            event,
            severity=_QUARANTINE_SEVERITY,
            body=_QUARANTINE_BODY,
            attrs=attrs,
            span=span,
        ):
            emitted = True
        return emitted

    # ── Log emission (anomalies) ──

    @staticmethod
    def _log_context(event: Dict[str, Any], span: Any = None) -> Any:
        """The trace context a log carries: ``span``'s, else the run's
        root (from the event's ``execution_id``), else none. Never the
        span the process has open."""
        from opentelemetry import context as otel_context
        from opentelemetry import trace as otel_trace

        if span is not None:
            return otel_trace.set_span_in_context(span, otel_context.Context())
        execution_id = _id_field(event, "execution_id")
        if execution_id is None:
            # An empty Context is falsy, and LogRecord replaces a falsy
            # context with the current one; the invalid span keeps it
            # non-empty and carries no trace.
            return otel_trace.set_span_in_context(otel_trace.INVALID_SPAN, otel_context.Context())
        trace_id, root_span_id = _ids(execution_id)
        root = otel_trace.NonRecordingSpan(
            otel_trace.SpanContext(
                trace_id,
                root_span_id,
                is_remote=True,
                trace_flags=otel_trace.TraceFlags(otel_trace.TraceFlags.SAMPLED),
            )
        )
        return otel_trace.set_span_in_context(root, otel_context.Context())

    def _emit_anomaly_log(
        self,
        event: Dict[str, Any],
        *,
        severity: Optional[str] = None,
        body: Optional[str] = None,
        attrs: Optional[Dict[str, Any]] = None,
        span: Any = None,
    ) -> bool:
        """Emit an anomaly log under GOVERNANCE, at or above the floor.

        With ``severity``, ``body`` and ``attrs`` given (the quarantine
        path), those are used as they are and nothing is read from the
        payload. The log carries the trace id and span id of ``span``, or
        of the run's root span."""
        if self._logger is None:
            return False
        fixed = severity is not None

        event_type = event.get("event_type", "")
        # Hard never-export filter — checked even though the kind
        # classifier didn't catch it. Defense in depth.
        if event_type in _NEVER_EXPORT_ANOMALY_KINDS:
            return False
        # Only a known anomaly kind becomes a log (the quarantine path
        # passes its own fixed body).
        if not fixed and event_type not in _ANOMALY_LOG_KINDS:
            return False

        # Severity filter against the configured floor.
        metadata = event.get("metadata") or {}
        payload = event.get("payload") or {}
        if severity is None:
            # Only a known level is used (and exported); any other value,
            # which could be free text, becomes the kind's default.
            default = _default_severity_for_anomaly(event_type)
            severity = (
                _known_severity(payload.get("severity"))
                or _known_severity(metadata.get("severity"))
                or default
            )
        if not _anomaly_passes_floor(severity, self._config.governance_anomaly_floor):
            return False

        try:
            from opentelemetry._logs import SeverityNumber  # noqa: F401
        except ImportError:
            return False
        try:
            # The API's LogRecord: the SDK's own was removed in the 1.4x
            # line (the [otlp] extra's floor), which left every anomaly log
            # silently unexported.
            from opentelemetry._logs import LogRecord
        except ImportError:
            try:
                from opentelemetry.sdk._logs import LogRecord  # older SDKs
            except ImportError:
                return False

        otel_severity = _severity_to_otel(severity)
        if fixed:
            attrs = dict(attrs or {})
        else:
            attrs = self._common_span_attrs(event)
        attrs["wl.anomaly.kind"] = event_type
        attrs["wl.anomaly.severity"] = severity
        if not fixed:
            # The credential identifiers belong to the credential kinds
            # only: a drift log carries the common attributes, its kind
            # and its severity, never a score, threshold or feature.
            if event_type.startswith("token."):
                attrs.update(_anomaly_identifier_attrs(payload))
            # The body is the event type: ``description`` is free text and
            # is never exported.
            body = event_type
        fields: Dict[str, Any] = {
            "body": str(body),
            "severity_number": otel_severity,
            "severity_text": severity,
            "attributes": attrs,
        }
        try:
            record = LogRecord(context=self._log_context(event, span), **fields)
        except TypeError:  # a LogRecord that takes no context
            record = LogRecord(**fields)
        self._logger.emit(record)
        return True

    # ── Metrics ──

    def _record_metrics(self, event: Dict[str, Any]) -> bool:
        """Increment counters and record histograms based on event
        type. Always runs when METRICS profile (or higher) is on.
        True when a metric was recorded.

        * ``wl.authz.requests``: governance decisions on tool and model
          calls, counted from each call's decision record (an unphased or
          ``started`` event): a tool call (``payload.decision``) or a model
          call (``metadata.decision``) that carries ``Allow``, ``Deny`` or
          ``needs_approval``. ``needs_approval`` is now its own
          ``decision`` value; it used to be ``none``. A later resolution
          of the approval (``Allow`` or ``Deny``) is counted again, because
          two decisions happened.
          A ``completed`` record is not counted.
        * ``wl.tool.calls`` and ``wl.tool.duration_ms``: a tool call whose
          ``metadata.phase`` is not ``started`` (one record per call); the
          duration only when ``payload.duration_ms`` is an int of 0 or
          more.
        * The ``decision`` label is ``Allow``, ``Deny``, ``needs_approval``
          or ``none``.
        * The ``source`` label is an identifier or ``other``; the
          ``authority_class`` label a known class or ``other``.
        * ``policy_decision_made`` records no metric: plugins cannot
          publish it, and counting it as well would count a decision twice.
        * ``wl.authz.duration_ms`` is never recorded.
        """
        event_type = event.get("event_type", "")
        labels = self._common_metric_labels(event)
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}

        if event_type in ("tool_call_observed", "api_request_observed"):
            phase = _phase(event)
            recorded = False
            if event_type == "tool_call_observed":
                decision = _decision_label(payload.get("decision"))
            else:
                metadata = event.get("metadata")
                decision = _decision_label(
                    metadata.get("decision") if isinstance(metadata, dict) else None
                )
            if decision in _DECISION_LABELS and phase != "completed":
                self._counters["authz_requests"].add(1, {**labels, "decision": decision})
                recorded = True
            if event_type == "tool_call_observed" and phase != "started":
                self._counters["tool_calls"].add(1, {**labels, "decision": decision})
                duration = _bounded_int(payload.get("duration_ms"))
                if duration is not None:
                    self._histograms["tool_duration_ms"].record(float(duration), labels)
                recorded = True
            return recorded
        elif event_type in (
            "execution_started",
            "execution_completed",
            "execution_failed",
        ):
            self._counters["lineage_events"].add(1, {**labels, "type": event_type})
        elif event_type == "execution_quarantined":
            self._counters["quarantine_events"].add(
                1, {**labels, "trigger": _quarantine_trigger(payload)}
            )
        elif event_type == "plan_observed":
            self._counters["plan_events"].add(1, {**labels, "plan_kind": _plan_kind(payload)})
        else:
            return False
        return True

    # ── Attribute helpers ──

    def _common_span_attrs(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Build the cross-event attribute set every span/log
        carries. Source + identity attribution."""
        attrs: Dict[str, Any] = {}
        for key in ("agent_id", "execution_id", "tenant_id", "session_id", "parent_execution_id"):
            value = _run_attr(event.get(key))
            if value is not None:
                attrs[f"wl.{key}"] = value
        metadata = event.get("metadata") or {}
        if isinstance(metadata, dict):
            source = _run_attr(metadata.get("source"))
            if source is not None:
                attrs["wl.source"] = source
            # The same closed set as the ``authority_class`` metric label.
            authority_class = _authority_class(metadata.get("authority_class"))
            if authority_class is not None:
                attrs["wl.authority_class"] = authority_class
        return attrs

    def _common_metric_labels(self, event: Dict[str, Any]) -> Dict[str, str]:
        """Metric labels — narrower than span attrs because metric
        cardinality matters. We label by tenant + authority class +
        source plugin; no per-execution id, no per-credential id."""
        labels: Dict[str, str] = {}
        tenant_id = _run_attr(event.get("tenant_id"))
        if tenant_id is not None:
            labels["tenant_id"] = tenant_id
        metadata = event.get("metadata") or {}
        if isinstance(metadata, dict):
            # Present but not well-formed: ``other``, so the label's
            # values stay bounded.
            if _present(metadata.get("source")):
                labels["source"] = _source_label(metadata["source"])
            if _present(metadata.get("authority_class")):
                labels["authority_class"] = _authority_class_label(metadata["authority_class"])
        return labels


# ─── Local helpers used by the exporter ────────────────────────────────


def _default_severity_for_anomaly(event_type: str) -> str:
    """Default severity per anomaly kind. Used when the event
    didn't carry an explicit severity field."""
    severity_map = {
        "token.failed_auth.repeated": "warn",
        "token.geo_shift": "warn",
        "token.revoked_use_attempt": "high",
        "token.expired_use_attempt": "low",
        "token.tenant_mismatch": "high",
        "token.cross_tenant_session": "high",
        "token.kind_mismatch": "high",
        "agent.goal_drift": "warn",
        "agent.behavior_outlier": "warn",
        "agent.subagent_intent_drift": "warn",
        "agent.plan_act_mismatch": "warn",
    }
    return severity_map.get(event_type, "info")


def _severity_to_otel(severity: str):
    """Map a severity string to an OTel SeverityNumber."""
    from opentelemetry._logs import SeverityNumber

    mapping = {
        "debug": SeverityNumber.DEBUG,
        "info": SeverityNumber.INFO,
        "low": SeverityNumber.INFO,
        "warn": SeverityNumber.WARN,
        "warning": SeverityNumber.WARN,
        "high": SeverityNumber.ERROR,
        "error": SeverityNumber.ERROR,
        "critical": SeverityNumber.FATAL,
        "fatal": SeverityNumber.FATAL,
    }
    return mapping.get((severity or "info").lower(), SeverityNumber.INFO)


# ─── Publish, then export ──────────────────────────────────────────────


async def publish_and_export(
    backend: Any,
    run: Any,
    events: List[Dict[str, Any]],
    exporter: Optional["WatchlightOtlpExporter"],
) -> Any:
    """Publish ``events`` through ``backend``, then export them to OTLP.

    Awaits ``backend.publish_events(run, events)`` and returns its result
    unchanged. The batch is exported only when that result is ``True``
    (every built-in backend returns ``True`` when the batch was delivered
    or queued for delivery). ``False``, a raise, or any other result
    (an unknown outcome) exports nothing, so an event the backend refused
    is never exported. A policy deny is an accepted event and is exported.

    The export runs after the publish result is known, in its own
    ``try``: an exporter that raises is logged at debug and never changes
    the result, the decision or lineage. A raise from the publish itself
    propagates as before.
    """
    result = await backend.publish_events(run, events)
    if result is True and exporter is not None:
        try:
            exporter.export_events(events)
        except Exception as exc:  # noqa: BLE001 — export never affects governance
            logger.debug("OTLP export after publish failed: %s", type(exc).__name__)
    return result


def env_exporter_built() -> bool:
    """True once the process's environment exporter is resolved: built by
    :meth:`WatchlightOtlpExporter.from_env`, or its build failed in a run
    (see :func:`run_exporter_for`)."""
    return (
        WatchlightOtlpExporter._from_env_instance is not None
        or _env_build_failed is not None
    )


def plugin_has_exporter(plugin: Any) -> bool:
    """True when ``plugin`` carries its own exporter (see
    :func:`run_exporter_for`)."""
    for attr in ("otlp_exporter", "otlp"):
        try:
            if isinstance(getattr(plugin, attr, None), WatchlightOtlpExporter):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def run_exporter_for(plugin: Any) -> Optional[WatchlightOtlpExporter]:
    """The exporter a run handle uses for ``plugin``.

    The plugin's ``otlp_exporter`` attribute when it holds a
    :class:`WatchlightOtlpExporter`; then its ``otlp`` attribute (where
    some plugins keep the exporter passed to them), so the handle and the
    plugin share one exporter and its ``event_id`` dedupe; otherwise
    :meth:`WatchlightOtlpExporter.from_env`.

    Never raises. The built-in backends check the environment when they
    are built, so a misconfiguration raises there, before any run. Should
    it only show here (a custom backend, or the environment changed), it is
    logged at ERROR once and recorded for the process: this run and later
    ones export nothing, and later ones skip the build and log at DEBUG.
    Governance is unchanged.
    """
    for attr in ("otlp_exporter", "otlp"):
        try:
            candidate = getattr(plugin, attr, None)
        except Exception:  # noqa: BLE001 — a property that raises is no exporter
            candidate = None
        if isinstance(candidate, WatchlightOtlpExporter):
            return candidate
    global _env_build_failed
    if _env_build_failed is not None:
        logger.debug(
            "OTLP export is off for this run: the WL_OTLP_* configuration "
            "could not be used earlier in this process (%s).",
            _env_build_failed,
        )
        return None
    try:
        return WatchlightOtlpExporter.from_env()
    except Exception as exc:  # noqa: BLE001 — export never affects governance
        # Recorded once per process: later runs skip the build and log at
        # debug, rather than retry it and log an error on every start.
        _env_build_failed = type(exc).__name__
        logger.error(
            "OTLP export is off for this process: the WL_OTLP_* configuration "
            "cannot be used (%s). Governance is not affected.",
            type(exc).__name__,
        )
        return None


def check_env_config() -> None:
    """Build the process's environment exporter, raising on a
    misconfiguration. The built-in backends call this when they are
    built, so a bad ``WL_OTLP_*`` setting fails at startup rather than
    in a run. With the profile unset or ``off`` it costs nothing and
    imports no OpenTelemetry."""
    WatchlightOtlpExporter.from_env()


#: Every exporter built in this process, so a forked child can reset
#: their flush state.
_LIVE_EXPORTERS: "weakref.WeakSet[WatchlightOtlpExporter]" = weakref.WeakSet()

#: The error type of a failed environment build in a run, once recorded.
_env_build_failed: Optional[str] = None


def _after_fork_in_child() -> None:
    for exporter in list(_LIVE_EXPORTERS):
        try:
            exporter._reset_flush_state_after_fork()
        except Exception:  # noqa: BLE001 — best-effort
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


#: How long a run's close waits for the exporter's flush, in seconds.
RUN_CLOSE_FLUSH_TIMEOUT_S: float = 2.0


async def flush_at_run_close(
    exporter: Optional[WatchlightOtlpExporter],
    timeout_s: float = RUN_CLOSE_FLUSH_TIMEOUT_S,
) -> None:
    """Flush an enabled exporter when a run closes, off the event loop.

    The close waits at most ``timeout_s`` and never sees an error. It does
    not wait at all when there is nothing to flush, a flush is already in
    flight, or the exporter is cooling down after a flush that failed or
    ran past its bound (see :meth:`WatchlightOtlpExporter.flush`).
    """
    if not isinstance(exporter, WatchlightOtlpExporter) or not exporter.enabled:
        return
    loop = asyncio.get_running_loop()
    future: "asyncio.Future[bool]" = loop.create_future()

    def _settle(ok: bool) -> None:
        if not future.done():
            future.set_result(ok)

    def _on_done(ok: bool) -> None:
        try:
            loop.call_soon_threadsafe(_settle, ok)
        except RuntimeError:  # the loop closed first
            pass

    try:
        done = exporter._begin_flush(timeout_s, on_done=_on_done)
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.debug("OTLP flush at run close failed: %s", type(exc).__name__)
        return
    if done is None:
        return
    try:
        await asyncio.wait_for(asyncio.shield(future), timeout_s)
    except asyncio.TimeoutError:
        done.timed_out()  # type: ignore[attr-defined]
        logger.debug("OTLP flush at run close did not finish within %.1fs", timeout_s)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.debug("OTLP flush at run close failed: %s", type(exc).__name__)
