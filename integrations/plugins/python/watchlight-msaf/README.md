# watchlight-msaf

Translate Microsoft Agent Framework lifecycle events into canonical Watchlight lineage events.

```bash
pip install watchlight-msaf
```

> **Independent third-party plugin.** This is an independent integration built by Watchlight AI. It is **not affiliated with, endorsed by, or sponsored by** Microsoft. `Microsoft Agent Framework` and related names are trademarks of Microsoft, used here nominatively only to describe compatibility.

## What it does

`watchlight-msaf` is an event translator. It maps Microsoft Agent Framework lifecycle captures into canonical Watchlight events for lineage, drift detection and SIEM export.

**It does not enforce anything.** The package does not hook into the framework, does not call an authorization backend, and never blocks, modifies or denies a tool call, plan step or sub-agent run. Installing it adds no authorization to your agent. If you want actions authorized, your own code must call a governance backend from [`watchlight-agent-sdk`](https://pypi.org/project/watchlight-agent-sdk/) before each action and refuse the action unless the answer is Allow (see "Wiring in authorization" below).

## Quickstart

The plugin ships two pure functions, `translate_msaf_event` and `translate_msaf_events`, that turn a Microsoft Agent Framework lifecycle "capture" dict into one canonical Watchlight event (or `None` when the hook is not mapped or the capture cannot be translated). These events feed drift detection, the lineage view, and SIEM export:

```python
from watchlight_msaf import translate_msaf_event

capture = {
    "hook": "tool_invocation_start",
    "tool_name": "fetch_news",
    "tool_args": {"q": "Q3 revenue"},
}

event = translate_msaf_event(
    capture=capture,
    execution_id="exec_root",
    agent_id="agent-1",
    session_id="sess_42",
    tenant_id="acme",
)

# event["event_type"]                → "plan_observed"
# event["payload"]["intended_tools"] → ["fetch_news"]
# event["metadata"]["source"]        → "msaf.callback"
```

For a batch of captures, use `translate_msaf_events(captures=[...])`. Order is preserved. A capture whose hook is not mapped, whose fields cannot be translated, or that is not a dict is dropped, and the rest are kept. `captures` must be a list or tuple, and `execution_id` and `agent_id` non-empty strings; anything else raises `TypeError` or `ValueError`.

### What each hook records

| Capture `hook` | Event |
|---|---|
| `workflow_run_start`, `agent_step_start` | `execution_started` |
| `workflow_run_complete`, `agent_step_complete` | `execution_completed` |
| `workflow_run_error` | `execution_failed` |
| `tool_invocation_start` | `plan_observed` (one tool per event, under the same tool name as its `tool_call_observed`; withheld when that name was cleaned or is outside the tool-name pattern) |
| `tool_invocation_complete` | `tool_call_observed`, always: a tool name that is missing, not a string or empty once cleaned is recorded as `unknown` (on its plan too); a cleaned name is flagged |
| `chat_completion_request` | nothing: each model call is recorded once, on completion |
| `chat_completion_complete` | `api_request_observed`, with an empty `method` and `path` (the hook sees no HTTP request) |

A tool or model name from which invisible, control or format characters were removed (anything beyond outer ASCII whitespace; a tool name cut at 128 characters counts too) is recorded cleaned and flagged in the event's `metadata`: `"tool_name_cleaned": true` on `tool_call_observed`, `"model_name_cleaned": true` on `api_request_observed`. Such a tool gets no `plan_observed`, so downstream reports a plan/act mismatch for its call instead of matching a lookalike such as `read\u200bfile` to the real `readfile`. A tool whose name is outside the tool-name pattern (letters, digits, `_`, `.` and `-`, at most 128 characters) also gets no `plan_observed`, with the same result. A missing or non-string name is `unknown` and is not flagged.

Every event is one the server accepts and encodes as UTF-8 JSON. When a value is missing or unusable, the translator fills in exactly these defaults: 0 for a counter, `depth` 0 (or 1 under a `parent_execution_id`), `invoke` for the action verb, and `unknown` for a tool or model name. Otherwise it normalizes values, as follows:

- Every free-text value loses surrogates, NUL and other C0 and C1 control characters, then is cut to its bound: 256 bytes for the objective, 128 characters for a tool name, 120 for outcome, intent category, decision, action verb and model name. Tool and model names also lose Unicode format characters (bidirectional overrides, zero-width characters, the byte order mark), so a name cannot display as another.
- A counter (`depth`, `duration_ms`, `actions_taken`, `actions_denied`, `response_status`) that is not an unsigned integer in its field's range, a bool included, is treated as absent: it takes the default it has when omitted (`depth` 0, or 1 under a `parent_execution_id`; 0 for the others on `execution_completed`) or is left out. The start and end of a run are never dropped over a counter.
- `intent_provenance` `declared` and `plugin_derived` are kept; `absent` leaves the objective out; any other value becomes `plugin_derived`.
- A model name that is a URL or carries credentials or a query string is recorded as `unknown`. An error is recorded by its class name only, and only when that name is an identifier. `policy_denied` is true only for `True`. A message's role must be exactly `user` (or `Role.USER`).

**Sub-agents.** The translator reads no parent pointer from a capture. An `agent_step_*` event belongs to a sub-agent only through the ids you pass: for each agent step, call the translator with that step's own `execution_id` and with `parent_execution_id` set to the run that started it. Called with the root run's ids, an agent step's events duplicate the root's.

**What leaves the process.** Besides ids and counters, events carry: the run's objective on `execution_started` (the capture's `intent_objective` string, or else the text of the latest user message in its `messages`, cut to 256 bytes); your bounded strings (outcome, intent category, decision and action verb, up to 120 characters each); tool argument key names and value type names; tool and model names; and exception class names. No argument value, other prompt text or error message leaves the process.

