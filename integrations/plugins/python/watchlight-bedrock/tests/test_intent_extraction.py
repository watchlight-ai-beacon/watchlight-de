"""Bedrock intent_objective extraction tests.

Covers the two surfaces intent extraction wires up:

1. The :func:`watchlight_bedrock_action` Lambda decorator: when the
   decorator falls back to bootstrapping a fresh session (i.e.
   the orchestrator didn't propagate session attributes), it parses
   ``event["inputText"]`` and threads the value into
   :meth:`WatchlightBedrockPlugin.start_run` as the
   ``intent_objective`` kwarg. The plugin emits an
   ``execution_started`` canonical event with the byte-truncated
   objective and :attr:`IntentProvenance.PLUGIN_DERIVED`.

2. The manual handle path:
   :meth:`WatchlightBedrockPlugin.start_run` accepts an explicit
   ``intent_objective`` kwarg (and an optional
   :class:`IntentProvenance`) so customers driving Bedrock from
   their own orchestrator can declare or pass through intent.

The byte-truncation invariant (≤256 UTF-8 bytes, codepoint-safe)
is the load-bearing schema guarantee — the Pydantic validator on
:class:`watchlight_core.events_schema.ExecutionStartedPayload`
rejects oversized objectives, so the plugin MUST truncate before
the publish hits the wire.
"""

from unittest.mock import AsyncMock, patch

import pytest

from watchlight_bedrock import WatchlightBedrockPlugin, watchlight_bedrock_action
from watchlight_bedrock.plugin import (
    _normalize_intent_objective,
    _resolve_intent_provenance,
)
from watchlight_core import INTENT_OBJECTIVE_MAX_BYTES, IntentProvenance

from .conftest import as_session, wait_for_closes


# ─── Fixtures ─────────────────────────────────────────────────────────


@pytest.fixture
def plugin() -> WatchlightBedrockPlugin:
    """Plugin with every client method mocked. ``publish_events`` is
    mocked too — the plugin adds an emission on ``start_run`` when
    intent context is present, so the tests assert on the call shape
    rather than letting it reach a live server."""
    p = WatchlightBedrockPlugin(apdp_url="https://watchlight.test", tenant_id="acme")
    p.apdp.resolve_agent = AsyncMock(
        return_value={"id": "agent-uuid-001", "slug": "research-analyst"}
    )
    p.apdp.create_session = AsyncMock(return_value=as_session(p.apdp, {"session": {"id": "ses_m46"}}))
    p.apdp.get_manifest = AsyncMock(return_value={"tool_allowlist": ["read"]})
    p.apdp.complete_session = AsyncMock(return_value=True)
    p.apdp.terminate_session = AsyncMock(return_value=True)
    p.apdp.publish_events = AsyncMock(return_value=True)
    p.apdp.authorize = AsyncMock(return_value={"decision": "Allow"})
    return p


def _bedrock_event(input_text: str | None = "search for X") -> dict:
    """Canonical Bedrock REST-style event used to drive the Lambda
    decorator path. ``session_attributes`` is intentionally empty so
    the decorator takes the fallback bootstrap branch — that is the
    code path that threads ``inputText`` through."""
    event: dict = {
        "messageVersion": "1.0",
        "agent": {
            "id": "AGENT12345",
            "name": "research-analyst",
            "alias": "PROD",
            "version": "1",
        },
        "actionGroup": "research_tools",
        "apiPath": "/search",
        "httpMethod": "POST",
        "parameters": [{"name": "q", "type": "string", "value": "watchlight"}],
        "sessionId": "bedrock-session-123",
        "sessionState": {"sessionAttributes": {}},  # forces fallback bootstrap
    }
    if input_text is not None:
        event["inputText"] = input_text
    return event


# ─── _normalize_intent_objective unit tests ───────────────────────────


