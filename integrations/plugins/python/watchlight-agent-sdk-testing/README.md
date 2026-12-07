# watchlight-agent-sdk-testing

Test doubles and the conformance runner for plugins built on
[`watchlight-agent-sdk`](../watchlight-core). For tests only: it depends
on the SDK, the SDK never depends on it, and none of it ships in the SDK.

```bash
pip install watchlight-agent-sdk-testing
```

```python
from watchlight_core_testing import MockApdpClient

client = MockApdpClient()              # denies every request
client.default_decision = "Allow"      # a test that needs allows says so
client.decisions[("execute", "fs.write")] = "Deny"
```

`MockApdpClient` denies by default. A test that needs an allow sets
`default_decision="Allow"` or a per-`(action, resource)` rule, so no test
passes because the double allowed by omission.

## Conformance

The conformance runner checks that a plugin follows the rules every
Watchlight plugin must follow. It loads your plugin, drives a short run
through it against `MockApdpClient` (start, authorize, events, a sub-agent,
completion), and checks the events and requests it produced. Nothing reaches
a network.

Run it from the command line:

```bash
python -m watchlight_core_testing.conformance my_plugin_package
# or
watchlight-conformance my_plugin_package
```

It prints one line per check and exits `0` when every check passed, `1` when
one failed (the report names it), and `2` when the plugin could not be
loaded.

### Run it from pytest

`run_conformance(module_name)` runs the same checks and returns
`(passed, report_lines)`. `assert_one_start_per_execution(events)` checks
invariant 20 on events your own test captured: it raises
`ConformanceFailure` when one execution wrote more than one
`execution_started`. This test file uses `watchlight_langgraph` as the
plugin; put your own package and plugin class in its place:

```python
import asyncio

from watchlight_core_testing import MockApdpClient
from watchlight_core_testing.conformance import assert_one_start_per_execution, run_conformance
from watchlight_langgraph import WatchlightLangGraphPlugin  # your plugin here


def test_plugin_passes_conformance():
    passed, report = asyncio.run(run_conformance("watchlight_langgraph"))
    assert passed, "\n".join(report)


def test_one_start_per_execution():
    async def run_once():
        mock = MockApdpClient(default_decision="Allow")
        mock.known_agents["research-agent"] = "11111111-1111-4111-8111-111111111111"
        plugin = WatchlightLangGraphPlugin(apdp_url="http://localhost:8081")
        plugin.apdp = mock  # every call goes to the test double
        async with await plugin.start_run("research-agent") as handle:
            await handle.authorize_action("read", "dataset")
        return mock.published_events

    events = asyncio.run(run_once())
    assert_one_start_per_execution(events)  # raises ConformanceFailure on a second start
```

```text
2 passed
```

`plugin.apdp = mock` is test-double wiring: it points the plugin at
`MockApdpClient`, so nothing reaches a backend. Production code never sets
it; it gives the plugin a real backend through `governance=` or `apdp_url=`.

### The invariants

"Checked" says whether `run_conformance` (and so the command line) checks the
invariant. An invariant marked "if present" passes when the run produced no
event of that kind.

| # | Invariant | What it requires | Checked |
|---|---|---|---|
| 1 | `envelope_shape` | Every event has the six required envelope fields. | Yes |
| 2 | `source_attribution` | `metadata.source` is set and starts with the plugin's framework name. A start the SDK writes itself for the lineage contract (`metadata.kind` `execution_started_lineage_contract`) is exempt. | Yes |
| 3 | `canonical_event_type` | `event_type` is one of the known event types. | Yes |
| 4 | `namespaced_resource_uri` | A tool's URI starts with `<framework>://`. | Yes |
| 5 | `event_id_format` | `event_id` is `evt_<uuid>`. | Yes |
| 6 | `bounded_sizes` | `input_summary`, `rationale` and `intended_tools` stay within their size limits. | Yes |
| 7 | `closed_set_envelope` | An event has no unknown top-level keys. | Yes |
| 8 | `subagent_authz_attribution` | A sub-agent's tool calls are authorized as the sub-agent, never as its parent. | Yes |
| 9 | `subagent_lineage_continuity` | A sub-agent's events carry the `root_execution_id` and `parent_execution_id` of its place in the spawn tree. | Yes |
| 10 | (reserved) | Not used. | No |
| 11 | `handle_short_circuits_after_quarantine` | After a quarantine, every later `authorize_action` or `spawn_subagent` raises `AgentQuarantinedError` without asking the backend. | Yes, unless the plugin opts out because its framework cannot act on a quarantine yet (reported as SKIP; see below) |
| 12 | `intent_provenance_consistency` | An `execution_started` with an objective names how it was declared; one without an objective names none. | Yes, unless the plugin opts out because it does not record intent yet (reported as SKIP; see below) |
| 13 | `scope_attenuation_propagation` | A sub-agent spawn event carries its `delegation_scope`. | Yes, if present (spawn events come from the server, so plugins pass) |
| 14 | `execution_started_precedes_non_lifecycle_events` | Every other event of an execution comes after that execution's `execution_started`. | Yes |
| 15 | `single_correlated_execution_id` | A run has one root `execution_id`, and every sub-agent start points to that root. | Yes |
| 16 | `payload_schema_conformance` | Each event's payload matches the schema for its `event_type`. | Yes |
| 17 | `labelled_spawn_attenuated` | A spawn event for a labelled sub-agent carries a valid label and its granted scope. | Yes, if present |
| 18 | `credential_bound_root` | The root run starts without naming an agent and runs as the agent its credential is bound to. | No: call `check_credential_bound_root` yourself |
| 19 | `hosted_tools_authorized_before_model_call` | Each provider-hosted tool on a model call is allowed before the call is sent; a refused one stops the call. | Yes, through the plugin's `conformance_hosted_tool_call` hook when the plugin sets `supports_hosted_tools = True`. Otherwise SKIP, except that a Watchlight plugin listed in `HOSTED_TOOL_PLUGINS_REQUIRED` fails. To check a recorded trace yourself, call `check_hosted_tools_authorized_before_model_call` |
| 20 | `one_start_per_execution` | Each execution has exactly one `execution_started`, counted by `event_id`. | Yes; also `assert_one_start_per_execution(events)` |

The opt-outs for invariants 11 and 12 are temporary. A plugin class opts out
of 11 by setting `supports_m45_quarantine = False`, and of 12 by setting
`supports_m46_intent_extraction = False`; the runner then reports SKIP with a
warning.

The hosted-tool check (invariant 19) of a plugin whose hook calls
`probe.provider_sdk_client()` sends its probe through a real client of the
first supported provider SDK that is installed: `anthropic`, `openai` or
`google-genai`, in that order, on a mock transport (nothing reaches a
network). Install any one of them to run it. With none installed the check
fails with "the hosted-tool conformance check needs one provider SDK
installed (anthropic, openai or google-genai)"; it is never skipped.

## Moving from `watchlight_core.testing`

| Before | After |
|---|---|
| `from watchlight_core.testing import X` | `from watchlight_core_testing import X` |
| `from watchlight_core.conformance import X` | `from watchlight_core_testing.conformance import X` |
| `python -m watchlight_core.conformance` | `python -m watchlight_core_testing.conformance` |

A test that relied on the old allow default now sees denials. Set
`default_decision="Allow"` where the test means to allow.