### Wiring in authorization

The translator only records what happened. Authorization is something your code does: you point `watchlight-agent-sdk` at a backend, open a session, and check each action yourself before it runs. Nothing in this package performs that check for you:

```python
import asyncio
from watchlight_core import InProcessClient, WatchlightOtlpExporter, publish_and_export
from watchlight_msaf import translate_msaf_events

# A Cedar policy: the research agent may read, nothing else.
# The principal is the agent's id, Agent::"<agent uuid>"; `principal.name` is
# its registered name (under InProcessClient, the slug it was started with).
POLICIES = [
    {"name": "reader",
     "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'},
]

async def main():
    # Read the OpenTelemetry settings first: a set WL_OTLP_PROFILE with a
    # missing or malformed WL_OTLP_ENDPOINT raises here, before anything runs.
    exporter = WatchlightOtlpExporter.from_env()

    # Developer Edition: decisions run in-process — no server, no network.
    client = InProcessClient(POLICIES)

    agent = await client.resolve_agent("research-agent")
    session = await client.create_session(agent_id=agent["id"])
    if session is None:
        raise RuntimeError("The backend did not open a session")

    # Gate each action against your Cedar policies before it runs.
    decision = await client.authorize(
        principal=f'Agent::"{agent["id"]}"',
        action="read",
        resource="dataset",
        session_id=session.session_id,
        run=session.run,
    )
    if decision["decision"] != "Allow":
        raise PermissionError("Denied by policy")

    # ... your Microsoft Agent Framework agent runs; translate its lifecycle
    # captures into canonical events and publish them as lineage ...
    captures = [
        {"hook": "tool_invocation_start", "tool_name": "fetch_news", "tool_args": {"q": "Q3 revenue"}},
        {"hook": "tool_invocation_complete", "tool_name": "fetch_news", "action_verb": "read",
         "decision": decision["decision"], "tool_args": {"q": "Q3 revenue"}, "duration_ms": 120},
    ]
    events = translate_msaf_events(
        captures=captures,
        execution_id=session.execution_id,
        agent_id=agent["id"],
    )
    # Publishes the events as lineage, then exports them to OpenTelemetry
    # (nothing is exported when WL_OTLP_PROFILE is unset or "off").
    if not await publish_and_export(client, session.run, events, exporter):
        raise RuntimeError("The backend did not accept the lineage events")

asyncio.run(main())
```