class TestNormalizeIntentObjective:
    """Unit-test the helper that underpins both the Lambda + manual
    path emissions. The helper is the load-bearing primitive — every
    one of the public surfaces calls it before the publish."""

    def test_none_returns_none(self) -> None:
        assert _normalize_intent_objective(None) is None

    def test_empty_string_returns_none(self) -> None:
        assert _normalize_intent_objective("") is None

    def test_whitespace_only_returns_none(self) -> None:
        """A whitespace-only Bedrock ``inputText`` is operator-equivalent
        to a missing field; the plugin treats it as Absent rather than
        propagating an empty objective."""
        assert _normalize_intent_objective("   \n\t  ") is None

    @pytest.mark.parametrize(
        "text",
        [
            None,
            "",
            "  ",
            "audit Q3 invoices",
            "  audit\n\tQ3   invoices  ",
            "a" * 300,
            "é" * 200,
            ("a" * 255) + " " + ("b" * 10),
            {"objective": "x"},
            42,
        ],
    )
    def test_matches_the_sdk_normaliser(self, text: object) -> None:
        """Bedrock records exactly what every other Watchlight path records."""
        from watchlight_core import truncate_intent_objective

        assert _normalize_intent_objective(text) == truncate_intent_objective(text)  # type: ignore[arg-type]

    def test_internal_whitespace_runs_collapse(self) -> None:
        """A multi-line prompt is recorded as one line: each run of
        whitespace becomes one space."""
        assert _normalize_intent_objective("audit\n\tQ3   invoices") == "audit Q3 invoices"

    def test_a_cut_ending_in_whitespace_is_stripped(self) -> None:
        """When the 256-byte cut lands right after a space, the trailing
        space is not kept."""
        out = _normalize_intent_objective(("a" * 255) + " " + ("b" * 10))
        assert out == "a" * 255

    def test_short_string_passes_through_stripped(self) -> None:
        assert _normalize_intent_objective("  audit Q3 invoices  ") == "audit Q3 invoices"

    def test_string_at_byte_cap_is_unchanged(self) -> None:
        text = "x" * INTENT_OBJECTIVE_MAX_BYTES
        assert _normalize_intent_objective(text) == text

    def test_long_ascii_truncates_at_byte_cap(self) -> None:
        """ASCII case: 1 byte per char, so the truncation lands at the
        cap exactly."""
        text = "x" * (INTENT_OBJECTIVE_MAX_BYTES + 100)
        out = _normalize_intent_objective(text)
        assert out is not None
        assert len(out.encode("utf-8")) == INTENT_OBJECTIVE_MAX_BYTES
        assert out == "x" * INTENT_OBJECTIVE_MAX_BYTES

    def test_byte_truncation_handles_unicode_boundary(self) -> None:
        """Multi-byte UTF-8 case: ``✓`` is 3 bytes per char. The
        truncation MUST NOT split a codepoint — the result decodes
        cleanly under strict UTF-8."""
        # 100 characters of ``✓`` = 300 bytes. Truncated at 256 must
        # land on a codepoint boundary: 256 // 3 = 85 complete chars,
        # which is 255 bytes (leftover byte gets dropped because it
        # would be a continuation).
        text = "✓" * 100
        out = _normalize_intent_objective(text)
        assert out is not None
        encoded = out.encode("utf-8")
        assert len(encoded) <= INTENT_OBJECTIVE_MAX_BYTES
        # The final byte MUST be a complete codepoint — strict UTF-8
        # decode must succeed.
        out.encode("utf-8").decode("utf-8")  # would raise on bad cut
        assert out == "✓" * 85

    def test_byte_truncation_at_256_bytes_for_long_input(self) -> None:
        """The defensive cap: arbitrary long Bedrock ``inputText`` is
        bounded to 256 bytes before the publish constructs the
        canonical event. This is what defends against an upstream
        Lambda that surfaces a multi-KB prompt — the wire payload
        stays bounded, and the Pydantic validator on
        :class:`ExecutionStartedPayload` will accept the result."""
        # Realistic Bedrock prompt (could be a 4KB system+user blob in
        # production); the helper produces a 256-byte string regardless.
        text = "audit Q3 invoices and flag anomalies " * 200  # ~7000 bytes
        out = _normalize_intent_objective(text)
        assert out is not None
        assert len(out.encode("utf-8")) <= INTENT_OBJECTIVE_MAX_BYTES
        # The prefix of the original is preserved (truncation, not
        # alteration — the operator can read the first ~250 chars).
        assert text.startswith(out)


# ─── _resolve_intent_provenance unit tests ────────────────────────────


class TestResolveIntentProvenance:
    """Provenance-inference helper. Drives both the Lambda decorator's
    PluginDerived stamp and the manual-path DECLARED override."""

    def test_objective_with_no_explicit_provenance_is_plugin_derived(self) -> None:
        assert (
            _resolve_intent_provenance("audit Q3", None)
            == IntentProvenance.PLUGIN_DERIVED
        )

    def test_no_objective_no_explicit_is_absent(self) -> None:
        assert _resolve_intent_provenance(None, None) == IntentProvenance.ABSENT

    def test_explicit_declared_wins_over_inference(self) -> None:
        """Customer-declared intent on the orchestrator side stays
        DECLARED — the helper never down-grades it to PluginDerived."""
        assert (
            _resolve_intent_provenance("audit Q3", IntentProvenance.DECLARED)
            == IntentProvenance.DECLARED
        )

    @pytest.mark.parametrize(
        "provenance", [IntentProvenance.PLUGIN_DERIVED, IntentProvenance.PROXY_INFERRED]
    )
    def test_a_provenance_without_an_objective_is_absent(self, provenance) -> None:
        """A provenance above absent is never recorded without an objective."""
        assert _resolve_intent_provenance(None, provenance) == IntentProvenance.ABSENT
        assert _resolve_intent_provenance("", provenance) == IntentProvenance.ABSENT

    def test_explicit_absent_is_respected(self) -> None:
        """If the caller explicitly stamps ABSENT, we don't override."""
        assert (
            _resolve_intent_provenance(None, IntentProvenance.ABSENT)
            == IntentProvenance.ABSENT
        )


