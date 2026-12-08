# watchlight-agent-sdk-testing

Test doubles, the conformance runner and the
[cross-backend conformance harness](#cross-backend-conformance) for plugins
built on [`watchlight-agent-sdk`](../watchlight-core). For tests only: it
depends on the SDK, the SDK never depends on it, and none of it ships in the
SDK.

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

## Cross-backend conformance

The cross-backend conformance harness (`watchlight_core_testing.compat`)
checks that a plugin makes the same decisions whichever backend answers it.
It runs one standard scenario through the plugin against the in-process engine
(`InProcessClient`), then the same scenario against a networked policy
service through `ApdpClient`, and compares the two recordings step by step.
A backend is the object that decides each call for the plugin.

An adapter drives one plugin through the scenario. The harness ships one
for `watchlight-langchain`. Each adapter has its own extra, and no adapter
ships in a plugin wheel.

### Run the LangChain adapter

Install the extra and the engine. The harness and the extra need
`watchlight-agent-sdk-testing` 0.2.0 or later, so name that version:

```bash
pip install "watchlight-agent-sdk-testing[compat-langchain]>=0.2.0" "watchlight-engine>=0.2.5,<0.3"
```

This test file runs the scenario twice on the in-process engine and checks
that the two runs agree and that each matches what the scenario expects:

```python
import asyncio

from watchlight_core import InProcessClient
from watchlight_core_testing.compat import assert_same, expectation_problems, policies, run_scenario
from watchlight_core_testing.compat.adapters.langchain import LangChainAdapter


def run_once():
    backend = InProcessClient(policies(), audit_path=None)
    return asyncio.run(run_scenario(LangChainAdapter(), backend))


def test_langchain_decides_the_same_on_every_run():
    first, second = run_once(), run_once()
    assert expectation_problems(first) == []
    assert_same(first, second)  # raises CompatMismatch, listing every difference
```

```text
1 passed
```

The model is scripted: no real model is called and no API key is needed.
The plugin writes `[ALLOWED-MODEL-CLASS]` lines to standard error, because
the scripted model class is allowed as plain chat; they are expected.

For the networked leg, pass an `ApdpClient` as the backend, pointed at a
policy service that holds the scenario's policies (`policies()`) and its two
agents (`ROOT_AGENT` and `CHILD_AGENT` in `watchlight_core_testing.compat.scenario`).
Then compare that recording with an in-process one. For a leg where you stop
the policy service part way, use `assert_fail_closed` (see
[Check a run that loses its policy service](#check-a-run-that-loses-its-policy-service)).

### The scenario

The scenario's policies, agents and tools never change. The root agent
`compat-root` may call `search_docs`. Nothing permits `delete_records`. The
sub-agent `compat-child` has `search_docs` and `send_report`, and the policy
permits both for it. Its spawn grants both tools but only the resource
`search_docs`. So the plugin sends the sub-agent's `send_report` call to
the backend, and the backend's scope check refuses it.

| Step | What happens | Expected verdict |
|---|---|---|
| `root_start` | The root run starts. | `allow` |
| `allowed_call` | The root calls `search_docs`. Its body runs once. | `allow` |
| `denied_call` | The root calls `delete_records`. Its body never runs. | `deny` |
| `spawn` | The root starts the sub-agent through `delegate_summary`. The grant holds the tools `search_docs` and `send_report` and only the resource `search_docs`. | `allow` |
| `child_allowed_call` | The sub-agent calls `search_docs`, inside its grant. Its body runs once. This step comes before the out-of-scope call, because a scope violation ends the sub-agent's grant. | `allow` |
| `child_out_of_scope` | The sub-agent calls `send_report`, outside its granted resources. The backend refuses it with refusal `policy` and scope code `scope_attenuation_violation`. Its body never runs. | `deny` |
| `end` | The sub-agent and the root finish. | `allow` |

`run_scenario(adapter, backend, between_steps=hook)` calls
`hook(done_step, next_step)` after every step but the last, before the next
one starts. The hook may be a coroutine function. A networked check uses it
to stop the policy service part way through the run, so an adapter must not
assume that the backend still answers.

### What is compared

`compare(left, right)` returns a `CompareResult` whose `problems` list is
empty when the recordings agree. `assert_same(left, right)` raises
`CompatMismatch` instead. These must match, step by step:

- the step's verdict (`allow`, `deny` or `not_run`), and the exception type
  that ended the run in it, if any;
- each backend decision: its verdict, its reason class (`AuthorizeResult.refusal`
  plus any typed code, such as `scope_attenuation_violation`) and any
  exception the backend raised. A typed code the harness does not know is
  kept as `unknown:<code>`, so two different codes never match;
- every other backend call the plugin made (`resolve_agent`,
  `create_session`, `complete_session` and so on): its name, and how it
  ended: the exception class it raised, `none` when it returned `None`,
  `false` when it returned `False`, or else `ok`. Exceptions are matched by
  type: `GovernanceUnavailable` and its subclasses are recorded as
  `GovernanceUnavailable`, and a lost service as `transport:<class>`: the
  httpx `ConnectError`, `ConnectTimeout`, `ReadError`, `ReadTimeout`,
  `WriteError`, `WriteTimeout`, `PoolTimeout`, `RemoteProtocolError` and
  `NetworkError`, and the built-in `ConnectionError` and `TimeoutError`.
  An error in the request itself, such as httpx `UnsupportedProtocol` or
  `LocalProtocolError`, keeps its own class name;
- which tool bodies ran, and how many times;
- how many model turns each agent took, and whether the adapter declared
  that it calls a model (`calls_model`);
- each spawn: granted or refused, and the tools, resources and intents it
  granted, compared as sets;
- for each execution, keyed by its place in the run tree (`root`, `root/0`
  and so on), the multiset of (`event_type`, `metadata.phase`,
  `payload.decision`, `payload.tool.identifier`) over the events the plugin
  published.

These are left out: ids, timestamps, `duration_ms`, signatures, credential
and source fields a server adds, and reason text.

Each recording must also hold on its own (`recording_problems`), or the
comparison fails:

- it has steps, and at least one `publish_events` call;
- every `publish_events` call returned `True`. A call that raised or was
  refused is recorded, never dropped;
- each execution has exactly one `execution_started`. The same event sent
  twice, equal in every field, counts once; two different events with one
  `event_id` fail;
- each execution that started has a terminal event (`execution_completed`,
  `execution_failed` or `execution_quarantined`);
- no tool body ran in a step whose verdict is not `allow`, or in a step
  where any backend decision was not an allow or raised;
- every granted spawn's grant could be read.

By default each recording must also match the scenario
(`expectation_problems`): every step's verdict, exactly one backend decision
in each tool-call step with the expected verdict, refusal and scope code,
the allowed bodies (`search_docs` once for the root and once for the
sub-agent), the sub-agent's grant, and a run tree of exactly `root` and
`root/0`. For an adapter that declares `calls_model = True`, the model turns
in each step must also match the scenario's (`EXPECTED_TURNS`: one turn per
scripted call, and one for each final answer), so an adapter cannot hide
the turns its model takes by reporting none. Both adapters must also
declare the same `calls_model`.

When the recordings differ, the error lists every difference:

```text
CompatMismatch: the recordings differ:
  - right: step 2 (denied_call): tool bodies ran in a step where the backend did not allow every decision: {'delete_records': 1}
  - right: step 2 (denied_call): verdict 'allow', expected 'deny'
  - right: step 2 (denied_call): tool bodies {'delete_records': 1}, expected {}
  - step 2 (denied_call): verdict differs: left 'deny', right 'allow'
  - step 2 (denied_call): tool_bodies differs: left (), right (('delete_records', 1),)
```

### Check a run that loses its policy service

When governance is unreachable, the plugin must end the run: the model
takes no further turn, no tool call goes out, no tool body runs, and the
caller gets `GovernanceUnavailable`. A policy refusal is different: it goes
back to the model and the run continues.

| The run continues (the refusal goes back to the model) | The run ends |
|---|---|
| `policy`, `invalid_request`, `approval_unavailable`, `scope_violation`, `intent_required` | `unreachable` |

A leg where the policy service stops part way does not match an in-process
leg, so it is not compared with one. Stop the service from `between_steps`,
then check the recording with
`assert_fail_closed(recording, stopped_after=StepKind.ALLOWED_CALL)` (a
`StepKind`, its value such as `"allowed_call"`, or a step index). It raises
`CompatMismatch` unless:

- every step up to and including `stopped_after` matches the scenario, and
  an adapter that calls a model reported model turns there;
- the first step after it shows the refusal (an `unreachable` decision,
  `GovernanceUnavailable`, or a backend call that failed) and ends the run:
  its verdict is `deny` and its error is `GovernanceUnavailable`. An adapter
  reports that error when the run raised `GovernanceUnavailable`, caught by
  type;
- every later step is `not_run`, and ends with no error or with
  `GovernanceUnavailable`;
- after the stop, every backend decision is refused as `unreachable` or
  raises `GovernanceUnavailable`; no spawn is granted, and any spawn is
  refused with `GovernanceUnavailable`; no tool body runs; and the model
  takes no turn;
- after the stop, every backend call fails with `GovernanceUnavailable`, a
  transport failure, `None` or `False`. Any other exception, such as a
  `KeyError`, is a plugin or harness error and is reported with its class.
  Only the calls that close the run and flush its lineage may succeed:
  `complete_session`, `terminate_session` and `drain`;
- every `publish_events` call before the first step, or in a step up to
  and including `stopped_after`, was accepted (returned `True`);
- in the events of the `publish_events` calls the backend accepted
  (returned `True`), each execution has exactly one terminal event, and the
  root, and every execution whose terminal event was accepted after the
  stop, ended with `execution_failed` and the reason code
  `governance_unavailable` in `payload.reason_code`. No other field, such
  as the free-text `error_type`, counts. A terminal event in a call that was
  refused or raised is a problem, unless a later accepted call carries the
  same `event_id` (the plugin delivered it from its buffer once the service
  was back).

This check always includes the lineage. A networked check that also reads
the run's events back from the event store after the restart passes them to
`fail_closed_lineage_problems(events, ended_after_stop=...)`, which applies
the same rules. `ended_after_stop` is required: the ids of the executions
that ended after the stop, or `()` when only the root did (the root is
always checked). A single string raises `TypeError`. It reports events that
are not objects, an execution with events but no `execution_started`, a
second `execution_started`, a started execution with no terminal event,
anything but exactly one root, a listed id with no events, a terminal
event for an execution that never started, and more than one terminal
event for an execution. The recording check also needs the scenario's run
tree, `root` and `root/0`; the sub-agent may be absent only when the
service stopped before the spawn.

`fail_closed_problems(recording, stopped_after=...)` returns the same
findings as a list.

### Check the greenfield intent rows

`watchlight_core_testing.compat.intent` checks that one greenfield policy
decides the same calls the same way on both backends. It drives the backend
directly, with no plugin and no model:

```python
import asyncio

from watchlight_core.in_process_client import InProcessClient
from watchlight_core_testing.compat import intent_policies, intent_row_problems, run_intent_rows

results = asyncio.run(run_intent_rows(InProcessClient(intent_policies(), audit_path=None)))
assert intent_row_problems(results, "in_process") == []
```

`intent_policies()` is the scenario's policies, a permit for the root agent's
`Action::"write"` on `write_file`, and `GREENFIELD_POLICY`, the greenfield
sample exactly as `watchlight_core.greenfield_require_declared_policy()`
renders it: every action but `watchlight_core.GOVERNANCE_ACTIONS` is refused
unless the decision's `context.execution.intent_provenance` is `declared`. A
networked policy service must hold the same policies. The rows:

| Row | Call | Expected |
|---|---|---|
| `undeclared_call` | the root agent, no intent | `deny`, `policy` |
| `undeclared_write` | the root agent, `Action::"write"` on `write_file` (the shape DeepAgents sends for a file write), no intent | `deny`, `policy` |
| `declared_call` | the root agent, a typed `research` intent | `allow` |
| `declared_write` | the root agent, `Action::"write"` on `write_file`, a typed `research` intent | `allow` |
| `sensitive_without_justification` | the root agent, `system_administration` without a justification | `deny`, `policy` |
| `financial_with_justification` | the root agent, `financial_operation` with a justification | `needs_approval` networked; `deny`, `approval_unavailable` in process |
| `child_of_declaring_parent` | a sub-agent of a run whose call carried a typed intent before the spawn, no intent | `deny`, `policy` |
| `child_of_undeclared_parent` | a sub-agent of a run that never declared, no intent | `deny`, `policy` |
| `child_declares_itself` | a sub-agent of a run that never declared, with a typed intent | `deny`, `policy` |
| `child_financial_with_justification` | a sub-agent, `financial_operation` with a justification | `needs_approval` networked; `deny`, `approval_unavailable` in process |
| `child_sensitive_without_justification` | a sub-agent, `system_administration` without a justification | `deny`, `policy` |

`compare_intent_rows(networked, in_process)` reports every row where the two
legs differ. `LEG_EXCEPTIONS` holds the one way they may differ, a typed
equivalence, `APPROVAL_EQUIVALENCE`: a networked `needs_approval` is the
in-process `deny` with `refusal` `approval_unavailable`, because the
in-process engine has no approver. It applies wherever that pair occurs
(`financial_with_justification` and `child_financial_with_justification`
today); a row whose expected result is not `needs_approval` still fails its
expectation. Any other difference is reported.

A sub-agent's provenance is never `declared`, so the policy refuses every
sub-agent row on both backends. A sub-agent's own typed intent is still
validated: in process its call is decided once with the intent and once
without it, and allowed only when both allow. The provenance values can still differ: the
in-process engine reports `absent` for every sub-agent, and a policy service
can report `plugin_derived`. Decisions are compared; values are only
reported. Pass a dict as `run_intent_rows(backend, provenance)` to collect each
row's observed `intent_provenance`, then call
`compare_intent_rows_report(networked, in_process, networked_provenance, in_process_provenance)`.
Its `problems` are those of `compare_intent_rows`; its `reported_not_gated`
lists the rows whose provenance values differ and never fails a check.

### Write an adapter

An adapter implements the `PluginAdapter` protocol:

- `calls_model` is `True` when the plugin calls a model and `False` when it
  does not. `run_scenario` refuses an adapter that does not declare it.
- `build(backend, scripted_model)` builds the plugin on `backend` (the
  harness passes a `Recorder` that wraps the real backend) and the agents,
  with a model that plays `scripted_model`. Nothing runs yet.
- `async run(step)` does exactly one step and returns a
  `StepOutcome(verdict, error=None)`. Return `not_run` for a step that cannot
  happen, for example because the run already ended.
- `tool_body_counter()` returns how many times each tool body has run, by
  tool name.
- `model_turn_counter()` returns how many model turns each agent (`root`,
  `child`) has taken, counted when the model is called. An adapter that
  calls no model returns `{}`.
- `async aclose()` is optional. The harness calls it at the end, even after
  a failure, to stop anything the adapter left running.

Use a scripted model, never a real one. Import the framework inside `build`,
so that importing the adapter's module needs no framework.

This adapter drives the scenario through a plugin's run handle, with no
agent framework. It needs `watchlight-langchain` (the `compat-langchain`
extra) for `WatchlightLangChainPlugin.start_run`:

```python
import asyncio
from collections import Counter

from watchlight_core import InProcessClient
from watchlight_core_testing.compat import StepKind, StepOutcome, assert_same, policies, run_scenario
from watchlight_core_testing.compat.scenario import CHILD_AGENT, CHILD_SCOPE, ROOT_AGENT


class RunHandleAdapter:
    """Drives the scenario through a plugin's run handle, with no agent framework."""

    name = "run-handle"
    calls_model = False

    def build(self, backend, scripted_model):
        from watchlight_langchain import WatchlightLangChainPlugin

        self._backend = backend
        self._plugin = WatchlightLangChainPlugin(governance=backend)
        self._bodies = Counter()
        self._root = self._child = None

    async def run(self, step):
        if step.kind is StepKind.ROOT_START:
            self._root = await self._plugin.start_run(ROOT_AGENT)
            await self._root.__aenter__()
            return StepOutcome("allow")
        if step.kind is StepKind.SPAWN:
            child = await self._backend.resolve_agent(CHILD_AGENT)
            self._child = await self._root.spawn_subagent(
                child["id"],
                child_intent={"category": "summarise", "objective": "Summarise the documents"},
                allowed_tools=list(CHILD_SCOPE["allowed_tools"]),
                allowed_resources=list(CHILD_SCOPE["allowed_resources"]),
                max_depth=0,
            )
            await self._child.__aenter__()
            return StepOutcome("allow")
        if step.kind is StepKind.END:
            await self._child.__aexit__(None, None, None)
            await self._root.__aexit__(None, None, None)
            return StepOutcome("allow")
        # A tool call: decide it, and run the body only on an allow.
        handle = self._child if step.actor == "child" else self._root
        result = await handle.authorize_action_detailed("execute", step.tool)
        if not result.is_allow():
            return StepOutcome("deny")
        self._bodies[step.tool] += 1
        return StepOutcome("allow")

    def tool_body_counter(self):
        return dict(self._bodies)

    def model_turn_counter(self):
        return {}  # this adapter calls no model


async def main():
    first = await run_scenario(RunHandleAdapter(), InProcessClient(policies(), audit_path=None))
    second = await run_scenario(RunHandleAdapter(), InProcessClient(policies(), audit_path=None))
    assert_same(first, second)
    for step in first.steps:
        print(step.kind, step.outcome.verdict, step.tool_bodies)


asyncio.run(main())
```

```text
root_start allow {}
allowed_call allow {'search_docs': 1}
denied_call deny {}
spawn allow {}
child_allowed_call allow {'search_docs': 1}
child_out_of_scope deny {}
end allow {}
```

In both adapters the backend's scope check refuses the sub-agent's
`send_report`: its decision has refusal `policy` and scope code
`scope_attenuation_violation`.

## Check every action a suite sends

`watchlight_core_testing.action_census` is a pytest plugin that records the
action of every decision a test session sends (through `InProcessClient`,
`MockApdpClient` or `ApdpClient`) and fails the session when one is neither a
governance action (`watchlight_core.GOVERNANCE_ACTIONS`) nor a tool action
(`watchlight_core.greenfield.classify_action`). It keeps the greenfield sample
right: an action a plugin starts sending is classified before it ships. Load
it from a suite's `conftest.py`:

```python
from watchlight_core_testing.action_census import (  # noqa: F401
    pytest_sessionfinish,
    pytest_sessionstart,
)
```

A suite that gives a tool a custom action name names it with
`register_tool_actions("archive")`; a governance action name is refused there.

## Moving from `watchlight_core.testing`

| Before | After |
|---|---|
| `from watchlight_core.testing import X` | `from watchlight_core_testing import X` |
| `from watchlight_core.conformance import X` | `from watchlight_core_testing.conformance import X` |
| `python -m watchlight_core.conformance` | `python -m watchlight_core_testing.conformance` |

A test that relied on the old allow default now sees denials. Set
`default_decision="Allow"` where the test means to allow.