In this sample, `authorize` answers `Deny` for a denial and for a server it cannot reach, and the sample raises `PermissionError` for any answer that is not `Allow`, so the action does not run. `create_session` returns `None` when the backend does not open a session, and the sample stops there. That guarantee comes from your code calling `authorize`, checking the answer and not swallowing the exception; an action your code does not check is not authorized. Under `InProcessClient`, publishing appends the events to `.watchlight/audit.jsonl` in the current directory.

### OpenTelemetry export

`publish_and_export` (from `watchlight-agent-sdk`) publishes the events through the backend and, once the backend has accepted them, exports them to OTLP through the exporter you pass. `WatchlightOtlpExporter.from_env()` is the process's exporter for the `WL_OTLP_*` variables: with `WL_OTLP_PROFILE` unset or `off` it exports nothing, and a set profile with a missing or malformed `WL_OTLP_ENDPOINT` raises `OtlpConfigurationError`. Build the exporter before the run starts, as the sample does, so a configuration error stops the program before any action runs and can never cost a run its lineage. Export needs the `[otlp]` extra of `watchlight-agent-sdk` (`pip install "watchlight-agent-sdk[otlp]"`); the variables, the profiles and what is never exported are listed in the `watchlight-agent-sdk` README. Calling `client.publish_events(...)` yourself publishes lineage only and exports nothing.

Tool decisions are counted in `wl.authz.requests` from 0.1.2 on. Each tool call has one `tool_call_observed` record, from `tool_invocation_complete`, with no `metadata.phase`, so OpenTelemetry export (`watchlight-agent-sdk` 0.12.4 or later) counts its `Allow` or `Deny` once in `wl.authz.requests` and the call once in `wl.tool.calls`. Earlier releases tagged the record `completed`, so its decision was not counted. The `plan_observed` event names the tool only and has no `rationale`. For an ergonomic run handle (`submit_plan`, `preflight_step`, `authorize_action`, `complete` / `terminate`) over the same backend, see the [`watchlight-agent-sdk`](https://pypi.org/project/watchlight-agent-sdk/) docs.

### Attributing runs to an AI application

With the Enterprise `ApdpClient`, attribute the run to the AI application the agent belongs to by passing `application_id="<application UUID>"` to `client.create_session(...)`. The id is sent on session create and bound to the run credential; the server refuses the session if the agent is not a member of that application. An agent in exactly one application needs nothing here. This package has no run-start of its own, so it does not read `WATCHLIGHT_APPLICATION_ID` for you — read it in your code (`os.environ.get("WATCHLIGHT_APPLICATION_ID")`) and pass it explicitly; never infer it from prompts or names. It is an Enterprise feature: the in-process `InProcessClient` refuses the field.

## Two backends, same code

|  | Backend | Runs |
|---|---|---|
| **Developer Edition** | `InProcessClient` | The compiled engine, **in-process** — no server, no network. Requires the `watchlight-engine` package. |
| **Enterprise** | `ApdpClient` | The governed control plane: signed lineage, drift detection, fleet-wide governance |

Moving from local development to production is a one-line change:

```python
from watchlight_core import ApdpClient, Credential

# The plugin credential comes from your secret store or the environment
# (WATCHLIGHT_PLUGIN_TOKEN), never from source code.
client = ApdpClient(
    "https://watchlight.your-company.example",
    credential=Credential.from_default(),
)
```

## Links

- Documentation: https://docs.watchlight.ai/de
- Website: https://watchlight.ai

## License

Apache-2.0