# ─── start_run manual-path tests ──────────────────────────────────────


class TestManualHandlePath:
    """Customers driving Bedrock from their own orchestrator pass
    ``intent_objective`` to :meth:`start_run` directly. The plugin
    emits an ``execution_started`` event carrying the intent fields."""

    @pytest.mark.asyncio
    async def test_manual_handle_creation_accepts_intent_objective_kwarg(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """The kwarg exists, the call succeeds, and the publish
        carries the objective + the PluginDerived default provenance."""
        handle = await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="summarise Q3 audit findings",
        )
        assert handle.session_id == "ses_m46"

        plugin.apdp.publish_events.assert_awaited_once()
        events = plugin.apdp.publish_events.await_args.args[1]
        assert len(events) == 1
        event = events[0]
        assert event["event_type"] == "execution_started"
        assert event["session_id"] == "ses_m46"
        assert event["agent_id"] == "agent-uuid-001"
        assert event["tenant_id"] == "acme"
        assert event["payload"]["intent_objective"] == "summarise Q3 audit findings"
        # No explicit provenance on this call → default PluginDerived.
        assert event["payload"]["intent_provenance"] == "plugin_derived"

    @pytest.mark.asyncio
    async def test_manual_path_with_explicit_declared_provenance(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """Customer-declared intent: the orchestrator passed both the
        objective AND the DECLARED enum. The wire event records
        ``declared``."""
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="audit Q3 invoices",
            intent_provenance=IntentProvenance.DECLARED,
        )

        events = plugin.apdp.publish_events.await_args.args[1]
        assert events[0]["payload"]["intent_provenance"] == "declared"
        assert events[0]["payload"]["intent_objective"] == "audit Q3 invoices"

    @pytest.mark.asyncio
    async def test_manual_path_truncates_oversize_objective(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """A multi-KB customer-supplied objective is truncated before
        the publish — defends against the Pydantic byte-cap validator
        on :class:`ExecutionStartedPayload`."""
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="a" * (INTENT_OBJECTIVE_MAX_BYTES + 500),
        )
        events = plugin.apdp.publish_events.await_args.args[1]
        assert (
            len(events[0]["payload"]["intent_objective"].encode("utf-8"))
            <= INTENT_OBJECTIVE_MAX_BYTES
        )

    @pytest.mark.asyncio
    async def test_manual_path_no_intent_emits_no_execution_started(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """Customers that never declared intent see the previous wire
        posture: no ``execution_started`` event on ``start_run``. The
        audit log stays free of empty-intent emissions when the
        customer opted out."""
        await plugin.start_run(agent_slug="research-analyst")
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("objective", ["", "   \n\t "])
    async def test_blank_declared_objective_is_refused_before_anything_is_sent(
        self, plugin: WatchlightBedrockPlugin, objective: str
    ) -> None:
        """A declared objective that is blank is refused: no agent is
        resolved, no session is opened and no event is published."""
        with pytest.raises(ValueError, match="intent_objective"):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective=objective,
                intent_provenance=IntentProvenance.DECLARED,
            )
        plugin.apdp.resolve_agent.assert_not_awaited()
        plugin.apdp.create_session.assert_not_awaited()
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provenance", [None, IntentProvenance.DECLARED])
    @pytest.mark.parametrize("objective", [{"objective": "audit"}, 42])
    async def test_non_string_objective_is_refused_before_anything_is_sent(
        self, plugin: WatchlightBedrockPlugin, objective: object, provenance: object
    ) -> None:
        with pytest.raises(TypeError, match="intent_objective"):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective=objective,  # type: ignore[arg-type]
                intent_provenance=provenance,  # type: ignore[arg-type]
            )
        plugin.apdp.resolve_agent.assert_not_awaited()
        plugin.apdp.create_session.assert_not_awaited()
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_declared_provenance_without_an_objective_is_refused(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """A declared provenance is never recorded without its objective."""
        with pytest.raises(ValueError, match="intent_objective"):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_provenance=IntentProvenance.DECLARED,
            )
        with pytest.raises(ValueError, match="intent_objective"):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective=None,
                intent_provenance=IntentProvenance.DECLARED,
            )
        plugin.apdp.resolve_agent.assert_not_awaited()
        plugin.apdp.create_session.assert_not_awaited()
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_objective_with_absent_provenance_is_refused(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """An objective is never recorded as having no source."""
        with pytest.raises(ValueError, match="intent_objective"):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective="audit Q3 invoices",
                intent_provenance=IntentProvenance.ABSENT,
            )
        plugin.apdp.resolve_agent.assert_not_awaited()
        plugin.apdp.create_session.assert_not_awaited()
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_blank_objective_with_absent_provenance_records_none(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="  ",
            intent_provenance=IntentProvenance.ABSENT,
        )
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "provenance", [IntentProvenance.PLUGIN_DERIVED, IntentProvenance.PROXY_INFERRED]
    )
    @pytest.mark.parametrize("objective", [None, "", "  \n "])
    async def test_a_derived_provenance_without_an_objective_records_none(
        self, plugin: WatchlightBedrockPlugin, provenance, objective
    ) -> None:
        """No start claims a source for an objective it does not carry."""
        handle = await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective=objective,
            intent_provenance=provenance,
        )
        assert handle.session_id == "ses_m46"
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provenance", ["bogus-secret-value", 7, object()])
    async def test_an_unknown_provenance_is_refused_before_anything_is_sent(
        self, plugin: WatchlightBedrockPlugin, provenance
    ) -> None:
        with pytest.raises(TypeError, match="intent_provenance") as exc:
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective="audit Q3 invoices",
                intent_provenance=provenance,
            )
        assert "bogus" not in str(exc.value)
        plugin.apdp.resolve_agent.assert_not_awaited()
        plugin.apdp.create_session.assert_not_awaited()
        plugin.apdp.publish_events.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_wire_value_provenance_is_accepted(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="audit Q3 invoices",
            intent_provenance="declared",  # type: ignore[arg-type]
        )
        (event,) = plugin.apdp.publish_events.await_args.args[1]
        assert event["payload"]["intent_provenance"] == "declared"

    @pytest.mark.asyncio
    async def test_a_multi_line_objective_is_recorded_on_one_line(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="audit\n\tQ3   invoices",
            intent_provenance=IntentProvenance.DECLARED,
        )
        (event,) = plugin.apdp.publish_events.await_args.args[1]
        assert event["payload"]["intent_objective"] == "audit Q3 invoices"

    @pytest.mark.asyncio
    async def test_refused_declaration_leaves_the_plugin_usable(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        with pytest.raises(ValueError):
            await plugin.start_run(
                agent_slug="research-analyst",
                intent_objective=" ",
                intent_provenance=IntentProvenance.DECLARED,
            )
        await plugin.start_run(
            agent_slug="research-analyst",
            intent_objective="audit Q3 invoices",
            intent_provenance=IntentProvenance.DECLARED,
        )
        (event,) = plugin.apdp.publish_events.await_args.args[1]
        assert event["payload"]["intent_objective"] == "audit Q3 invoices"
        assert event["payload"]["intent_provenance"] == "declared"

    @pytest.mark.asyncio
    async def test_none_declared_objective_declares_none(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """``None`` means no objective was passed: the run opens."""
        handle = await plugin.start_run(agent_slug="research-analyst", intent_objective=None)
        assert handle.session_id == "ses_m46"

    @pytest.mark.asyncio
    async def test_blank_extracted_objective_records_none(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """A blank objective that is not declared (extracted from an empty
        prompt) is accepted and records no objective."""
        await plugin.start_run(agent_slug="research-analyst", intent_objective="  ")
        plugin.apdp.publish_events.assert_not_awaited()


# ─── Lambda decorator path tests ──────────────────────────────────────


def _published_types(plugin) -> list:
    return [
        e["event_type"]
        for call in plugin.apdp.publish_events.await_args_list
        for e in call.args[1]
    ]


class TestLambdaDecoratorPath:
    """The Lambda decorator's fallback bootstrap path: when the
    orchestrator didn't propagate session attributes and the
    decorator was configured with a ``fallback_agent_slug``, the
    decorator pulls ``event["inputText"]`` and forwards it as the
    ``intent_objective``. Customer Lambda code touches NOTHING."""

    def test_lambda_decorator_extracts_input_text_to_intent(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """End-to-end: a Bedrock event with ``inputText="search for X"``
        and no session attributes produces a ``start_run`` call
        carrying that exact string, which emits an
        ``execution_started`` event with provenance=plugin_derived.

        Sync test because Lambda handlers are sync. The fallback run is
        closed in the background, so the test waits for the close."""

        # Patch the cached-plugin factory so the decorator uses our
        # mocked plugin instance instead of constructing a real one.
        with patch(
            "watchlight_bedrock.plugin._get_cached_plugin",
            return_value=plugin,
        ):

            @watchlight_bedrock_action(
                allowed_agent_ids=["AGENT12345"],
                apdp_url="https://watchlight.test",
                fallback_agent_slug="research-analyst",
                fallback_allowed_actions=["research_tools/search"],
            )
            def handler(event: dict, context):
                return {"messageVersion": "1.0", "response": {"ok": True}}

            event = _bedrock_event(input_text="process the day's loan applications")
            result = handler(event, None)

        # The wrapped handler ran (decision was Allow via the fixture).
        assert result["response"]["ok"] is True
        wait_for_closes()

        # start_run was called with the extracted inputText threaded
        # through as intent_objective.
        plugin.apdp.create_session.assert_awaited_once()

        # The execution_started event carried the objective + the
        # PluginDerived provenance.
        # The fallback root is closed after the invocation, so the
        # first publish is execution_started and the last is
        # execution_completed.
        events = plugin.apdp.publish_events.await_args_list[0].args[1]
        assert events[0]["event_type"] == "execution_started"
        plugin.apdp.complete_session.assert_awaited_once()
        assert events[0]["payload"]["intent_objective"] == (
            "process the day's loan applications"
        )
        assert events[0]["payload"]["intent_provenance"] == "plugin_derived"

    def test_empty_input_text_results_in_absent_provenance(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """``inputText = ""`` is operator-equivalent to a missing
        field. The decorator does NOT emit an ``execution_started``
        event — provenance is Absent, no objective, the no-intent wire
        posture is preserved."""

        with patch(
            "watchlight_bedrock.plugin._get_cached_plugin",
            return_value=plugin,
        ):

            @watchlight_bedrock_action(
                allowed_agent_ids=["AGENT12345"],
                apdp_url="https://watchlight.test",
                fallback_agent_slug="research-analyst",
                fallback_allowed_actions=["research_tools/search"],
            )
            def handler(event: dict, context):
                return {"messageVersion": "1.0", "response": {"ok": True}}

            event = _bedrock_event(input_text="")
            handler(event, None)

        wait_for_closes()
        plugin.apdp.create_session.assert_awaited_once()
        assert _published_types(plugin) == ["execution_completed"]

    def test_missing_input_text_field_results_in_absent(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """``event["inputText"]`` is structurally missing from the
        Bedrock payload (e.g. older Bedrock SDK, function-style
        action group where the field isn't always populated). Same
        treatment as the empty-string case: Absent, no emission."""

        with patch(
            "watchlight_bedrock.plugin._get_cached_plugin",
            return_value=plugin,
        ):

            @watchlight_bedrock_action(
                allowed_agent_ids=["AGENT12345"],
                apdp_url="https://watchlight.test",
                fallback_agent_slug="research-analyst",
                fallback_allowed_actions=["research_tools/search"],
            )
            def handler(event: dict, context):
                return {"messageVersion": "1.0", "response": {"ok": True}}

            event = _bedrock_event(input_text=None)
            assert "inputText" not in event
            handler(event, None)

        wait_for_closes()
        plugin.apdp.create_session.assert_awaited_once()
        assert _published_types(plugin) == ["execution_completed"]

    def test_decorator_publish_failure_does_not_break_session(
        self, plugin: WatchlightBedrockPlugin
    ) -> None:
        """Best-effort emission: if the
        ``execution_started`` publish fails, the Lambda invocation must
        still succeed. Observability MUST NOT break the control plane."""

        plugin.apdp.publish_events.side_effect = RuntimeError("apdp down")

        with patch(
            "watchlight_bedrock.plugin._get_cached_plugin",
            return_value=plugin,
        ):

            @watchlight_bedrock_action(
                allowed_agent_ids=["AGENT12345"],
                apdp_url="https://watchlight.test",
                fallback_agent_slug="research-analyst",
                fallback_allowed_actions=["research_tools/search"],
            )
            def handler(event: dict, context):
                return {"messageVersion": "1.0", "response": {"ok": True}}

            event = _bedrock_event(input_text="audit something")
            result = handler(event, None)

        assert result["response"]["ok"] is True
        assert _published_types(plugin)[0] == "execution_started"
