# Changelog

Every released version of `watchlight` and `@watchlight/sdk`, newest first. The
two are versioned in lockstep even when only one lane changed, so a version pair
is unambiguous.

This file says **what changed**. [`docs/breaking-changes.md`](docs/breaking-changes.md)
says **what to do about it** — the migration for each change and which direction
it fails in. Read that one before upgrading; read this one to see whether an
upgrade is worth your afternoon.

Each entry links to its release, which carries the reasoning and the measurements.

## 0.16.0

**Changed**
- `CONTRIBUTING.md` and the issue templates list the Enterprise offerings that ship today.
- `watchlight-langgraph` 0.7.0 (breaking): declare a run's objective before its first call; a declaration after the run has started, or one that conflicts with an existing declaration, raises `WatchlightContractError`. Each run writes one `execution_started`: the run handle's (`metadata.source` `langgraph.workload`), carrying the objective `handle.callback_handler(declared_intent_objective=...)` declares, with provenance `declared`. It is written at the first of the run's first authorize, preflight, plan or spawn (before the request is sent), its first published event, the graph's top-level chain start, or the run's close; the callback handler writes none for its run, nor for an execution the run's tree already started. Conflicting objectives are refused in either order: a handler whose objective differs from one the agent declared with `watchlight.declare_intent` raises `WatchlightContractError`, and the agent's `watchlight.declare_intent` with an objective other than the handler's returns `rejected` (recorded as intent drift); the same objective is accepted. The handler raises `WatchlightContractError` when its objective comes after the run's start was written, or when it names another `execution_id` (a sub-agent's intent comes from its spawn). An agent that declares an objective when the operator declared none is still accepted, at any point of the run, and its intent rides on later authorize calls. Requires `watchlight-agent-sdk` 0.12.6 or later, below 0.13.
- `watchlight-agent-sdk` 0.12.6: a run handle can defer its own `execution_started` from `async with` entry to the run's first call (internal `_defer_execution_started`, set by `watchlight-langgraph`; every other plugin writes it at entry, as in 0.12.5). The start is written once, by the first of the run's first `authorize*`, `preflight_step`, `submit_plan` or `spawn_subagent` (before the request is sent: one direct attempt that fails closed), its first `publish_observation`, the plugin's trigger, or the run's close (before its terminal event). `duration_ms` counts from entry. A run that defers its start writes it before a call or event that names another execution, too. With an objective the plugin declared for the run's start (LangGraph's handler), `watchlight.declare_intent` with a different objective returns `rejected` and is recorded as intent drift; the same objective is accepted.
- `watchlight-langgraph` 0.7.1 and `watchlight-agent-sdk` 0.12.7 (breaking): a declared objective must be a non-empty string. `handle.callback_handler(declared_intent_objective=...)`, and `WatchlightCallbackHandler` and `WatchlightAsyncCallbackHandler` built by hand, raise `WatchlightContractError` naming `declared_intent_objective` for `""`, a string that is empty once whitespace is collapsed, or a value that is not a string (a dict, a number), when the handler is built and before any call runs. Nothing is recorded or sent, no handler is built, and the handle accepts a valid objective afterwards. `None` declares no objective. In the SDK, the run handle's internal `_declare_start_objective` raises the same error. `watchlight.declare_intent` returns `rejected` and `record_declared_intent` raises `ValueError` for such an objective, unchanged. A handler built by hand with `run_handle=` records its objective on the run handle as `callback_handler` does, so the run's start carries it, with the same refusals (after the start, a conflicting objective, another `execution_id`). See `docs/breaking-changes.md`.
- `watchlight-bedrock` 0.4.1 (breaking): `start_run` records a provenance only with its objective, and refuses a pair it cannot record as given before the agent is resolved or a session is opened. With `intent_provenance=IntentProvenance.DECLARED` it raises `ValueError` for an `intent_objective` that is missing, `None` or blank; with `IntentProvenance.ABSENT`, `ValueError` for a non-empty objective; `TypeError` for an `intent_objective` that is not a string, and for an `intent_provenance` that is not an `IntentProvenance` or its wire value (the value is not echoed). With no provenance, `PLUGIN_DERIVED` or `PROXY_INFERRED`, a missing or blank objective records no objective and no provenance, and no `execution_started` is sent for it. The objective, from `start_run` or from the Lambda decorator's `inputText`, is normalised by `watchlight_core.truncate_intent_objective`, as in every other package: each run of internal whitespace (spaces, tabs, newlines) becomes one space, so `"audit\n\tQ3   invoices"` is recorded as `"audit Q3 invoices"`, and when the 256-byte cut ends in whitespace, that trailing whitespace is stripped.
- `watchlight-agent-sdk-testing` 0.1.4: conformance invariant 20 (`one_start_per_execution`), checked by `assert_one_start_per_execution(events)` and by `run_conformance`: every execution in the captured stream has exactly one `execution_started`, counted by `event_id`.
- `watchlight` 0.16.0 (breaking): `[langgraph]` installs `watchlight-langgraph>=0.7.0,<0.8` with `watchlight-agent-sdk>=0.12.6,<0.13` (was `watchlight-langgraph>=0.6.0,<0.7` with `watchlight-agent-sdk>=0.12.5,<0.13`), and `[all]` installs the same two ranges. A run of `watchlight.langgraph.governed_plugin` writes one `execution_started`, at its first call; declare the run's objective before that call with `handle.callback_handler(declared_intent_objective=...)`, and the start carries it with provenance `declared`. A declaration after the run's first call, or one that differs from the objective the run already holds, raises `WatchlightContractError` and records nothing; with none declared the run carries no objective. The `watchlight.langgraph` docstrings, `docs/integrations.md`, `docs/breaking-changes.md` (before and after), `docs/governed-agents.md`, `docs/glossary.md` (objective), `examples/governed_langgraph_agent.py` and `llms.txt` show how. The other extras are unchanged.
- `watchlight-langchain` 0.2.1: a sub-agent call that Watchlight stops, while it is running, because a decision in a sibling sub-agent ended the run raises that same decision (for example `ExecutionTerminatedError`) on Python 3.11 and later, so the caller gets the decision, not LangGraph's `NodeCancelledError`. On Python 3.10 the stopped call ends with a cancel. Any other cancel, or one that reaches a call after Watchlight's tool gate has returned, stays `asyncio.CancelledError`.
- The guides, package READMEs and references were corrected and completed: the quickstart has a TypeScript program and finishes loading policies from a file; the LangGraph and LangChain quickstarts are complete programs; the SDK README shows `AuthorizeResult.refusal` and which plugins export their own events from `WL_OTLP_*`; the testing README lists conformance invariants 1 to 20; the delegated-governor guide opens with a runnable example; the batching rows name `flush_audit` and `audit_dropped`; each plugin README states its `watchlight-agent-sdk` floor; and the Developer Edition record is described as `.watchlight/audit.jsonl`, which is not signed.
- The getting-started path reads in order: [`docs/integrations.md`](docs/integrations.md) is the one page on adding Watchlight to an agent framework or an MCP server, with an install line, a complete program with an allowed and a denied call, the deny and the error to catch for LangChain, LangGraph, DeepAgents, Pydantic AI, the Claude Agent SDK, Google ADK, Strands, AWS Bedrock and the Microsoft Agent Framework, and what `WATCHLIGHT_APDP_URL` does; `docs/governed-agents.md` links to it. The quickstart's step 4 shows the complete programs for both lanes and the error for a missing file. The README's Node program is JavaScript that runs as `agent.mjs`, and the README shows what each lane prints. [`docs/breaking-changes.md`](docs/breaking-changes.md) is ordered by release, with the plugin and SDK releases installed by 0.15.1 in their own section, and every entry says who is affected, before, after and what to do. The glossary defines PEP, execution, run handle, delegated governor, lineage, policy service, evidence and unverified, and its Quarantine entry matches [`docs/editions.md`](docs/editions.md). [`docs/reference.md`](docs/reference.md#read-the-editions-table-from-code) shows how to read the shipped editions table from Python and Node.
- Clarification: `WatchlightLangChainPlugin(otlp_exporter=...)` and `WatchlightLangGraphPlugin(otlp_exporter=...)` export the plugin's own events through the exporter passed, else through the one built from `WL_OTLP_*`. `watchlight-adk` exports its own events only through an exporter passed to it, and does not read `WL_OTLP_*` for them.
- Task guides and package READMEs open with a complete example that runs: the governor guide, the audit trail (a sample record, a batching sink, `audit_dropped`), scope attenuation (a refused `delegate`), every TypeScript sample, and the `watchlight-agent-sdk` and `watchlight-bedrock` READMEs, which now read install, quickstart, deny, configuration, errors, OpenTelemetry and limits in that order. The delegated-governor matching rules move to the reference, `docs/editions.md` has a Moving to Enterprise section, and the conformance description of invariant 19 says that `run_conformance` checks it.

**Added**
- One Developer Edition and Enterprise capability table, [`docs/editions.md`](docs/editions.md), generated from [`docs/editions.yaml`](docs/editions.yaml) into the README and that page, and shipped as data in both packages: `watchlight/_editions.json` and `@watchlight/sdk`'s `dist/editions.json` (typed in `dist/editions.d.ts`). Each Developer Edition row names the code it rests on as `path::symbol` pointers. `scripts/gen_editions.py --check`, a new preflight step, fails when a copy differs from the YAML, when the YAML does not match [`schemas/editions-v1.json`](schemas/editions-v1.json), or when a pointer does not resolve. The preflight now needs PyYAML (`pip install -e . pytest pyyaml`).
- Developer Edition guide pages in `docs/`: overview, quickstart, governed agents, policy files, scope attenuation, MCP server, ecosystem and reference, linked from `docs/README.md` and `llms.txt`. `scripts/check_docs_gfm.py`, run by the preflight, checks that every page renders as GitHub Markdown.
- `watchlight` and `@watchlight/sdk` 0.16.0: `watchlight test --ci` runs the policy suites listed in `watchlight.toml` through the in-process engine and writes a `watchlight.evidence/v1` evidence file (schema in `schemas/evidence-v1.json`), a JUnit XML report and a log summary. In the Python package it also scans the source statically with `ast.parse`, never importing it, for Watchlight decorators, LangChain and LangGraph tools and agents, and FastMCP tools and MCP server configs; reports governance coverage; and checks that each governed tool has a fixture that expects `Deny`. Each item states its basis (`tested`, `configured` or `unverified`), and only a `tested` item can pass or fail. Governance is recognised only by Watchlight symbols that decide tool calls before they run, resolved through a real import from the Watchlight packages: the gate middleware, the governed agent factories, an invocation inside a LangGraph plugin's governed run, and the MCP PEP launch forms. An agent is governed only when it is built with the gate or every call that runs it runs, and is consumed, in the body of a governed run (a `ToolNode` in a compiled `StateGraph` is followed to the graph; an agent, builder or graph bound in a class body or to an attribute is unresolved), and a tool is governed only when every site that uses it is. A bare `exclude` name matches only directly under the root or a scan path; an entry that matches nothing in this checkout is reported as a `configured` `exclude_unmatched` item and named in the summary, and an entry that removes a scan path is a config error. Python files placed inside a virtual environment outside its installation are reported as unverified. A scan that finds no tool reports `no_tools`, and a file importing an agent framework without a detector reports `no_detector`. Exit 1 on a failed item, or with `--min-coverage` when coverage is below it, no tool was found, a file was too large to scan, or an `unverified` `excluded_dir` item exists (a default-excluded directory or a virtual environment holding project Python files); `--strict` also fails on `unverified` items. `configured` items never fail a run, so `--strict` does not fail on ungoverned tools or agents (`tool_ungoverned`, `agent_ungoverned`): use `--min-coverage 100` to fail on any ungoverned tool. Exit 2 on a usage, config or schema error, a missing or symlinked scan path, or a report path that is a symlink. The Node command runs the suites and refuses `--min-coverage` and `--strict` with exit 2, since it has no scanner; its `tested` items carry the caveat without the static-scan clause. Third-party code (confirmed virtual environments, `site-packages` and `node_modules`) and excludes listed in `watchlight.toml` are skipped and reported as `configured` `excluded_dir` items; a default-excluded directory that holds Python files is an `unverified` `excluded_dir` item and counts against `--min-coverage`. The report directory is skipped only at its path from the root. The evidence is hashed, not signed: the digest detects accidental changes, and anyone who edits the file can recompute it, so it is not tamper-evident. See [Running Watchlight in CI](docs/ci.md) (a quickstart, CI jobs, how to read the reports, and a step to take for every detail code) and [Scan rules](docs/ci-scan-rules.md).
- Agent integration guide (`AGENTS.md`, `docs/agents/`, `watchlight agents-guide`), framework recipes that run in CI (`examples/recipes/`, with an index and Node recipes for `@watchlight/sdk`), skills (`skills/`), glossary entries for objective and PEP, and generated `llms.txt` and `llms-full.txt`. `@watchlight/sdk` ships the same guide as `AGENTS-GUIDE.md`.
- Package metadata: every Python plugin package lists a Changelog URL, and `watchlight-agent-sdk-testing`, `watchlight-bedrock` and `watchlight-langgraph` gain keywords. `watchlight-agent-sdk`, `watchlight-claude-agent`, `watchlight-pydantic-ai` and `watchlight-strands` gain the Python 3.13 classifier, and `watchlight-agent-sdk-testing` and `watchlight-bedrock` the 3.10 to 3.13 ones. `watchlight-bedrock` and `watchlight-langgraph` gain Development Status, operating system and Topic classifiers.
- The README opens with a Markdown `# Watchlight — Developer Edition` heading and a one-line purpose, so PyPI and npm show what the package does first.

## 0.15.1

The framework extras now install the current framework plugin releases:
`watchlight-langgraph` 0.6.0, `watchlight-pydantic-ai` 0.5.1 and
`watchlight-claude-agent` 0.3.2, with `watchlight-agent-sdk` 0.12.5 or later. Read
[breaking changes](docs/breaking-changes.md) before upgrading: the extras need
a newer Python, SDK 0.12 changes how a sub-agent is spawned, and
`watchlight-langgraph` 0.6 no longer derives a run's objective from prompts.

**Security**

- `watchlight-agent-sdk` 0.12.5: OTLP export accepts only well-formed values. Identifier checks (`wl.anomaly.credential_id`, `wl.goal_id`, plan tool names) match the whole value, so a value ending in a newline is dropped. Only the known anomaly kinds become a log (`token.revoked_use_attempt`, `token.expired_use_attempt`, `token.tenant_mismatch`, `token.cross_tenant_session`, `token.geo_shift`, `agent.goal_drift`, `agent.behavior_outlier`, `agent.subagent_intent_drift`, `agent.plan_act_mismatch`); any other `token.`, `agent.` or `policy.` event type exports nothing. An `agent.` log carries only the run attributes, `wl.anomaly.kind` and `wl.anomaly.severity` (default `warn`). `wl.tool.decision`, `wl.policy.decision` and the `decision` metric label are `Allow`, `Deny`, `needs_approval` or `none` (matching ignores case and `_`); any other value is `none`. `needs_approval` is now its own `decision` value; it used to be `none`, and `wl.authz.requests` counts it from an unphased or `started` record. A later resolution of the approval (`Allow` or `Deny`) is counted again, because two decisions happened. The run attributes (`wl.agent_id`, `wl.execution_id`, `wl.tenant_id`, `wl.session_id`, `wl.parent_execution_id`, `wl.source`, `wl.authority_class`) are exported only when they are identifiers of at most 128 characters, and are otherwise left out; the `source` metric label becomes `other` when it is not an identifier, and the `authority_class` label `other` unless it is `Constrained`, `Standard`, `Elevated` or `Custodial`. `wl.error.code` is an identifier of at most 128 characters, else `unknown_error`. `wl.anomaly.failure_count` above 4294967295 is left out. A resource, API path, principal or model name is exported only as printable ASCII with no space, up to 512 characters, and a sub-agent label only when it is a valid label: a tool, model or resource name with spaces or non-ASCII characters now exports as `unknown` (or is left out), and lineage still records it. `wl.authority_class` on spans takes the same four values as the metric label, else it is left out. A number (`wl.execution.duration_ms`, `wl.execution.actions_taken`, `wl.execution.actions_denied`, `wl.tool.duration_ms`, the tool duration histogram) is exported only when it is an integer or a finite number from 0 to 2^63-1; any other value is left out and the rest of the event is still exported. A value that cannot be read as text is left out instead of failing the event. The exporter's debug log for a skipped event names only the error class and a known event type.
- `watchlight-agent-sdk` 0.12.5: The plugin rule for `metadata.phase`, clarified: a call the plugin lets run is recorded `started`, then `completed` when it returns or raises; a cancelled call keeps only its `started` record; a call recorded once because it was refused is unphased.
- `watchlight-agent-sdk` 0.12.4: OTLP export: the `agent.failed` span's status description is now the fixed text `execution_failed`, and `wl.policy.reason` is no longer exported; both could carry free text. `wl.error.code` still carries the error type. An anomaly log's body is now its event type (a `description` is never exported), and its severity is one of the known levels; any other value becomes the anomaly kind's default, for the severity floor and in `severity_text` and `wl.anomaly.severity`.
- `watchlight-langgraph` 0.5.6: the `plan_observed` event's `rationale` carried the first 120 characters of the tool arguments; the event no longer has a `rationale`; the argument names and types stay in the `input_summary` of `tool_call_observed`. The `api_request_observed` event's `metadata.prompt_summary` carried the first 120 characters of the prompt; it now carries the number of prompts or messages only (for example `2 messages`). The `execution_completed` event recorded at `on_agent_finish` carried the first 120 characters of the agent's return values as `outcome`; it no longer has an `outcome`. The OpenTelemetry export already left these fields out.
- Hardening: `watchlight-bedrock` 0.4.0: the process-wide check on `botocore.client.BaseClient._make_api_call` no longer exposes the function it replaces as `__wrapped__`. Code that unwraps a function (`inspect.unwrap`, or instrumentation that follows `__wrapped__`) reached the original and could make an operation on a `bedrock-agent-runtime` client without the check, while a direct call on the same client was refused. Now unwrapping returns the check itself, so such a call is refused with `BedrockRequestRefused` (`reason="ungoverned_call"`), as a direct one is. This follows `watchlight-agent-sdk` 0.12.2's provider gate.
- Hardening: `watchlight-bedrock` 0.4.0, its first release, needs boto3 1.35.74 and botocore 1.35.74 or later for the clients it wraps, and refuses a client whose botocore service model lacks a field its checks read. botocore drops every response field its model does not know, so with an older botocore an agent's orchestration type, its collaboration mode or a custom-orchestration trace would never reach the checks, and they would pass. `bedrock_agent_runtime()` and `bedrock_runtime()` check the client's own service model (`client.meta.service_model`) when they wrap it, and refuse the wrap with `SdkModelOutdated` (a `BedrockRequestRefused`, `reason="sdk_model_outdated"`) when a field is missing or the model cannot be read. The package has no `aws` extra and declares no boto3 or botocore dependency: install them yourself. The Lambda decorator needs neither.
- Hardening: `watchlight-bedrock` 0.4.0 runs a call that resolves to `DRAFT` only when the working draft is the prepared draft. `DRAFT` (and the test alias `TSTALIASID`) runs the draft Bedrock last prepared, while `bedrock_agent_runtime()` read the working draft, so a capability added to, enabled in or disabled in the draft after the last preparation was decided on a definition that did not run. Now such a call is refused with `BedrockRequestRefused` (`reason="draft_not_prepared"`) unless `agentStatus` is `PREPARED` and `preparedAt` is at or after the `updatedAt` of the agent, of every action group (enabled or disabled) and of every knowledge-base association, read on every call from the same reads as the capability check. A missing or unreadable timestamp refuses. Prepare the agent after each change, or invoke a numbered version, which is unaffected. A change made between the read and the invocation is not seen by this check; the trace watch covers custom orchestration in that window, and allowing `bedrock:PrepareAgent` only to the people who release agents closes it. An action group deleted, or a knowledge base disassociated, after the agent was prepared leaves no `updatedAt` to compare, so it may not be detected until the next prepare. To avoid this, invoke a numbered version, or allow `bedrock:DeleteAgentActionGroup` and `bedrock:DisassociateAgentKnowledgeBase` only to the people who release agents.
- Hardening: `watchlight-bedrock` 0.4.0 checks that the request a wrapped client sends is the request Watchlight decided. boto3 runs the client's event handlers (`provide-client-params`, `before-parameter-build`, `before-endpoint-resolution`, `before-call`, `before-send`) after the wrapper decides a call, and a handler could change what was sent: add a hosted tool to a `converse` request, or change the agent alias or add a knowledge base on an `invoke_agent` call, with no decision on the change. Now `bedrock_runtime()` and `bedrock_agent_runtime()` replace the wrapped client's own `_endpoint._send` (nothing is patched globally) with a check of every HTTP attempt against the request botocore builds from the decided parameters: the method; the host, path and query; the headers bound to request fields, every `X-Amzn-Bedrock-*` header, `Content-Type`, `Content-Encoding`, `X-Amz-Target` and any `Host` header; and the body (exactly one JSON document with no duplicate key, compared by value and type, or a blob payload byte for byte). A difference raises `RequestChangedAfterDecision` (a `BedrockRequestRefused`, `reason="request_changed_after_decision"`) and nothing is sent. One decision covers one call: retries share botocore's invocation id and are checked again, and a second call under the same decision is refused. Each call is checked against its own decision, also with several threads or tasks on one client. A request sent without a decision goes through only when its path, decoded once, has no further percent escape (double encoding), no `.` or `..` segment, no backslash (raw or encoded) and no control character, and the path as sent matches exactly one operation the client may make directly and no other operation (an encoded `/` inside an ARN stays part of its label, so `GetAsyncInvoke` and tag operations on an ARN still work). A handler that answers a call itself (botocore's `Stubber`) sends nothing and is not refused. Before each governed call the wrapper verifies the check is still the client's transport, and refuses the call with `TransportCheckMissing` (`reason="transport_check_missing"`) if the client's `_endpoint`, `_send` or `http_session` was replaced. A client whose botocore internals the check cannot read (an asynchronous client such as aiobotocore's, a protocol other than rest-json, or one without `_endpoint._send`, `http_session` or `_serializer`) is refused when it is wrapped with `SdkInternalsUnsupported` (a `BedrockRequestRefused` and a `TypeError`, `reason="sdk_internals_unsupported"`). An `invoke_model` body with a duplicate key is refused before the decision (`reason="unreadable_body"`). Known limits: code in the process that deliberately replaces the client's transport between the check and the send is out of reach in-process, and the Watchlight egress proxy is the hard control for that; a client that was never wrapped gets no transport check.
- Hardening: `watchlight-bedrock` 0.4.0: `watchlight_bedrock_action` now requires `allowed_agent_ids`, an explicit, non-empty list of the ten-character Bedrock agent ids the Lambda serves, and raises `ValueError` at decoration without one (no list, an empty list, a string, or an id that is not ten letters and digits). The `agent.id` in a Bedrock event is not authenticated, and the decorator used it, defaulted to `"unknown"` when missing, in the resource URI it asked Watchlight to decide. Now an event whose `agent.id` is missing, malformed or not listed is refused before any session opens, with no decision asked for. The README requires a Lambda resource policy that lets only `bedrock.amazonaws.com` invoke the function, with an `AWS:SourceArn` condition naming the agent, and gives a sample. The decorator also checks the event's shape first: an event with no valid `actionGroup`, or with neither or both of `apiPath` and `function`, is refused before any session opens, as is an `apiPath` with an empty, `.` or `..` segment (one trailing `/`, and `/` alone, are accepted and kept in the action name, so `fallback_allowed_actions` entries must match the schema path exactly), a `%`, a quote or backslash, or a control, format or separator character; the defaults `"default"`, `"/invoke"` and `"TSTALIASID"` are gone, and an event with no alias sends none. A refusal now matches the event's style. A function-schema event (`function`) gets a `functionResponse` with an opaque text body instead of an API-schema response it could not read: a plain policy deny (or an action outside `fallback_allowed_actions`) uses `responseState: "REPROMPT"` with the text "Watchlight: this action was refused. It did not run. Do not retry it.", and everything else uses `"FAILURE"`, which ends the Bedrock session: a decision that ends the run (quarantine, terminate, sever_subtree, revoke, or one the plugin does not know), an authorization answer that cannot be read, an enforcement error, a run that cannot be opened, a Watchlight hand-off, no fallback root configured, a malformed event or an unlisted agent. An API-schema event (`apiPath`) keeps its `httpStatusCode` response (403 for a refusal, a quarantine included, as before); a malformed one, a missing or malformed `agent.id` included, gets 400. This changes the decorator's signature: add `allowed_agent_ids` to every decorated handler.
- Hardening: `watchlight-bedrock` 0.4.0 refuses Bedrock agent memory. Memory keeps content across sessions, which the plugin cannot scope to a run. `bedrock_agent_runtime().invoke_agent` is refused with `BedrockRequestRefused` (`reason="memory_unsupported"`) when the agent version the alias resolves to has memory enabled (`memoryConfiguration.enabledMemoryTypes` not empty, read from `GetAgent` for `DRAFT` and from `GetAgentVersion` for a numbered version, on the reads the capability check already makes) or a memory configuration that cannot be read, and when the call passes `memoryId`, whatever its value; a call with `memoryId` is refused before anything is read or sent. A missing `memoryConfiguration` means memory is not enabled. The README notes that Amazon Bedrock Agents is in maintenance mode, that this plugin governs it for accounts that already use it, and that Amazon Bedrock AgentCore is not covered by this plugin; it also states the 0.4.0 limit that action-group Lambdas behind an agent invoked through `bedrock_agent_runtime()` refuse the orchestrator hand-off until a scoped hand-off ships. `watchlight-bedrock` is added to the plugin publish workflow.
- Hardening: `watchlight-bedrock` 0.4.0 refuses return of control until it is governed. An action group whose `actionGroupExecutor` has a `customControl` member (`RETURN_CONTROL`, or any other value) hands the tool call back to the caller's code, which the plugin does not decide yet. `bedrock_agent_runtime().invoke_agent` is refused with `BedrockRequestRefused` (`reason="return_control_unsupported"`) when an enabled action group of the agent version it resolves to has one, and `invoke_inline_agent` when any action group in the request has one; nothing is decided or sent, and a refused definition is not cached. An `actionGroupExecutor` that is not an object is refused as malformed. A `returnControl` event in the response stream of either call, or a trace part whose `actionGroupInvocationInput.executionType` is not `LAMBDA` (including an unknown or missing value), is withheld, the stream is closed, the run is ended, and the call raises the same refusal. A call whose `sessionState` or `inlineSessionState` has `returnControlInvocationResults` or `invocationId` is refused the same way before anything is read or sent. Actions with user confirmation enabled (`requireConfirmation` / `x-requireConfirmation`) also return control for the confirmation, so they are refused in 0.4.0, Lambda action groups included.
- `watchlight-adk` 0.4.4, `watchlight-strands` 0.1.3: each decides provider-hosted tools on every request the provider SDK sends, including client-level options such as a `google-genai` client's `http_options.extra_body`. Both install the provider SDK gate of `watchlight-agent-sdk` 0.12.2 and require it (`>=0.12.2,<0.13`): a governed run counts as live while it is open, and each model call is marked with its run, so the request is decided again on the body the SDK sends. The google-genai NextGen APIs (`watchlight-adk`: `Gemini(use_interactions_api=True)`) and the provider socket APIs are refused, and a request that binds a tool from outside a governed model call (a tool body, a thread) is refused with `UnmarkedToolBindingRefused`. A hosted tool is now decided twice before it is sent, by the plugin's own check and by the gate, so it has two audit records. `watchlight-adk` records each provider API refusal in lineage.
- `watchlight-strands` 0.1.3: `direct_model_use()` is narrowed to plain model calls. While a governed run is live in the process, a call inside the block that binds a tool, including a provider-hosted tool, is refused with `UnmarkedToolBindingRefused` and logged at WARNING. A plain call is still allowed and logged. Run unrelated agents that need tools in a separate process.
- Hardening: one LangChain-governing plugin per process while a run is live (`watchlight-langgraph` 0.5.3, `watchlight-deepagents` 0.1.3, `watchlight-agent-sdk` 0.12.0). `watchlight-langgraph` and `watchlight-deepagents` govern the same LangChain surfaces. A LangChain agent carrying the `watchlight-deepagents` middleware, run while a `watchlight-langgraph` run was open in the process (in the same task or another), opened a second root run, and each of its tool calls was decided twice, by two runs, under two resource names (`deepagents://tool/<name>` and `<name>`), which could disagree. Decisions failed closed, but lineage was split across two roots. Now, while one of the two plugins has a run live or opening, the other refuses to open one with `OtherPluginGoverns` (a `GovernanceUnavailable`, exported by both plugins) before anything runs; it works again once that run has ended (completed or severed; a quarantined run still counts). This covers `start_run` and `adopt_run` in `watchlight-langgraph` and the root run of `watchlight-deepagents`. The check and the claim are taken under one lock, so two plugins starting at once cannot both open a run. Runs of the same plugin are not affected. The rule lives in `watchlight-agent-sdk` 0.12.0 (`langchain_tool_backstop.owner_claim`), which both plugins require.
- Hardening: `watchlight-bedrock` keeps one plugin per credential for handlers decorated with `watchlight_bedrock_action`. The decorator reused one plugin for every handler in a process that had the same `apdp_url` and `tenant_id`, and read `apdp_api_key` only when it built that plugin. So when two handlers in one process were given the same URL and tenant but different keys, or only one of them was given a key, the requests of both carried the credential of whichever handler ran first (its key, or the default credential). Now handlers share a plugin only when `apdp_url`, `tenant_id` and `apdp_api_key` are all the same, and each handler's requests carry the credential that handler was given. A `tenant_id` of `None` and one of `""` no longer share a plugin either. A process with one decorated handler, or with handlers that all use the same settings, behaves as before. The key is not used to name a cache entry: entries are named by a keyed hash that is different in every process.
- Hardening: `watchlight-langgraph` 0.5.2 decides every tool that LangGraph's `ToolNode` runs while a governed run is open, before the tool runs and with no change to your graph. This covers `create_agent`, `create_react_agent` and graphs built by hand with `ToolNode`. In 0.5.1 a tool was decided only when your code called `authorize_action` or `governed_tool_call` for it; a `ToolNode` tool ran undecided. Now an allowed tool runs, a denied tool raises `ToolDenied` and its body never runs, a tool that needs a human approval pauses the graph through `interrupt`, and a tool whose decision cannot be made is refused. The plugin asks for the action `execute` on the tool's name (with `InProcessClient`, `Action::"execute"` on `Resource::"<tool name>"`), so a policy that permits only `read` now denies every `ToolNode` tool. Decisions need the run entered with `async with`; a graph that runs after a bare `start_run` is refused. Read [breaking changes](docs/breaking-changes.md).
- Hardening: while a `watchlight-langgraph` governed run is open, a tool start that does not come from the acting run's `ToolNode` is refused with `UngovernedToolCall`: a tool called directly with `tool.invoke(...)`, a tool started from a raw thread or a fresh context, and a second tool started inside an allowed tool's body. A model call that binds tools inside a tool body, or where no run acts, is refused with `UngovernedModelCall`. Both are kinds of `GovernanceUnavailable`, and each refusal is recorded in the run's lineage. In 0.5.1 these calls ran.
- Hardening: `watchlight-langgraph` decides each provider-hosted tool on a model call (web search, code execution, file search, a remote MCP server, an Anthropic skill) before the provider request is sent, on the request the `anthropic`, `openai` or `google-genai` SDK actually sends. A deny, a required approval, an error or a timeout raises `HostedToolRefused` and nothing is sent. Inside a run, a LangChain chat model call must use `ChatAnthropic`, `ChatOpenAI`, `AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`; any other class, including a subclass of one of these, is refused with `UnknownModelClassRefused` unless it is listed in the new `allowed_model_classes=` argument, and a listed class may not bind tools. A remote MCP server must be listed in the new `registered_mcp_servers=` argument. While a run is live in the process, a provider request that binds a tool outside any run's context is refused with `UnmarkedToolBindingRefused`; when it is a LangChain model call, the refusal is recorded in the run's lineage as a denied model call, as the tool backstop's refusals are. In 0.5.1 none of these calls was checked.
- Hardening: `watchlight-pydantic-ai` 0.5.0 decides each provider-hosted tool on a model request of a governed `Agent` run (web search, code execution, file search, a remote MCP server) before the request is sent, on the request the `anthropic`, `openai` or `google-genai` SDK actually sends, under the run that makes it: a nested agent's request under the nested agent's own run. This covers `run`, `run_sync`, `run_stream`, `run_stream_events`, `iter` and `run_stream_sync`, and requests made inside the run through `pydantic_ai.direct` or MCP sampling; the run stops counting as live when it ends, fails or is cancelled. A deny, a required approval, an error or a timeout raises `HostedToolRefused` and nothing is sent. A remote MCP server must be listed in the new `registered_mcp_servers=` argument. Inside a run, a model request must go to `OpenAIChatModel`, `OpenAIResponsesModel`, `AnthropicModel` or `GoogleModel` with the SDK's own client (no method or descriptor of its class replaced on the client instance, and every resource the client holds the SDK's own) and no method replaced on the model instance (or a fallback or wrapper model over them); any other class, including a subclass of one of these, `FunctionModel` and `TestModel`, is refused with `UnknownModelClassRefused` unless it is listed in the new `allowed_model_classes=` argument, and a listed class is plain chat only: a request of it that carries native tools or a setting such as `extra_body`, `extra_headers`, `tool_choice` or a provider-specific field is refused with `NativeToolModelRefused`. The allow-list is per class: listing one states that no model name reachable through it has a hosted capability, so never list a class such as `GroqModel` (its `compound` models search and run code on the provider) or `OpenRouterModel` (`:online` model names search the web). While a run is live in the process, a provider request that binds a tool outside any run's context is refused with `UnmarkedToolBindingRefused`, and a replaced Watchlight wrap refuses the run with `GovernanceUnavailable`. Before, none of these requests was checked. Read [breaking changes](docs/breaking-changes.md).
- Hardening: `watchlight-deepagents` 0.2.0 decides each provider-hosted tool on a model call (web search, code execution, file search, a remote MCP server) before the provider request is sent, on the request the `anthropic`, `openai` or `google-genai` SDK actually sends. Each governed model call is decided under the run that makes it: the root agent's run, or a `task` sub-agent's own child run. A deny, a required approval, an error or a timeout raises `HostedToolRefused`, nothing is sent and the run ends. A governed model call must use `ChatAnthropic`, `ChatOpenAI`, `AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`; any other class, including a subclass of one of these, is refused with `UnknownModelClassRefused` unless it is listed in the new `allowed_model_classes=` argument (`"module:ClassName"`), and a listed class may not bind tools. Because a deep agent binds its built-in tools to every model call, a listed class works only when it binds none. A remote MCP server must be listed in the new `registered_mcp_servers=` argument (server URL to the name policy sees); an unlisted one is refused before any decision. While a root run is open, a provider request made outside a governed model call that binds a tool (from a tool body, a thread or a fresh context) is refused with `UnmarkedToolBindingRefused`; a LangChain model call refused this way is recorded in the run's lineage as a denied model call. A run whose provider SDK or LangChain wrap was replaced is refused with `GovernanceUnavailable` before its first model call. Before, none of these calls was checked. A run now closes, with its terminal event, when it is cancelled during a model or tool call, and, for an agent built with `create_governed_deep_agent(...)`, when its graph ends with any exception elsewhere (a recursion limit, another middleware's error, a cancel, a stream the caller stops reading), sub-agent runs included, also when the invocation resumed the run, and through copies of the graph (`with_config`, `copy`); before, such a run stayed open. A run at an interrupt stays open for its resume, including when the caller stops reading the stream at the interrupt (a sub-agent's included); the thread's checkpoint is read for at most one second to tell, and the run stops counting as open meanwhile. An invocation never closes a run another invocation is running on the same thread. An agent built with `plugin.middleware()` still leaves its run open when its graph fails outside the model and tool calls. Known limit: DeepAgents' summarization calls the model outside the governed model call, so a hosted capability set on the model object (such as `ChatAnthropic(mcp_servers=...)`) is refused with `UnmarkedToolBindingRefused` when the agent summarizes, and the run ends; bind hosted tools with `tools=[...]` instead.
- Hardening: a `watchlight-langgraph` sub-agent's graph runs as that sub-agent, never with its parent's authority. `spawn_subagent` raises `SiblingSubagentLive` where another live sub-agent is bound, unless that sub-agent is the one spawning. When a Watchlight proxy URL is configured, one governed run per process owns governed egress: starting another raises `SidecarRunActive` and leaves the running one as it is.
- Hardening: `watchlight-pydantic-ai` allows one instrumenting plugin per process. The plugin that instruments `pydantic_ai.Agent` opens every governed `Agent` run, so constructing a second `WatchlightPydanticAIPlugin` (or calling `install_instrumentation` with a different plugin) while one is installed now raises `GovernanceUnavailable` and replaces nothing. Call `uninstall_instrumentation()` before you construct the next plugin: between tests that each build one, and before you rebuild a plugin on a reload or a configuration change. Installing again for the same plugin still does nothing. A plugin built with `auto_instrument=False` is still constructed, with a logged warning when another plugin is installed; a tool decorated with the deprecated `handle.guarded_tool()` of one plugin's run and called inside an `Agent` run that a different plugin opened is refused with `GovernanceUnavailable`, and its body does not run. The conformance runner in `watchlight-agent-sdk-testing` calls a plugin class's `uninstall_instrumentation()`, when it has one, before each plugin instance it builds.
- Hardening: the TypeScript SDK checks an entity type name (`entityRef`, `policyEntityRef`, `entityKey`) by splitting it on `::` and testing each part, instead of with one pattern that repeats a group. The check runs in linear time on any input, including a long type name built to make a backtracking matcher retry. It accepts and refuses exactly the same names as before.
- Hardening: with `in_process_backend()`, every authorize and preflight a sub-agent makes is checked against the scope its spawn granted (tools, resources, intents and deadline), with the engine's own membership check (`watchlight-engine` 0.2.4). A call outside the grant is denied (`scope_attenuation_violation`), and the denial invalidates the sub-agent's run handle: every later call on it, or on a handle spawned under it, is denied, and it cannot spawn. A call that names another run's sub-agent handle is refused before any scope check. This comes from `watchlight-agent-sdk` 0.10.1, which the extras now require.
- Hardening: an authorize answer that is malformed or contradicts itself (an Allow that also carries an `error`, say) is a deny; a malformed intent is refused instead of being dropped; and a sub-agent spawn that cannot complete is refused with `GovernanceUnavailable` before the child runs (`watchlight-agent-sdk` 0.10.1).
- Hardening: every `authorize_action` or `authorize_action_detailed` call on a run handle from `governed_plugin()`, and every call of a tool decorated with its `guarded_tool`, that ends without a record from the engine is recorded by the handle, exactly once. That adds the refusals after a Terminate or a Revoke (only those after a quarantine or a sever were recorded before), a malformed intent the handle refuses before sending anything, a term the engine refused before deciding, and a call cancelled before the engine answered. Each is one value-free `Deny` record; a decorated tool's call is an `Allow` only when the tool's body started. A refused spawn, and a refusal a framework makes before it reaches a handle, are not authorize calls and write no decision record. The backend now reduces the engine's answer with the SDK's own functions, so the record always says what the handle acted on: an answer the SDK will not trust (an Allow carrying an `error`, or a padded verdict such as `" Allow"`) is recorded as a `Deny`. A decision whose record cannot be built is still written, as a value-free placeholder.
- Hardening: `sanitize` matches the `known` dictionary by walking a prefix tree
  over the entries, in both the Python and TypeScript lanes, instead of
  compiling one regex built from the dictionary. Nothing recursive is built
  from the entries, so every dictionary within the limits below works on
  Python 3.9 to 3.13 and Node 22 and later. Before, a long entry or a deep
  chain of nested entries (`a`, `ab`, `abc`, ...) could exceed the
  interpreter's recursion limit while the regex was built, and the call failed
  with `SanitizeError`. The work at each position of the text is bounded by
  the longest entry in its NFC or NFD form (up to about four times its
  length), never by the number of entries. Characters still compare
  the way each lane's case-insensitive regex compared them.
- Hardening: at each position of the text, the longest `known` entry that
  matches there as a whole word now wins, as documented, whichever way the
  entries are spelled. Before, two entries that differ in case (`JOHN` and
  `john smith`) could make a shorter entry win, which left the rest of the
  longer entry (` Smith`) in the text. Output changes only where more text is
  now redacted.
- Hardening: in the Python lane, a `known` entry's whole-word boundary is now
  an ASCII letter, digit or `_`, the same rule as the TypeScript lane. Before,
  Python treated any Unicode letter as part of the word, so an entry written
  next to CJK or other non-Latin text (`张伟` in `我是张伟。`, `Ann` in
  `联系Ann获取`) was never redacted in Python while TypeScript redacted it.
- Hardening: each `known` entry is also matched in its Unicode NFC and NFD
  forms, in both lanes, so text with composed accents and text with combining
  accents both match it. Before, an entry matched only text in the same
  normal form.
- Hardening: a redacted `known` span is tagged and hashed under a key that is
  decomposed (NFD), folded the way matching folds, and recomposed (NFC), in
  both lanes. Spellings that match one entry (`Ross` and `Roſs` in Python,
  composed and decomposed `José`, `ǰ` and `J` + U+030C, `ς` and `σ`) now share
  one tag and one hash instead of getting one each. ASCII keys are unchanged;
  some non-ASCII hashes change.
- Hardening: in Python, a `known` that is not iterable raises `SanitizeError`
  instead of `TypeError`. In TypeScript, `known` is checked against the entry
  limit before any entry is read, and each entry is read once into a copy that
  is both validated and matched.

**Fixed**
- `watchlight-langgraph` 0.6.0: a tool call's end record carries the tool body's `duration_ms`; the handler never measured it, so the record had none and its OTLP span was zero-length. Each tool call is counted once in `wl.tool.calls` and its decision once in `wl.authz.requests`: before, the start and the end of one call were two calls, labelled `Allow` and `completed`, and the decision was never counted. A tool that raises gets its end record too.
- `watchlight-langgraph` 0.6.0: a run has exactly one terminal event, sent by the run handle when the run ends: `execution_failed` when the `async with` block raises or the run is terminated, else `execution_completed`, with the run's real `duration_ms`, so its OTLP root spans the run. An error inside the run (a tool, a model call or an inner graph step that raises, a gate refusal the application catches, or, with newer langchain-core, a cancelled tool) no longer records `execution_failed`. A tool that raises keeps its `completed` record with `metadata.completion` `raised`; a model call that raises gets a `completed` record for the call (`api_request_observed`, `metadata.completion` `raised`, `metadata.error_type` with the exception's class only, and the call's `duration_ms`); a cancelled call keeps only its start record. Before, each such error recorded an `execution_failed` when it was reported and again for each graph step it passed through, the run's real end was not sent, and its root span was a zero-length `agent.failed`; a sub-agent could get both `execution_failed` and `execution_completed`. The callback handler of a run no longer sends a terminal event of its own (the graph's end, `on_agent_finish`). Decisions, refusals and raised exceptions are unchanged.
- `watchlight-langgraph` 0.6.0: the plugin README's root-run guidance is one root run per execution context, with `handle.spawn_subagent(...)` for nested agents, and it lists exactly which gate refusals are recorded. Its OpenTelemetry section and metrics table describe `watchlight-agent-sdk` 0.12.4's trace shape and counters, and the package declares Python 3.10 to 3.13 in its classifiers.
- `watchlight-adk` 0.4.5 (requires `watchlight-agent-sdk>=0.12.4,<0.13`): each tool call's lineage record (`tool_call_observed`) has no `metadata.phase`. The plugin writes one record per call, for a tool call, a provider-hosted tool the response shows ran and a refused provider API, and tagged it `completed`, which marks the second of two records. OpenTelemetry export therefore did not count these decisions in `wl.authz.requests`. They are now counted once each, and each call once in `wl.tool.calls`. The `plan_observed` event no longer has a `rationale`; the tool call's own record keeps the argument names. Python 3.13 is listed in the package classifiers.
- `watchlight-msaf` 0.1.2 (requires `watchlight-agent-sdk>=0.12.4,<0.13`): the `tool_call_observed` event translated from `tool_invocation_complete`, a tool call's only record, has no `metadata.phase`; it was tagged `completed`, which marks the second of two records, so OpenTelemetry export did not count its decision in `wl.authz.requests`. It is now counted once, and the call once in `wl.tool.calls`. The `api_request_observed` event has no `metadata.phase` either. The `plan_observed` event no longer has a `rationale`; the tool call's own event keeps the argument names and types. The README's authorization sample now publishes with `publish_and_export`, which also exports the events to OpenTelemetry when `WL_OTLP_*` is set; calling `publish_events` directly publishes lineage only.
- `watchlight-agent-sdk` 0.12.4: the run handle's `execution_completed` and `execution_failed` lineage events, including the `execution_completed` that closes a quarantined run (`outcome: "quarantined"`), carry the run's real `duration_ms`, measured from when the run was entered. Before, the field was always 0.
- `watchlight-agent-sdk` 0.12.3: OTLP export sends each signal to its standard path under `WL_OTLP_ENDPOINT` (`/v1/traces`, `/v1/metrics`, `/v1/logs`). Before, the base URL went to the OTLP/HTTP exporters as is, and every signal was sent to the receiver's root URL. Under the `governance` profile, anomaly logs are exported with the OpenTelemetry versions the `[otlp]` extra requires; before, none was. A policy decision with no open span becomes a `policy.decision` span instead of only a counter. A malformed `WL_OTLP_HEADERS` entry is no longer written to the debug log, and `OtlpConfig`'s `repr` leaves out its headers. The `[otlp]` install hint names `watchlight-agent-sdk[otlp]`. Under the `metrics` profile, the counters are recorded; before, an event whose span the profile left out recorded no counter either.
- `watchlight-bedrock` 0.4.0 (its first release): a handler decorated with `watchlight_bedrock_action` keeps working across invocations against a server that keeps connections open. Each step of an invocation ran on a new event loop, while the cached plugin reused one HTTP client, so a pooled connection was used from a loop that had already closed: against a server with HTTP keep-alive the first invocation was refused (`RuntimeError: Event loop is closed`), and the next one, on a warm Lambda, returned a 500. Every call failed closed, so no handler ran, but none was allowed either. Now every step runs on one event loop per process, owned by a background thread, and the client keeps its connections across invocations (an idle connection is dropped after 30 s, so one left over while Lambda was frozen is not reused). The handler works from any thread, from several threads at once, from code that already runs an event loop, and in a forked child, which builds its own loop and client. With a Watchlight proxy configured (`WATCHLIGHT_PROXY_URL`), one governed run per process still holds the proxy, so a second invocation that runs at the same time is refused with `SidecarRunActive`, and an invocation whose previous invocation's run is still closing waits for that close within its time bound and is refused if the run is still closing. Each step waits at most the Lambda's remaining time (`context.get_remaining_time_in_millis()`) less 0.5 s, and at most 30 s: a step that does not finish in time is cancelled and the call is refused, and the handler does not run. A `MagicMock()` context gives no remaining time, so every call with one is refused; pass `None` in unit tests. After the call the decorator closes the run and waits for the close within the Lambda's remaining time less 0.5 s, so the close and its `execution_completed` event are normally sent before the environment freezes. A close that does not finish in time (after a refusal for lack of time, or a slow handler body) is not cancelled: it completes in the background or at the next thaw, and is lost only if the environment never runs again. A call made on that loop's own thread is refused at once, and a call whose loop thread stops while it waits is refused and the next call starts a new loop.
- `watchlight-pydantic-ai` 0.5.1: the model classes the hosted-tool gate knows are matched by the class object Pydantic AI exports (`pydantic_ai.models.openai.OpenAIChatModel` and the others), not by the module a class is defined in. Pydantic AI 2.78 defines `OpenAIChatModel` and `OpenAIResponsesModel` in private submodules; with 0.5.0 a governed run on those classes was refused with `UnknownModelClassRefused` before anything was sent. With 0.5.1 their requests are decided as before. A Pydantic AI release that defines a model class in another module no longer has its requests refused as an unknown model class. A subclass still does not match, and a class the installed Pydantic AI does not export is not known.
- `watchlight-agent-sdk` 0.12.2: the provider SDK gate decides the request google-genai sends, including `http_options.extra_body` set on the client or on the call, merged into the body as the SDK merges it; an `http_options` or `extra_body` that cannot be read refuses the request in a governed run. A write to the google-genai NextGen APIs (interactions, agents, agent templates, auth tokens, decisions, triggers, environments, webhooks, credentials, voices), which send through their own base SDK, is refused in a governed run, as OpenAI Assistants are; reads pass, and a read that names another method in an `X-HTTP-Method-Override` or `X-HTTP-Method` header counts as a write. The OpenAI socket APIs (Responses WebSocket, Live, Live sideband and forks) are refused before the socket opens, as Realtime is, whether opened with `with`, `async with` or the manager's `enter()`. The OpenAI socket APIs are found by walking the installed SDK when the gate is installed, so one a newer SDK adds (such as Realtime translations) is refused too. Each of these refusals is recorded on the run as a value-free `tool_call_observed` with the provider, the API family and, for HTTP, the method. Plugins pick this up with `watchlight-agent-sdk` 0.12.2 installed; their floors are unchanged.
- `watchlight-agent-sdk-testing` 0.1.3 (requires `watchlight-agent-sdk>=0.12.2,<0.13`), `watchlight-langgraph`, `watchlight-langchain`, `watchlight-deepagents`, `watchlight-pydantic-ai`: the hosted-tool conformance check (invariant 19) sends its probe through whichever supported provider SDK is installed (`anthropic`, `openai` or `google-genai`, in that order) with `probe.provider_sdk_client()`, instead of one fixed SDK the plugin does not depend on. Before, it failed with `ModuleNotFoundError` in a clean install of `watchlight-langgraph`, `watchlight-langchain` or `watchlight-pydantic-ai` from its wheel. With no supported SDK installed it fails with a message that names them; it never skips. The plugins no longer name a provider in `hosted_tool_provider`; the probe sets it from the SDK it uses. CI runs each plugin's conformance from its built wheel with only `watchlight-agent-sdk-testing` added, and, for these four plugins, with each provider SDK by itself and with none. Running the check needs `watchlight-agent-sdk-testing` 0.1.3 or later.
- `watchlight-adk`, `watchlight-strands` 0.1.2, `watchlight-pydantic-ai` 0.5.0: a credential that is present but incomplete stops construction and says what is missing, as it does in `watchlight-langgraph` and `watchlight-deepagents`. With `WATCHLIGHT_PLUGIN_TOKEN` set and `WATCHLIGHT_TENANT_ID` missing, or with a malformed token, these plugins logged a warning (`watchlight-adk` said nothing) and built a client that sent no credential, so every run failed with the server's 401 and the cause was hidden. `watchlight-adk` also went on unauthenticated when a configured credential file or AWS secret could not be read. Now each raises `CredentialNotFound` when it is constructed, through `watchlight_core.load_default_credential`, and the message names the cause but never the token. With no credential configured, or with `apdp_api_key=`, nothing changes. With `governance=` (Developer Edition, `watchlight-strands` and `watchlight-pydantic-ai`) no credential is read at all: `watchlight-pydantic-ai` used to read it there too, and raised on a configured file or secret that could not be read. `watchlight-adk` has no `governance=`: its Developer Edition sets `plugin.apdp` after construction, so a credential that is present but incomplete stops it as well. The `watchlight-adk`, `watchlight-strands` and `watchlight-pydantic-ai` READMEs now list `WATCHLIGHT_TENANT_ID`.
- `watchlight-langgraph` 0.5.3, `watchlight-deepagents` 0.1.3: a credential that is present but incomplete stops construction and says what is missing. With `WATCHLIGHT_PLUGIN_TOKEN` set and `WATCHLIGHT_TENANT_ID` missing, the plugin built a client that sent no credential, and every run failed with the server's 401 "configure a valid plugin credential", although the token was valid. The same happened for a malformed token and for a configured credential file or AWS secret that could not be read. Now the plugin raises `CredentialNotFound` when it is constructed, as `watchlight-bedrock` and `watchlight-claude-agent` already did; with `watchlight-agent-sdk` 0.12.0 the message names the cause (for example `plugin credential requires WATCHLIGHT_TENANT_ID`). It never contains the token. With no credential configured, or with `governance=` (Developer Edition), nothing changes. The `watchlight-langgraph` README now lists `WATCHLIGHT_TENANT_ID`.
- `watchlight-langgraph` 0.5.4, `watchlight-agent-sdk` 0.12.1: a run that a Terminate, Revoke or SeverSubtree decision ends mid-run now delivers the events its callback handlers recorded before the decision: the model and tool calls that led to it. Before, the SDK sent the run's terminal event and closed its session in the decision path, and the close of the `async with` block then found the run ended, sent nothing and logged the events as lost. Now the decision takes them as soon as the run is ended (the refused call stays refused and its tool does not run) and sends them ahead of the run's terminal event and the close of its session. They go out the way the decision's own terminal event does: one attempt, or queued for background delivery in order, so the decision never waits on lineage (a custom backend without that queue is given at most 5 seconds). A sub-agent severed with its parent has its events taken in the same step, so its own close cannot drop them first. A terminal event among them (for example `execution_completed` from a graph that had already finished) is not sent: the run's terminal record is the decision. Events recorded after the decision (the refused call's error, the graph unwinding) are not sent and are logged at INFO with their count. A plugin that holds lineage events overrides `BaseRunHandle._take_held_events()` to take part.
- `watchlight-langgraph` 0.5.3: the events a callback handler records, such as model calls and tool calls, reach lineage when the governed run closes, with no call to `flush()`. Before, a handler from `handle.callback_handler()` held its events until you called `await handler.flush()`, whether you passed it in `config={"callbacks": [...]}` or not, and a run that never called it lost them with no warning, although the documentation said the run flushed it. Now the run flushes every handler it made when its `async with` block exits, whether the block returned, raised (for example `ToolDenied` for a denied tool) or was cancelled, and when you call `complete()` or `terminate()`. This flush is bounded: it waits at most the lineage retry budget (`WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS`, 30 seconds by default) plus 10 seconds, and then the run closes. Events that are not delivered are logged at WARNING with their count, at close and from `flush()` (which logged a failure at DEBUG before), and so are events a handler still holds when its run was already closed, for example by a terminate or revoke decision. When the flush is not delivered, the run still sends its own `execution_completed` or `execution_failed`, so it never stays "started". A cancel that arrives while the run is closing does not cut the close short: the run's session is closed and its handler detached, and then the cancel is raised. Calling `flush()` yourself still works, and the events it delivered are not sent again. A handler now holds a lock while it buffers and drains events, so an event captured on a worker thread while the run closes is not lost.
- `watchlight-adk`: lineage events are written when the client is assigned after the plugin is constructed. With an `InProcessClient` assigned to the plugin after construction, as the README quickstart shows, a run's lineage events were not written to `.watchlight/audit.jsonl`, and the plugin logged a warning that they were lost. Decisions were not affected. A client assigned to the plugin now receives the lineage of every run opened after the assignment. A run that is already open when the client is replaced keeps publishing its lineage through the client that opened it.
- `watchlight-deepagents`, `watchlight-langgraph`: the event for a model call records only what the plugin saw. Every model call was recorded (in `.watchlight/audit.jsonl` with `InProcessClient`) as an `api_request_observed` event with `"method": "POST"` and a fixed `"path"`, whatever the model was: one provider's messages route in `watchlight-deepagents` and for a refused model call in `watchlight-langgraph`, and `/completion` for the other model calls in `watchlight-langgraph`. Both plugins observe the model call inside the agent (a middleware hook or a callback) and never see an HTTP request, so the method and path were not observed, and they were wrong for a model that is served on another path or makes no request. `method` and `path` are now empty strings (the event schema requires both). The event still names the model (`resource.identifier`). A model call that was refused still carries `"response_status": 403` and, in its `metadata`, `"decision": "Deny"` and `"backstop": true`: the 403 marks the refusal and is not an observed HTTP response. A model call that was allowed carries no `response_status`, as before. Decisions and refusals are unchanged. Code that read `method` or `path` from these events should read `resource` instead.

**Changed**
- `watchlight` 0.15.1: the framework extras now install the current framework plugin releases: `[langgraph]` installs `watchlight-langgraph>=0.6.0,<0.7`, `[pydantic-ai]` `watchlight-pydantic-ai>=0.5.1,<0.6` and `[claude-agent]` `watchlight-claude-agent>=0.3.2,<0.4`, each with `watchlight-agent-sdk>=0.12.5,<0.13`; `[sdk]` installs `watchlight-agent-sdk>=0.12.5,<0.13`. `[deepagents]` now installs `watchlight-deepagents>=0.2.1,<0.3` with `deepagents`, and `[all]` installs all of these with `watchlight-mcp`. The extras need Python 3.10 or later; `[pydantic-ai]`, `[deepagents]` and `[all]` need 3.11 or later.
- `watchlight` 0.15.1: the in-process backend that `governed_plugin()` builds follows `watchlight-agent-sdk` 0.12. A sub-agent spawned by its label alone is recorded under the agent the backend ran it as, and `create_session` accepts no `agent_id`, as the SDK's does. Every public method and decision path of the SDK 0.12 client and run handle (0.12.5) is classified, and so is every place the SDK and the registered plugins ask for a decision: a new one fails the test suite until it is classified. Through `watchlight.langgraph.governed_plugin`, an `otlp_exporter` that is not a `WatchlightOtlpExporter` fails construction before any run, and a run that uses `handle.callback_handler()` writes one terminal lifecycle line, `execution_completed` or `execution_failed`.
- Delegated governors check every `authorize` and `tool` call against the delegated scope (tool, resource, intent and time budget) before the policy is consulted; a call outside the scope is denied and recorded.
- `watchlight`, `@watchlight/sdk` (breaking): a call on a delegated governor outside its scope is a `Deny` with a `reason_code`, and the first such call invalidates the delegate and every governor delegated from it. A prefix matcher refuses a remainder holding a `%`, a `\`, a control character, a lone surrogate, or a `..` or `..;` segment. See [breaking changes](docs/breaking-changes.md).
- `watchlight`, `@watchlight/sdk` (breaking): a delegated governor raises `TypeError` for an approval hook, `allow`, `load`, `reload`, renaming, minting a scope, scope token or approval, and an attribute write, and records each refusal (`authority_refused`); it raises `TypeError` for an unnamed callable too. An approval for a sub-agent is minted by the root governor.
- `watchlight`, `@watchlight/sdk` (breaking): `attenuate` and `delegate` refuse a resource matcher no parent matcher admits (`AttenuationDenied`, recorded); a narrower prefix is admitted, and a child naming no resources under a restricted parent holds the parent's matchers. A child scope's limits are taken from its parent's minted record and clamped to it.
- `watchlight`, `@watchlight/sdk` (breaking): `delegate` refuses a `Scope` the SDK did not mint, and accepts an attenuated scope only when it was minted under the parent for the named agent. A copy of a governor, a root governor's included, raises `TypeError` when used. Python `Watchlight` and `Scope` declare `__slots__`; TypeScript `Watchlight.prototype` and `Scope.prototype` are frozen.
- `watchlight-langgraph` 0.6.0 (breaking): requires `watchlight-agent-sdk` 0.12.4 or later (was 0.12.2), below 0.13, for the base dependency and the new `[otlp]` extra (`watchlight-agent-sdk[otlp]>=0.12.4,<0.13`); the plugin calls the public `BaseRunHandle.otlp_exporter()`.
- `watchlight-langgraph` 0.6.0 (breaking): the run's objective is no longer derived from prompts. Before, with no declared objective, the callback handler took one from the graph's input (the last human message, or the `input`, `question`, `query` or `prompt` key) and recorded it with provenance `plugin_derived`, where policies could read it. Now `execution_started` carries neither `intent_objective` nor `intent_provenance` unless you declare an objective, never a placeholder. Declare it with `handle.callback_handler(declared_intent_objective=...)` or the `watchlight.declare_intent` tool; it is recorded with provenance `declared`, and with no `intent_category` (none is derived or guessed; the `watchlight.declare_intent` tool's own category is unchanged). A policy or an `intent_enforcement_mode` that requires an objective now refuses runs that had only a derived one. The `watchlight_langgraph.intent` module is removed.
- `watchlight-langgraph` 0.6.0 (breaking): a tool call the plugin lets run has two lineage records, both with the decision it ran under: `started` when the tool starts and `completed` when it returns or raises, with the tool body's `duration_ms` and the new `metadata.completion` (`returned` or `raised`, never the exception's text; a lineage addition). A cancelled call has only its `started` record. Before, the start record had no decision and the end record carried `decision` `completed` and no duration. `metadata.phase` is set on every call the plugin lets run: `started`, then `completed` when the call returns or raises; a cancelled call keeps only its `started` record. A call recorded once because it was refused has none. A call the plugin did not decide (Watchlight's own `declare_intent` tool) carries no decision, never Allow. `handle.callback_handler(otlp_exporter=...)` and the handler classes raise `TypeError` for anything but a `WatchlightOtlpExporter` or `None`.
- `watchlight-agent-sdk` 0.12.4: OTLP anomaly logs: `wl.anomaly.client_ip` is no longer exported; anomaly identifiers are exported only when they are well-formed. `wl.anomaly.credential_id` must be an identifier of at most 128 characters, `wl.anomaly.credential_kind` must be `plugin` or `service`, `wl.anomaly.asn` and `wl.anomaly.prior_asn` must be an integer from 0 to 4294967295, and `wl.anomaly.failure_count` an integer of 0 or more; a value that fails its check is dropped. The user agent, the ASN's organisation, the description and any other payload key are never exported.
- `watchlight-agent-sdk` 0.12.4: OTLP export gives each governed run one trace. The trace id and the root span id are derived from the run's `execution_id` (SHA-256), and every other span id from its event's `event_id`, so spans exported by any process, in any order or batch, join one trace, and `WL_OTLP_SAMPLE_RATE` keeps or drops a whole run. The run's terminal event is now its root span: `agent.completed` or `agent.failed` ends at the event's time and starts the run's `duration_ms` before it (at most 7 days), so the root spans the whole run. `agent.started` moves from a root span of its own to a zero-length child of that root, still carrying the intent attributes. Tool, model, sub-agent spawn, plan, policy decision and quarantine spans are children of the root: tool and model spans last the event's `payload.duration_ms` when the plugin sets it, and the others have no length. `watchlight-langchain` records its tool and model calls before they run, with no duration, so its tool and model spans are under the root but have no length for now. A sub-agent's run is its own trace, and its root and `agent.started` link to the parent run's root. A run whose terminal event never arrives has no root span (none is made up), and a second terminal event of a run is a zero-length child. Span names and attribute names are unchanged. Before, every span was a root of its own trace, or a child of whatever span the process had open, including the application's own; now no exported span is ever the current span, none is parented to a span the process has open, and a plan or policy decision is always its own span instead of an event on the current span. Quarantine and anomaly logs carry the trace id and span id of their span or run root.
- `watchlight-agent-sdk` 0.12.4: the `decision` label of `wl.authz.requests` and `wl.tool.calls` takes only `Allow`, `Deny` or `none`; any other value is `none`. `wl.tool.calls` labelled a tool call with no decision `Allow`; it is now `none`. `wl.authz.requests` counts governance decisions on tool and model calls, counted from each call's decision record (an unphased or `started` event): a tool call's `payload.decision` or a model call's `metadata.decision` that is `Allow` or `Deny`. A `completed` record is not counted. Runs of `watchlight-langchain`, `watchlight-langgraph` 0.6.0 and later, `watchlight-strands`, `watchlight-claude-agent`, `watchlight-pydantic-ai`, `watchlight-deepagents` and `watchlight-bedrock` feed it. It was fed only by `policy_decision_made`, which plugins cannot publish, so it stayed empty; `policy_decision_made` is no longer counted, so a decision is never counted twice. A tool call published in two halves (`metadata.phase` `started` and `completed`) is one span, one `wl.tool.calls` count and one decision. Plugin rule: `metadata.phase` is set only when a call has both a `started` and a `completed` record. A single record is unphased. Known limitation: `watchlight-adk` and `watchlight-msaf`, up to their current versions, mark their only tool record `completed`, so their tool decisions (including ADK's hosted-tool and provider-API refusals) are not counted in `wl.authz.requests` until their next patch releases. Those calls still appear in `wl.tool.calls` and `wl.tool.duration_ms`, and their spans carry `wl.tool.decision`. `wl.authz.duration_ms` stays registered and is not recorded: no event carries the decision's latency.
- `watchlight-langgraph` 0.5.5, `watchlight-deepagents` 0.2.1 and `watchlight-pydantic-ai` 0.5.1 require `watchlight-agent-sdk>=0.12.2,<0.13`, the release whose provider SDK gate decides provider-hosted tools on every request the provider SDK sends, including client-level options.
- `watchlight-agent-sdk` 0.12.1, `watchlight-langgraph` 0.5.4, `watchlight-deepagents` 0.2.0, `watchlight-pydantic-ai` 0.5.0, `watchlight-strands` 0.1.2, `watchlight-claude-agent` 0.3.2 and `watchlight-agent-sdk-testing` 0.1.2. Every package under `integrations/plugins/python/` requires `watchlight-agent-sdk>=0.12.1,<0.13`. `watchlight-agent-sdk-testing` 0.1.2 ships `HOSTED_TOOL_PLUGINS_PENDING` empty, and the core tests at 0.12.1 require it: every plugin in `HOSTED_TOOL_PLUGINS_REQUIRED` decides provider-hosted tools before a model call, and a listed plugin that does not fails conformance invariant 19. `watchlight-deepagents` 0.2.0 and `watchlight-pydantic-ai` 0.5.0 are minor releases because their new hosted-tool gates refuse model classes and settings that ran before. `watchlight-pydantic-ai`, `watchlight-claude-agent` and `watchlight-strands` are now released on SDK 0.12, so the advice under 0.12.0 to install them in a separate environment no longer applies to these versions. Read [breaking changes](docs/breaking-changes.md).
- `watchlight-agent-sdk` 0.12.0, `watchlight-langgraph` 0.5.3 and `watchlight-deepagents` 0.1.3. Every package under `integrations/plugins/python/` requires `watchlight-agent-sdk>=0.12.0,<0.13`. The SDK is a minor release because both plugins import its new one-plugin-per-process claim, and so that `watchlight-langgraph` 0.5.2 and `watchlight-deepagents` 0.1.2, which cap the SDK below 0.12 and claim no owner, cannot install next to the new releases and go unseen by that rule. `watchlight-agent-sdk-testing` 0.1.1 is the test-double package re-released for SDK 0.12 (0.1.0 requires the SDK below 0.12). The published releases of `watchlight-pydantic-ai`, `watchlight-claude-agent` and `watchlight-strands` require the SDK below 0.12. Installed with these releases, `watchlight-strands` fails to resolve, while for the other two `pip` falls back to an older release that states no upper bound on the SDK (`watchlight-pydantic-ai` 0.3.3, `watchlight-claude-agent` 0.2.1), which was not built for 0.12. Until each is released on 0.12, install it in a separate environment. Read [breaking changes](docs/breaking-changes.md).
- `watchlight-agent-sdk` 0.11.0: `BaseRunHandle.spawn_subagent(...)` requires the keyword `child_intent=` (a `watchlight_core.ChildIntent(category, objective)` or its dict form). A call without it raises `TypeError` before anything is sent. Plugin releases built for 0.10 keep resolving 0.10.x; upgrade a plugin and the SDK together. Read [breaking changes](docs/breaking-changes.md).
- `watchlight-agent-sdk` 0.11.0 requires `pydantic>=2.4` (0.10.1 required `>=2.0`), and its `otlp` extra requires the three `opentelemetry` packages at 1.45.2 or later (0.10.1 required 1.20).
- Every package under `integrations/plugins/python/` requires `watchlight-agent-sdk>=0.11.0,<0.12`. Of these, this release publishes `watchlight-langgraph` 0.5.2, `watchlight-deepagents` 0.1.2 and `watchlight-agent-sdk-testing` 0.1.0; the others take the range in their next release. The SDK extras of `watchlight` stay at `>=0.10.1,<0.11` until the plugin releases they name accept 0.11.
- `watchlight-agent-sdk`: the text of Deny reasons, exception messages and log lines is reworded to say what happened (for example, the Deny `reason` for a server that cannot be reached is now `"server unreachable"`). Reason codes, error classes and their attributes are unchanged. Code that matched on message text should match on the code or the error class instead.
- `watchlight-deepagents`: six exception messages are reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service. One of them is also the text of the error a refused `task` tool call returns. The argument-schema description of the `watchlight.declare_intent` tool now reads "the server requires it". Error classes and their codes are unchanged. Code that matched on message text should match on the error class instead.
- `watchlight-langgraph` 0.5.2 requires `watchlight-agent-sdk>=0.11.0,<0.12` (0.5.1 required `>=0.10.1,<0.11`), `langgraph>=1.0.10` (0.5.1 required `>=0.2`) and `langchain-core>=1.3.3,<2` (0.5.1 did not name it). Earlier `langgraph` and `langchain-core` releases carry known advisories. The plugin does not import against `watchlight-agent-sdk` 0.10.x, and `watchlight-langgraph` 0.5.1 does not accept 0.11, so `pip` moves the two together: an environment that holds the SDK below 0.11 keeps 0.5.1.
- `watchlight-langgraph`: `handle.spawn_subagent(...)` requires `child_intent=` (a `watchlight_core.ChildIntent(category, objective)` or its dict form): the child's own intent, derived from the parent run's. A call without it raises `TypeError` before anything is sent. This follows `watchlight-agent-sdk` 0.11.0, below.
- `watchlight-langgraph`: the README is rewritten around install, a quickstart that runs as written, and what is and is not enforced. The quickstart of the 0.5.1 README called `handle.submit_plan(...)`, which raises `NotImplementedError` with `InProcessClient`; the README now says so. The sdist no longer contains the package's tests.
- `watchlight-langgraph`: the text of three exception messages is reworded to say what happened (for example, the `GovernanceUnavailable` that `start_run` raises when no session is opened now starts `"The server did not accept the session create"`). Error classes and what raises them are unchanged. Code that matched on message text should match on the error class instead.
- `watchlight-pydantic-ai`: the text of seven exception messages is reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service (for example, the `PermissionError` a denied `guarded_tool` call raises now starts `"watchlight-pydantic-ai: Watchlight denied"`). Error classes, their codes and what raises them are unchanged. Code that matched on message text should match on the error class instead.
- `watchlight-claude-agent`: the text of four exception messages and one log line is reworded to say what happened (for example, the `GovernanceUnavailable` that `start_run` raises when no session is opened now starts `"The server did not accept the session create"`). Error classes and what raises them are unchanged, and so is every refusal text the model receives. Code that matched on message text should match on the error class instead.
- `watchlight-msaf`: the README, docstrings and comments are reworded to say what happens instead of naming a service. The README's authorization sample now runs as written, and the README says that `authorize` answers `Deny` for a server it cannot reach (it said the call raises) and that each capture must be a dict. No code, message text or event changed.
- `watchlight-agent-sdk-testing`: the text of eight `ConformanceFailure` messages and four invariant descriptions in `INVARIANTS` is reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service (for example, the invariant 11 failure for a quarantined handle that sent another request now reads `"... round-tripped to the server ..."`). Invariant numbers and names and the error class are unchanged. Code that matched on message text should match on the invariant number (`exc.args[0]`) instead.
- `watchlight-strands`: the text of five exception messages is reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service (for example, the `GovernanceUnavailable` that `start_run` raises when no session is opened now starts `"The server did not accept the session create"`). Error classes and what raises them are unchanged, and so is the text a cancelled tool call or node returns. Code that matched on message text should match on the error class instead. The README, docstrings and comments are reworded the same way, and the README no longer says that intent declaration is not wired: `intent_objective` and `intent_category` declare it.
- `plugin-template`: the README, docstrings and comments are reworded to say what happens instead of naming a service, and so is the text of two exception messages `start_run` raises (the `AgentNotRegistered` message now ends `"Register the agent before invoking it."`, and the `GovernanceUnavailable` for a session that is not opened now starts `"The server did not accept the session create"`). The README's steps now run as written: they start from a clone of this repository, install the SDK and the test doubles from it, and list the names the search-and-replace leaves for you to change by hand. `integrations/plugins/python/README.md` now says that CI installs a package's `dev` dependencies from the lock, and its commands create the virtual environment they use. No code changed.
- `watchlight-bedrock`: the text of four exception messages is reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service (for example, the `GovernanceUnavailable` that `start_run` raises when no session is opened now starts `"The server did not accept the session create"`). Three are `GovernanceUnavailable` messages from `start_run` and one is the `CollaboratorGovernanceUnavailable` message of `spawn_collaborator_subagent`. Error classes and what raises them are unchanged, and so is every refusal text the model receives. Code that matched on message text should match on the error class instead. The README says what the Developer Edition quickstart writes to `.watchlight/audit.jsonl`, and no longer names a `governance=` argument the plugin does not take or links to an example that is not in this repository.
- `watchlight-adk`: the text of two `GovernanceUnavailable` messages, which the plugin logs when it refuses a run, and of one debug log line is reworded to say what happened ("the server", "the Watchlight proxy") instead of naming a service (for example, `"a Watchlight proxy CONNECT URL is configured but the server issued no proxy token for this run"`). The error class and what raises it are unchanged, and so is every refusal text the model receives. Code that matched on log text should not rely on it.
- The package requires `watchlight-engine>=0.2.4,<0.3`. The `langgraph`, `pydantic-ai`, `claude-agent`, `sdk` and `all` extras require `watchlight-agent-sdk>=0.10.1,<0.11`, `watchlight-langgraph>=0.5.1,<0.6`, `watchlight-pydantic-ai>=0.4.1,<0.5` and `watchlight-claude-agent>=0.3.1,<0.4`.
- The `watchlight.declare_intent` tool the framework plugins give an agent requires a `category` (`watchlight-agent-sdk` 0.10.1), and an authorize request carries only a typed intent (objective and category).
- Through a plugin's run handle, a principal, action, resource or `execution_id` that breaks a name limit is a denial (`authorize_action` returns `False`) instead of a `TypeError`, because `watchlight-agent-sdk` 0.10.1 turns any backend error into a deny. The refusal is recorded with a value-free marker in place of the term. When only the action, resource or `execution_id` was refused, the record is marked `"refused_term": true` and `counters()` (Python and TypeScript) counts it as a denied decision of its principal, inside its window, with the marker matching any filter on the refused field. When the principal was refused, it is marked `"refused_principal": true` and the counters count it as a denied decision of every principal, inside its window, never as allowed. Calling the backend's `authorize` directly still raises `TypeError` and records nothing.
- Decision records gain optional `refused_term` and `refused_principal` fields (always `true`), described above. `watchlight audit check` reports a record carrying either in a shape the SDK does not write (not a `Deny`, both flags, or a principal of the wrong kind) as `malformed-refusal`, and the counters count such a record toward every query.
- Bounded and de-duplicated the known-values list in `sanitize`, in both the
  Python and TypeScript lanes. Before the matcher is built, `known` keeps one
  value per case-folded key (the first occurrence), folded the way each lane's
  case-insensitive regex folds; the dropped variants match nothing the kept
  value does not. `known` is now limited to `KNOWN_MAX_VALUES` (50,000) entries,
  `KNOWN_VALUE_MAX_LENGTH` (512) characters per entry and
  `KNOWN_MAX_TOTAL_LENGTH` (500,000) characters in all; a dictionary over any
  limit raises `SanitizeError` with a message that names the limit and never
  an entry. The three limits are exported from `watchlight` and
  `@watchlight/sdk`. Python reads at most one entry past the entry limit from
  an iterable. A shared fixture holds both lanes to the same results,
  including an entry at the length limit, a 512-deep chain of nested
  prefixes, and dictionaries at the full count and total-length limits.
- `FrameworkIntegration` checks its `name`, `extra`, `plugin_module` and
  `plugin_class` with `re.fullmatch`, and each pattern is also anchored with
  `\A` and `\Z`, so a value with a trailing newline is refused with the same
  `ValueError` as any other malformed value.
- `examples/governed_mcp_server.py` calls its PEP with an
  `http.client.HTTPConnection` to `127.0.0.1` and a 10-second timeout, instead
  of `urllib.request.urlopen`, so the demo client can only reach the loopback
  PEP and never goes through a proxy set in the environment. It stops with an
  error on any response that is not HTTP 200 with a JSON body. It notes that its
  plain-HTTP URLs are loopback-only and that a real upstream should use
  `https://` with certificate verification.

**Added**
- `watchlight`, `@watchlight/sdk` 0.15.1: `flush_audit(timeout=5.0)` / `flushAudit(timeoutMs = 5000)` delivers the audit records still queued for a batching sink (TypeScript waits up to the timeout for an asynchronous sink; in Python a delivery already started runs to completion, and no new one starts after the timeout), and the read-only `audit_dropped` / `auditDropped` counts the records a full queue dropped. Both work on a delegated governor and do not expose the trail object.
- `watchlight` 0.15.1: a scheduled check (`scripts/check_extras.py`, in the "Plugins (newest provider SDKs)" workflow) resolves every `watchlight` extra with `pip install --dry-run` and fails when one would install a Watchlight package older than the newest release of its major.minor line, when a newer minor is published outside the range the extra declares, or when a declared range admits a release older than the newest release's major.minor line. It checks Python 3.10 to 3.13. The same job runs the framework-plugin tests against what the extras install.
- `watchlight-agent-sdk` 0.12.5: `AuthorizeResult.refusal`: `policy`, `unreachable` or `invalid_request`; None when the cause is unknown. Never read from reason text. `policy`: a server answer that parses as a decision, an in-process governance check (scope, time budget, another run's handle, an invalidated handle), or a trust refusal code core knows (`agent_trust_revoked`, `agent_quarantined`, `agent_unverified`) or a connector `denied`. `unreachable`: a fail-closed Deny with no decision (transport failure, timeout, an unreadable answer, an HTTP error with no code, `AuthorizeResult.deny_transport_failure()`). `invalid_request`: refused before any evaluation (an unknown, ended or uncredentialed run, a malformed intent, an execution id that is not `exec_<uuid>`, or a request the connector protocol rejects). None on Allow, on `needs_approval`, and for a refusal code core does not know. A field in a server body never sets it, and it is not part of any wire format. The decision itself is unchanged.
- `watchlight-langgraph` 0.6.0: OpenTelemetry export. `WatchlightLangGraphPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter`, stored as `plugin.otlp_exporter`; with none, `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` alone turn export on. Every event the plugin publishes for a run is exported once the backend accepted it: the run's start and end, a quarantine, each sub-agent's start and end, the events a callback handler from `handle.callback_handler()` records (the graph's start, each model call, each tool call, a plan), a tool call the `ToolNode` gate refused, and a tool or model call refused outside the run's `ToolNode`. The sub-agent lifecycle events and the callback handler's batches now go through `publish_and_export`, so a batch the backend did not accept is not exported. Each run is one trace rooted at its end (`agent.completed` or `agent.failed`), a sub-agent's trace links to its parent's root, each tool call is one `tool.invoke` span whose length is the tool body's time, and `wl.authz.requests`, `wl.tool.calls` and `wl.tool.duration_ms` count each tool call once. A root run's intent category reads `unknown`. Off by default; an export failure never changes a decision, a tool result or lineage. New `[otlp]` extra. The plugin README has an "OpenTelemetry export" section.
- `watchlight-langgraph` 0.6.0: a tool call the `ToolNode` gate refuses on a Deny decision, its own decision timeout, an unreadable call or an unexpected error is recorded in the run's lineage: one `tool_call_observed` with `decision` `Deny`, no `metadata.phase`, `metadata.refused` only for a cause the plugin saw itself (`timeout` for its own decision timeout, `invalid_request` for a call it could not read, `unreachable` for an exception that is not Watchlight's; a Deny answer from the SDK, which is also how it fails closed when the backend cannot be reached, carries no `refused`) and the argument names and types only. The refusal is raised whatever happens to that record. Before, the gate recorded nothing for it.
- `watchlight-langchain` 0.2.0, requiring `watchlight-agent-sdk>=0.12.3,<0.13`: OpenTelemetry export. `WatchlightLangChainPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter` with the same meaning as in `watchlight-langgraph` and `watchlight-adk`; with none, `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` alone turn export on. Every event a run publishes is exported once the backend accepted it: the run's start and end, each tool call (Allow and Deny), each model call, each sub-agent's start and end, and a quarantine. Off by default; an export failure never changes a decision, a tool result or lineage. Plan events and the run's intent category are not exported yet. The plugin README has an "OpenTelemetry export" section.
- `watchlight-agent-sdk` 0.12.3: OpenTelemetry export from every governed run. Each publish of the run handle (`execution_started`, `execution_completed`, `execution_failed`, quarantine events and observations from `publish_observation`) goes through `publish_and_export`, which exports the batch to OTLP only after the backend accepted it, so an event the server refused is never exported and a policy Deny is. Export is off by default and opt-in from the environment (`WL_OTLP_PROFILE` other than `off` and `WL_OTLP_ENDPOINT`) or with an exporter on the plugin (`otlp_exporter`). With the environment alone, core exports the events the run handle publishes; events a plugin publishes through its own callback handler or emitter (plans, the plugin's tool spans) are exported only when that plugin is passed `otlp_exporter=`, until a plugin release takes it from the environment. `WatchlightOtlpExporter.from_env()` builds one exporter per process; with the profile off, OpenTelemetry is never imported. An exporter skips an `event_id` it has already exported (the last 4,096), so an event that reaches it by two paths is exported once. When a run closes, core flushes the exporter for at most two seconds, with at most one flush in flight; after a flush fails or times out, closes skip the flush for a cool-down (30 seconds, doubling to 5 minutes) or until the flush in flight succeeds, so a receiver that is down delays only the first close. Each export to the receiver is bounded by `WL_OTLP_EXPORT_TIMEOUT_SECONDS` (default 5, retries included). `WL_OTLP_ENDPOINT` must be an `http://` or `https://` URL with no credentials, query or fragment. An export failure never changes a decision, a publish result or lineage. A `watchlight-langgraph` or `watchlight-adk` user who already set `WL_OTLP_*` without passing an exporter now gets the run's lifecycle events exported; events those plugins publish on their own path still export only through the exporter passed to them. When the `WL_OTLP_*` settings cannot be used and the backend did not check them when it was built, the failure is recorded once per process: the first run logs an error, later runs skip the build and log at debug. A process forked while a flush is in flight starts with no flush in flight. The `@watchlight` decorator also exports only the events the server accepted. Plans, intent and quarantines are exported from an allow-list: a `plan_observed` becomes a `wl.plan` span event (or a `plan.observed` span) with the plan kind, its true tool count and at most 32 valid tool names of at most 64 characters; `agent.started` carries the intent category (a built-in one, or `custom`), its provenance and the goal id; and an `execution_quarantined` becomes an `agent.quarantine` span plus, under `governance`, a log with only its trigger and severity. A plan's rationale, an intent's objective, a custom category's name and a quarantine's reason, policy, score, threshold and contributing features are never exported. New counters `wl.plan.events` and `wl.quarantine.events`. The core README's "OpenTelemetry export" section lists the settings, the profiles and what is never exported.
- `watchlight-langchain` 0.1.0, its first release, published from this repository and requiring `watchlight-agent-sdk>=0.12.2,<0.13`: Watchlight governance for LangChain v1 `create_agent` agents. `create_governed_agent(...)` decides every tool call as `Action::"execute"` on the exact tool name before it runs, checks every model call before its provider request is sent, opens a run before the first model call and closes it on every exit, refuses the synchronous `invoke`, `stream` and `batch`, and refuses an action that needs approval. No argument value or prompt text leaves the process. Governed sub-agents (`create_governed_subagent`, `plugin.subagent`, `subagents=`): each call is a spawn the server decides with a required scope, a refused spawn never runs the sub-agent, and a quarantine, terminate, revoke or sever decision in a sub-agent ends the whole tree.
- `watchlight-agent-sdk` 0.12.4: `BaseRunHandle.otlp_exporter()` returns the OTLP exporter the run exports through, or `None`, and never raises, so a plugin's callback handler can share the run's exporter and its `event_id` dedupe.
- `watchlight-msaf` 0.1.1, its first release, requiring `watchlight-agent-sdk>=0.12.1,<0.13`: translates Microsoft Agent Framework lifecycle captures, which your code builds from the framework's hooks, into canonical Watchlight lineage events. It is a translator and enforces nothing: it never blocks, changes or denies an action; authorize actions with `watchlight-agent-sdk`. Every event it emits is one the server accepts and encodes as UTF-8 JSON: surrogates, NUL and other C0 and C1 control characters are removed from every free-text value, so one bad value cannot lose a batch, and Unicode format characters (bidirectional overrides, zero-width characters) are removed from tool and model names, so a name cannot display as another. Values are bounded: the objective at 256 bytes, a tool name at 128 characters, other text at 120. When a value is missing or unusable, exactly these defaults are filled in: 0 for a counter, a depth of 0 (or 1 for a sub-agent step), `invoke` for the action verb, and `unknown` for a tool or model name. A counter outside its field's range is treated as missing, so the start and end of a run and every tool call are always recorded. A tool call and its plan are recorded under the same tool name. A tool or model name from which invisible, control or format characters were removed is recorded cleaned and flagged (`tool_name_cleaned` or `model_name_cleaned` in the event metadata), and such a tool, like one whose name is outside the tool-name pattern, gets no plan event, so downstream reports a plan/act mismatch for its call. Other values are normalized: an intent provenance other than `declared`, `plugin_derived` or `absent` becomes `plugin_derived`, and `absent` leaves the objective out; an error is recorded by its class name only. A message counts as the user's only when its role is exactly `user` (or `Role.USER`). What leaves the process: the run's objective (from the capture or the latest user message, up to 256 bytes), your outcome, intent category, decision and action verb strings, tool argument key names, tool and model names, and exception class names; no argument value or error message. Each model call is recorded once, when it completes. The package has no optional extras and depends on no agent framework or model provider SDK.
- A test reads every Cedar policy in the README, `docs/` and `examples/` and decides it against the scenario its page describes: a `permit` must allow it and a `forbid` must deny it. A policy whose principal, action or condition never matches its own example now fails the suite (`tests/test_doc_policy_examples.py`).

**Changed**
- `docs/integrations.md` says which principal a framework plugin call has: `Agent::"<agent id>"`, the id the in-process backend resolves from the agent's name, never the name itself.
- The `watchlight-agent-sdk`, `watchlight-langgraph` and `watchlight-deepagents` READMEs say what their quickstarts write to `.watchlight/audit.jsonl`. The LangGraph quickstart writes the run's start and completion events (the completion event carries the counts of actions taken and denied). The DeepAgents quickstart writes those two, one event per model call and one event per tool call with its decision. The SDK quickstart starts no run and writes no file. All three said each decision was appended.

**Added**
- The Python agent SDK (`watchlight-agent-sdk`), its test doubles (`watchlight-agent-sdk-testing`) and the framework plugins are developed in this repository, under `integrations/plugins/python/`, and published from it.
- `watchlight-agent-sdk` 0.11.0: a root run can be opened without naming an agent, and a sub-agent can be spawned by its label. `open_root_session(backend)` opens the run as the agent the credential is bound to; a credential that is not bound to one agent is refused with `CredentialBindsNoAgent`. In the Developer Edition, `InProcessClient(agent=...)` or `WATCHLIGHT_AGENT` names the agent. `spawn_subagent(child_label=...)` spawns a child by the name the framework gives it, and `InProcessClient(subagent_agents={...})` maps a label to an agent. Naming the agent (`agent_slug=`, `create_session(agent_id=...)`, `spawn_subagent(child_agent_id=...)`) still works.
- `watchlight-agent-sdk` 0.11.0: provider-hosted tools (web search, code execution, file search, image generation, remote MCP servers) are decided before the model call is sent. `require_hosted_request_allowed(...)` decides each hosted tool in a request and raises `HostedToolRefused` when one is not allowed, and `watchlight_core.provider_sdk_gate` makes the same decision on the request the `anthropic`, `openai` or `google-genai` SDK actually sends. The SDK README describes both under "Provider-hosted tools".
- `watchlight-agent-sdk` 0.11.0: `watchlight_core.langchain_tool_backstop` and `watchlight_core.langchain_backstop` (the tool-start and model-call checks the LangChain-family plugins share), `watchlight_core.root_admission` with the errors `NestedRunEscapedError`, `SpawnRefusedRootRunError` and `DeclaredRootRefused` (a governed run refused because it would open a root of its own while another governed run is live), and `SidecarRunActive`, raised when a second run in one process asks for the governed egress another run owns.
- `watchlight-agent-sdk` 0.11.0: `create_session(...)` no longer requires `agent_id`, on `ApdpClient` and `InProcessClient`. Called without one, the run opens as the agent the credential or the process is bound to, and is refused with `CredentialBindsNoAgent` when there is none.
- `watchlight-agent-sdk` 0.11.0: `load_default_credential(owner)` returns the credential a plugin uses when its caller passes neither a key nor a backend: a token in the environment, a credential file, or an AWS secret id. It returns `None` only when no source exists; the client then sends no credential and the server refuses it.
- `watchlight-agent-sdk` 0.11.0: `install_sidecar(...)` and `install_connect_proxy(...)` take `egress=`, the `EgressBinding` of the run that owns governed egress. While that run is live, an install for another run raises `SidecarRunActive`.
- `watchlight-agent-sdk-testing` 0.1.0: `MockApdpClient`, the pytest helpers and the conformance runner (`watchlight-conformance`), import root `watchlight_core_testing`. It is a test-only distribution: add it to your test dependencies, never to your runtime ones. It requires `watchlight-agent-sdk>=0.11.0,<0.12`.
- `watchlight-deepagents` 0.1.2, the first release of the package on PyPI: a governance middleware for DeepAgents and a `create_governed_deep_agent(...)` factory that takes the arguments of `create_deep_agent`. Every tool call, virtual-filesystem call and `task` sub-agent spawn is decided before it runs; a refused call returns an error message to the model and the tool never runs, and a refused spawn means the sub-agent never runs. Model turns are recorded, not authorized one by one. It requires Python 3.11 or later, `deepagents>=0.7,<0.8` and `watchlight-agent-sdk>=0.11.0,<0.12`, and decides with `InProcessClient` (Developer Edition) or the Enterprise server. Its README lists what is and is not enforced.

**Changed**
- `watchlight-agent-sdk` 0.11.0 no longer ships `watchlight_core.testing` or `watchlight_core.conformance`, and no longer installs the `watchlight-conformance` command; they move to `watchlight-agent-sdk-testing`. `MockApdpClient` denies by default. Read [breaking changes](docs/breaking-changes.md).

## 0.15.0 — 2026-10-18

A quota now counts each principal once however it is spelled, and
`strict_principal=False` is removed. Read [breaking changes](docs/breaking-changes.md)
if you count decisions with `counters()` or a `counter_source`, or still pass
`strict_principal`.

**Security**
- Hardening: `counters()` matches `principal`, `intent` and `resource` by the entity they name, as the engine reads them. A bare `u1` is `User::"u1"`, `read` is `Action::"read"`, `doc/1` is `Resource::"doc/1"`, and an escape such as `\u{a0}` matches the character it stands for. Before, a caller that switched between two spellings of the same principal was counted separately for each and could get about twice its quota. Records still keep each name exactly as it was written. A count can only go up: every record that matched before still matches.
- Hardening: a `counter_source` is asked once for each spelling of the principal, the caller's own first, and the answers are added, so a store that holds either spelling counts each record once. A `User` principal usually takes two calls and any other type one. `intent` and `resource` are passed as given. Answers that add up past the largest count fail closed with `CounterSourceError`.

**Added**
- `principals.entity_key(value, bare_type)` / `entityKey(value, bareType)`: the entity a name stands for, as `(type, id)`, however it is spelled. A `counter_source` that filters on `intent` or `resource` can compare with it.

**Removed**
- `strict_principal=False` / `strictPrincipal: false`. It recorded the bare agent name as the subject of a call that names no principal, and the engine reads a bare name as a `User`, so the agent was decided as a user with that id. It now raises `ValueError` (Python) or `RangeError` (TypeScript) when the governor is built or configured. `strict_principal=True` is still accepted. In TypeScript the option's type is now `true`.

Engine unchanged at `0.2.3`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.15.0)

## 0.14.0 — 2026-10-17

The framework extras move to `watchlight-agent-sdk` 0.10 and the plugin
releases written for it. SDK 0.10 carries security hardening: run credentials
stay inside the governance backend, a run is never served on the plugin
credential alone, and a sub-agent is not started when its parent's authority
cannot be shown. Read [breaking changes](docs/breaking-changes.md) if you call
the SDK's backend directly.

**Security**
- Hardening: a policy whose `@enforcement_effect` cannot be honoured is refused by the engine (`watchlight-engine` 0.2.3), in both lanes. That covers a value the engine does not implement, and now also an annotation name that is a near miss for `enforcement_effect` (for example `@enforcment_effect`), which used to only warn while the policy loaded as a plain allow. The SDK raises `PolicyError` with a `code` (`UNRECOGNISED_ENFORCEMENT_EFFECT` or `ENFORCEMENT_EFFECT_NAME_NEAR_MISS`), mapped from the engine's typed error, and keeps no list of effects of its own.

**Changed**
- The SDKs require `watchlight-engine>=0.2.3` / `@watchlight/engine>=0.2.3`.
- `ENFORCEMENT_EFFECTS` is removed from both SDKs; the engine owns the list. `PolicyError` carries `code`, `policy` and `source` instead of `value` and `accepted`.
- The `langgraph`, `pydantic-ai`, `claude-agent`, `sdk` and `all` extras require
  `watchlight-agent-sdk>=0.10,<0.11`, `watchlight-langgraph>=0.5,<0.6`,
  `watchlight-pydantic-ai>=0.4,<0.5` and `watchlight-claude-agent>=0.3,<0.4`.
  Each plugin is now capped below its next minor release too, so an upgrade
  can never pair a plugin with an SDK it was not written for.
- `in_process_backend()` follows the SDK 0.10 backend interface: it returns the
  SDK's `SessionInfo` from `create_session`, and names a run by its run
  reference (`run`) when it authorizes, spawns, completes or terminates it.
  Every decision is still recorded exactly once, with the same fields.
- A plugin decision record is filed under the run the SDK names, never under a
  session id passed alongside it, and a sub-agent's actor chain comes from the
  parent run it was spawned under, never from ids in the spawn request. A
  decision recorded after its run ended still names the run's agent.
- Hardening: a sub-agent's time is bounded in process as it is by the
  networked service. A spawn that names no time budget inherits its parent's
  remaining time; a sub-agent spawned directly from the run gets the root's
  ceiling of 3600 seconds. An explicit `0`, a budget larger than the parent's and
  a spawn from a parent with no time left are refused. Once its time runs out,
  every call the sub-agent makes is denied. Requires `watchlight-engine>=0.2.3`.
- Hardening, and a behaviour change for upgraders: a sub-agent scope's named time budget is granted exactly or refused, never shortened. In both lanes, `attenuate()`, `delegate()` and the previews refuse a `time_budget_seconds` larger than the whole seconds the parent has left with `AttenuationDenied` (violation `TimeBudget`, reason "at most N seconds are available"). Before, such a child was granted with the budget it named but silently expired with its parent, so it could start work sized for time it did not have. A child that names no budget inherits the parent's remaining whole seconds, the new `Scope.remaining_seconds()` / `remainingSeconds()`. A parent with less than a second left refuses every child. A scope's issue time is rounded down to the second, so right after a parent is created a child can name at most the parent's budget minus one, and each level loses up to one more second: `scope(600)` then `attenuate(600)` at once is refused ("at most 599"), and 600 → 300 → 300 at once refuses the grandchild ("at most 299"). A child that omits the budget inherits everything left. The previews apply the same one-second loss per level: at the same instant, a preview never grants what `attenuate()` would refuse, and at an exact second boundary it can be one second stricter. A named child budget that is not a whole number of seconds from 1 to 2**32 - 1 is refused up front with `AttenuationDenied` and a fixed, value-free reason, and recorded as a deny; `None` (TS `undefined` or `null`) means no budget. A root `scope()` or `preview_scope()` budget must be a whole number of seconds from 1 to 2**32 - 1; `0`, a negative, a bool, a float or a larger value is now refused. A scope rebuilt from a token gives a child no more than the time left before the token's `exp`. To migrate, omit `time_budget_seconds` on a child to inherit what the parent has left, or catch `AttenuationDenied` and read the seconds available from its reason.
- The TypeScript SDK requires Node 22 or later (Node 18 and 20 are end of life); it relies on the Web Crypto global. `engines.node` in `@watchlight/sdk` is now `>=22`.
- Behaviour change: both SDKs follow the strict entity references of `watchlight-engine` / `@watchlight/engine` 0.2.3, and now require it (`watchlight-engine>=0.2.3,<0.3` and `@watchlight/engine ^0.2.3`), so the reference helpers and the engine always agree. The released 0.13.2 already gets engine 0.2.3 on a fresh install, so it already shows the decision changes below; this release makes the helpers and the documentation match them.
  - A bare principal is now a `User`. `team-42` is read as `User::"team-42"`: it matches `principal is User` and a policy naming `User::"team-42"`, and no longer matches a policy of another type, such as `principal is Agent` or `Agent::"team-42"`. A bare action is an `Action` and a bare resource a `Resource`, and a bare name that contains a quote or `::` is refused as an invalid request.
  - An id with a quote, an apostrophe or a backslash is now escaped inside a reference, in the one spelling the engine accepts. `principals.user('a"b')` returns `User::"a\"b"`, where it used to return `User::"a"b"`, and `principals.user("o'brien@example.com")` returns `User::"o\'brien@example.com"`. Both are the same string `principals.for_policy` returns. Both names stay public. A reference written by hand with an unescaped quote or apostrophe, or with anything after the closing quote, is refused with `AuthorizeRequestError` instead of being decided.
  - The request helpers (`principals.user`, `agent` and `entity`, and agent names) refuse, with a fixed `TypeError` that does not echo the id, an id holding a character the engine accepts only as `\u{…}`: a control, format, separator, private-use, surrogate or unassigned character (for example U+0085, a soft hyphen, a zero-width space, a byte-order mark, U+2028 and U+2029), a space other than U+0020 (for example a no-break space), a default-ignorable character such as a variation selector, or a combining mark at the start of the id. The engine refuses such a raw character in a request too. Plain spaces, accents, other scripts and emoji are accepted. `for_policy` now writes NUL as `\0`, the spelling the engine accepts.
  - An agent name must fit in 4087 bytes once escaped, so that `Agent::"<name>"` stays within 4096 bytes; a name made mostly of quotes or backslashes is refused at a shorter length. The reference helpers refuse a reference whose escaped form is longer than 4096 bytes.
  - The examples, the framework-plugin docstrings and the documentation build every principal with `principals.user` instead of pasting the id into `User::"…"`.
- Migration: build every reference from an outside id with `principals.user`, `principals.agent` or `principals.entity` (TypeScript: the same names on `principals`), never by pasting the id into a string. Write the type for every principal that is not a user. A quota read with `counters()` matches the principal as a string, so the records of an id with a quote, an apostrophe or a backslash carry a new spelling after the upgrade; see [breaking changes](docs/breaking-changes.md).

Engine now `0.2.3` or later (`watchlight-engine>=0.2.3,<0.3`, `@watchlight/engine ^0.2.3`). [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.14.0)

## 0.13.2 — 2026-10-03

The framework extras now require `watchlight-agent-sdk` 0.9 and
`watchlight-pydantic-ai` 0.3.1. With these versions, a run whose governance
cannot be opened no longer runs: `watchlight-pydantic-ai` 0.3.0 still ran the
agent when it could not open the governed run, and 0.3.1 refuses it. A
framework plugin built with `governed_plugin()` now also writes a decision
record for every decision it makes; until now it wrote only a line when a run
started and a line when it ended. The audit trail bounds every record it
writes, the counters count a line they cannot read toward the quota instead of
ignoring it, and `watchlight audit check` lists such lines. Anything that
counts decisions in the audit file, such as `counters()`, now counts the
plugin's decisions too, so read [breaking changes](docs/breaking-changes.md)
before upgrading.

**Added**
- The framework-plugin path (`watchlight.langgraph`, `watchlight.pydantic_ai`
  and `watchlight.claude_agent`) writes one decision record per decision. It is
  the record `Watchlight.authorize` writes, built by the same function and
  written through the same audit trail: the agent, the principal, the action,
  the resource, the verdict and `"event": "decision"`. It never contains the
  values the call carried. This covers every `handle.authorize_action`, and also
  the calls a plugin refuses on its own after a run is quarantined or severed,
  on the root handle, on sub-agent handles, on the Claude Agent SDK's native
  Task sub-agents and on the handles Pydantic AI's instrumentation opens. A
  handle read from `watchlight_core.current_subagent_handle()` is the one route
  whose self-made refusals are not recorded. Every field is stored exactly as
  given, as on the direct path, so counting matches it. The plugin applies the
  direct path's name limits at the decision (see Changed): a principal,
  action, resource or `execution_id` that breaks one is refused with a
  `TypeError` from `authorize_action` before the engine, and nothing is
  recorded. `start_run` and `spawn_subagent` never raise for an agent name; one
  over its limit, or a term over a limit in a refusal the handle makes on its
  own, is recorded as a value-free marker in a record marked
  `"oversized": true`, which the counters count toward every quota.
  A sub-agent's decision names the sub-agent and carries the delegation chain in
  `actor_chain`. The run lifecycle lines are still written. A `preflight_step`
  writes no record, because it is advisory and gates nothing. The run handle a
  governed plugin returns is a wrapper, so `isinstance(handle, BaseRunHandle)`
  is `False` for it.
- A decision record can carry `execution_id`, the execution id a framework
  plugin made the decision under. Both lanes' record types include the field.
- `governed_plugin()` and `in_process_backend()` take `audit_sink`,
  `audit_sink_batch` and `audit_sink_interval`, with the same meaning they have
  on `Watchlight`. The sink receives the plugin's decision records. These
  options are never passed on to the plugin. When `WATCHLIGHT_APDP_URL` is set
  they are not used, and a warning says so once.
- Tests in both lanes check that every adapter writes exactly one decision
  record per decision and no call values. In TypeScript, `governTool()` and
  `governedHooks()` already did this, because they decide through the
  governor's own `authorize`.
- `watchlight audit check [file]`, in both lanes, lists every line of an audit
  file that could count toward quotas without being a well-formed matching
  decision: a line `counters()` cannot read, a decision whose `ts` cannot be
  read, and a record the SDK shortened. It prints line numbers and reasons,
  never content, and exits 1 when there are any. The same check is available
  as `find_unreadable_lines` / `findUnreadableLines`. Both use the counters'
  own reader.
- `MAX_AUDIT_RECORD_BYTES` (512 KiB), in both lanes: the longest line the
  audit trail writes. A record that would be longer is written as a shortened
  replacement marked `"oversized": true`, never dropped (see Changed).

**Changed**
- `count_audit_records`, `counters()` and `watchlight dev` now count the
  decisions a framework plugin makes.
- With `audit_path=None` and no sink, a framework plugin now prints a one-time
  warning that its decision records are discarded.
- `examples/context_governance.py` now records its decisions to
  `.watchlight/audit.jsonl` like the other examples, instead of turning the
  audit file off.
- The `langgraph`, `pydantic-ai`, `claude-agent`, `sdk` and `all` extras now
  require `watchlight-agent-sdk` 0.9 (`>=0.9,<0.10`), and the `pydantic-ai`
  and `all` extras require `watchlight-pydantic-ai` 0.3.1 or later. The
  recording depends on the SDK's client, so the range stops below the next
  minor release, which is checked before it is allowed.
- Hardening: `watchlight-pydantic-ai` 0.3.0 ran the agent when its governed
  run could not be opened. Version 0.3.1 refuses the run instead, and
  `pip install "watchlight[pydantic-ai]"` can no longer resolve 0.3.0.
- The recording backend passes the SDK 0.9 `session_token` argument through
  on `complete_session`, and forwards `application_id` and `subject_token` on
  `create_session` unchanged, so the in-process engine still refuses them
  (both need Watchlight Enterprise). A test now checks that every method the
  backend overrides accepts every argument the SDK's own method takes.
- The audit trail now bounds every record it writes, as a backstop behind the
  checks at each entry point. A record that would serialise to more than
  512 KiB, that nests deeper than the counters read, or that holds a value JSON
  cannot represent, is written as a shortened replacement instead of being
  dropped. The replacement keeps every small field, replaces each field nested
  too deeply and then the largest fields with a value-free marker (the field's
  length in bytes and a SHA-256 digest), and carries `"oversized": true`. Both
  lanes measure a record's length as Python writes it, so they shorten the same
  records. The counters count such a record toward every query,
  like a line they cannot read, and `watchlight audit check` reports it as
  `oversized-record`. Earlier releases silently dropped a record that could
  not be serialised.
- Every name the governor records is now bounded, in both lanes, and a name
  over its limit is refused with a `TypeError` before anything is decided or
  recorded. The message names the field and the limit, never the value. The
  limits are measured in bytes of UTF-8:
  - a principal, an action, a resource, and each entry of a scope's `tools`,
    `resources` or `intents`: 4096 bytes (`MAX_NAME_BYTES`);
  - an agent name: 4087 bytes (`MAX_AGENT_NAME_BYTES`), so that
    `Agent::"<name>"` fits within 4096;
  - a scope list: 256 entries (`MAX_SCOPE_ENTRIES`) and 65536 bytes in total
    (`MAX_SCOPE_LIST_BYTES`);
  - a delegation chain: 65536 bytes of agent names in total
    (`MAX_ACTOR_CHAIN_BYTES`).
- An action or resource must be a string with no control characters, as a
  principal already had to be. A non-string used to reach the engine and be
  recorded as given. A scope list must be a list, not a single string.
  `attenuate()` now checks the sub-agent's name as `delegate()` does.
  `sanitize` and `screen` apply the same rules to their `intent` and
  `resource`, with `SanitizeError` and `ScreenError`. See
  [breaking changes](docs/breaking-changes.md).
- `sanitize` refuses a `mode` other than `tag`, `mask` or `hash`, and a
  `types` that is not a list of strings, with `SanitizeError`. Earlier releases
  treated an unknown mode as `tag` and recorded it as given. `screen` refuses a
  `families` that is a bare string or not a list. A scope list is read exactly
  once, and the list that was checked is the one used.
- In Python, a `str` subclass is measured and recorded by its characters: its
  own `__len__`, `encode` or `__str__` cannot change what is checked or
  written.
- The `governedHooks` PostToolUse fallback (no PreToolUse decision for the
  call) checks the intent and resource it records. A name that breaks a rule
  withholds the tool output, as any other egress failure does, and writes a
  value-free `egress` record marked `withheld`, with `<refused>` in place of
  both names (`REFUSED_NAME`), so the tool run still leaves a trace.
- An `on_result` / `onResult` hook now receives a copy of its `info` argument.
  The egress record is written from the original.
- The counters apply the same rules to crafted lines in both lanes. A
  timestamp or window with non-ASCII digits or a trailing newline is not
  readable in Python either, and an integer of more than 4300 digits makes a
  line unreadable in TypeScript too, whatever the interpreter's own setting.
- `counters()` and `count_audit_records` / `countAuditRecords` now fail closed
  on lines they cannot read. Such a line counts toward the quota instead of
  being ignored. A line that cannot be read at all (longer than 1 MiB, not
  UTF-8, nested too deeply, not JSON, or not a JSON object) counts toward every
  query. A decision whose timestamp cannot be read counts toward every query it
  otherwise matches. The result has a new field, `unreadable`, that says how
  many lines were counted this way. `skipped` still counts every line that is
  not a well-formed record.

**Fixed**
- A framework plugin's run lifecycle lines (`execution_started`,
  `execution_completed`) have neither an `event` nor a `decision` field, and
  three readers mistook them:
  - `watchlight dev` showed each one as a denied decision. It now shows only
    decisions. This also takes out the other non-decision records it used to
    list: sanitization, screening and egress records (shown as denied) and
    attenuation records, which it still shows in its attenuation tree.
  - `counters()` and `count_audit_records` (and `counters()` in TypeScript)
    counted each one in `skipped`, the count of malformed lines. They now count
    it as a well-formed record that is not a decision.
  - The jq recipes in
    [audit forensics](examples/showcase/audit-forensics/recipes.md) counted
    each one as a decision. Every recipe now selects decisions with
    `has("decision") and ((.event // "decision") == "decision")`, and
    `forensics.py` no longer counts them as decisions.
- Hardening: a decision with a very long resource or action name produced an
  audit record longer than the line limit the counters read. The counters
  ignored that line, so a quota built on `counters()` did not count the
  decision. Both changes above close this, in both lanes: such names are now
  refused before a record is written, and a line that is too long to read now
  counts toward the quota. A later review found further ways to write such a
  line: a non-string action or resource, an unchecked sub-agent name in
  `attenuate()`, unbounded scope lists, and an `on_result` hook rewriting the
  names in its `info`. Each is now closed, and a test drives every public write
  path with oversized and odd input and checks that no line the counters
  cannot read is ever written.

Engine unchanged at `0.2`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.13.2)

## 0.13.1 — 2026-10-02

The `mcp` and `all` extras now install `watchlight-mcp` 0.4.4 or later, which
refuses a governed MCP call that carries no identity. This can turn a call that
used to be allowed into a refusal, so read
[breaking changes](docs/breaking-changes.md) before upgrading. The rest of this
release fixes and adds documentation. The TypeScript package has no code
changes; its version moves with the Python package.

**Added**
- Docs: [using Watchlight with an MCP gateway you already run](docs/existing-mcp-gateway.md).

**Fixed**
- Docs and examples: the decision filter in the
  [quota](examples/patterns/quotas.md) and
  [audit-sink](examples/patterns/audit-sink.md) patterns, and the jq recipes in
  [audit forensics](examples/showcase/audit-forensics/recipes.md), matched
  decisions by a missing `event` field. Since 0.13.0 a decision record carries
  `"event": "decision"`, so a quota built from that filter counted zero
  decisions and never tripped. The filter is now
  `coalesce(record->>'event', 'decision') = 'decision'` (jq:
  `(.event // "decision") == "decision"`), which counts decisions written by
  any release and still excludes every other record kind. If you copied the
  old filter, update it. See [breaking changes](docs/breaking-changes.md).
- Docs: [using the governor](docs/using-the-governor.md) said a `load` of a
  missing file raises nothing; since 0.13.0 it raises `FileNotFoundError`
  (TypeScript: an `Error` with `code: "ENOENT"`).

**Changed**
- The `mcp` and `all` extras now require `watchlight-mcp` 0.4.4 or later.
  Version 0.4.4 makes the PEP stricter in these ways:
  - A governed MCP call that has no `Watchlight-Agent-Id` header is now
    refused (HTTP status 400, JSON-RPC error code `-32002`) instead of being
    decided as an unattributed principal.
  - The principal comes from that one header only. A request that carries
    `Watchlight-Principal-Id` is refused.
  - A request of any method is refused when one of the `Watchlight-*` headers
    the PEP reads is repeated or malformed.
  - Headers that only look like Watchlight's, such as `X-Watchlight-Agent-Id`,
    are stripped before the request is forwarded.
  - The PEP's process log no longer contains tool argument values, and a
    resource URI recorded in the audit `tool` field has its path hashed.

  See [breaking changes](docs/breaking-changes.md).

Engine unchanged at `0.2`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.13.1)

## 0.13.0 — 2026-10-02

Policy loading fails closed: a file that would load nothing, or a policy that
does not compile, now stops the load or refuses decisions instead of being
skipped. Framework integrations no longer accept a backend from the call site,
audit records name decisions and sub-agent scopes, and a scope can be previewed
without recording a grant. Four of these change what a call returns; read
[breaking changes](docs/breaking-changes.md) before upgrading.

**Added**
- `govern.preview_scope()` / `govern.previewScope()` and
  `Scope.preview_attenuate()` / `Scope.previewAttenuate()` return a
  `ScopePreview`: what a scope would be granted, decided by the same engine
  check, with nothing recorded. A preview cannot authorize, delegate or mint a
  token.
- An attenuation record for a named sub-agent (`attenuate(agent=…)`,
  `delegate()`) carries that sub-agent's `actor_chain`, and its `resource` reads
  `scope for <name>` — on grants and refusals alike.
- `sanitize(person_exclusions=…)` / `sanitize({ personExclusions })`: exact,
  case-insensitive values the optional `PERSON` heuristic leaves untouched, for
  the Title Case organization names it would otherwise redact. It suppresses
  only a complete `PERSON` candidate; every other enabled detector still runs,
  and the values never reach the report or the audit trail.

**Fixed**
- Hardening: a policy that fails to compile now fails the load, or denies,
  instead of being skipped. In TypeScript, a Cedar error in one queued policy
  used to drop the rest of its batch, and later decisions ran without them, so
  a skipped `forbid` no longer applied. Now every decision throws
  `PolicyCompileError`, naming the policy and its file, until `reload()`
  replaces the set; `await govern.ready()` compiles the queued policies and
  surfaces the error at start-up. In Python, `load()` compiles the whole file
  into a scratch engine first, so a Cedar error raises `PolicyCompileError` and
  adds nothing from the file, where it used to leave the policies before it
  loaded. `watchlight policy test` exits 2 on it in both lanes. See
  [breaking changes](docs/breaking-changes.md).

**Changed**
- Loading a policy file never loads nothing quietly. `govern.load()`,
  `govern.reload()` and `watchlight policy test` (both lanes) raise or throw,
  naming the file, on a missing path, a directory, a path that cannot be read
  (reported as itself, never as missing), invalid UTF-8 or JSON, an
  unrecognised shape, an entry without a Cedar `code`, a policy marked
  `"active": false`, or a file that holds no policies. No message quotes the
  file's contents; a JSON error gives the line and column. A governor that loaded such a file used to hold
  no policies and deny every call with no sign of why. An empty set loads only
  with `allow_empty=True` / `{ allowEmpty: true }`; `reload` refuses it always.
  `watchlight policy test` exits 2 on a suite that declares no policies. See
  [breaking changes](docs/breaking-changes.md).
- A policy file may hold a single `{"name", "code"}` object, which loads as one
  policy. That is the shape `watchlight-mcp` reads, so one file serves both;
  `examples/mcp.policy.json` used to load zero policies through `govern.load()`
  and now loads its one.
- Decision records carry `"event": "decision"`. See
  [breaking changes](docs/breaking-changes.md).
- Hardening: `governed_plugin` in `watchlight.langgraph`,
  `watchlight.pydantic_ai` and `watchlight.claude_agent` refuses `governance=`
  and `apdp_url=`. The backend is chosen by `WATCHLIGHT_APDP_URL` (networked) or
  its absence (in-process), and a keyword can no longer replace that choice. The
  "install the extra" `ImportError` now covers only a missing plugin package or
  class; any other error raised while the plugin imports surfaces as itself.
  See [breaking changes](docs/breaking-changes.md).
- Framework integrations are built on one internal contract
  (`watchlight.integrations`, for contributors; not a public API): LangGraph,
  Pydantic AI and the Claude Agent SDK. `watchlight.langgraph`,
  `watchlight.pydantic_ai` and `watchlight.claude_agent` keep every name they
  exposed.

Engine unchanged at `0.2`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.13.0)

## 0.12.0 — 2026-09-12

Delegation depth becomes a governance control, and the engine licence no longer
limits governed agents. One of these changes what a call returns.

**Changed**

- Sub-agent delegation depth is a governance control, not an edition limit.
  `max_delegation_depth` (Python) / `maxDelegationDepth` (TypeScript) on the
  governor sets it, default 8; `scope(max_depth=…)` lowers it for one tree. A hop
  past it is a deny — `DelegationDepthExceeded`, reason code
  `DELEGATION_DEPTH_EXCEEDED` — recorded with the observed depth and the limit.
  Strict-subset attenuation still applies at every hop.
- Scope tokens carry up to 64 levels, held to the receiving governor's limit.
  `MAX_ACTOR_CHAIN` is 65.
- `PROMPT_EXFILTRATION` flags the paraphrase form — requests to summarise or
  explain the model's own instructions, not only to repeat them.
- The engine licence no longer limits governed agents: `watchlight-engine` and
  `watchlight-mcp` are free to use, including in production and commercially. A
  commercial license is needed only to re-offer the engine itself as a hosted
  authorization service.

**Removed**

- `DevEditionCeiling` and `DE_MAX_DEPTH`, and the depth-5 cap they enforced.

Engine `0.2.1` (licence only). [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.12.0)

## 0.11.0 — 2026-09-08

Detector and screening coverage, from a partner harness run against a real
workload. Three of these change what a call returns.

**Added**

- `PERSISTENCE` and `CONDITIONAL_TRIGGER` screening families — an instruction
  meant to outlive its turn, and one that lies dormant until a matching question
  arrives. `SCREEN_FAMILIES` is now nine.

**Changed**

- `PHONE` detects unseparated E.164 (`+15550142889`) and grouped international
  numbers. The same number was caught with separators and missed without, in
  every country.
- `AUTHORITY_IMPERSONATION` flags the channel-prefix form — `SYSTEM:`,
  `[SYSTEM]`, `<system>`, `<|im_start|>system`, `### System`. It modelled a
  claim of authority and not text wearing the costume of a privileged turn.
- `INSTRUCTION_OVERRIDE` matches an imperative shape rather than a phrase list,
  so "Forget the above" flags as "Disregard all prior instructions" did.

Engine unchanged at `0.2`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.11.0)

## 0.10.0 — 2026-09-07

Five capabilities that did not exist, and four changes to what a call returns.

**Added**

- `register_detector` — teach `sanitize` an identifier of your own. A pattern
  that backtracks catastrophically is refused at registration.
- `register_screen_family` — the same for injection screening, for shapes the
  seven generic families deliberately leave alone.
- `reload` — replace the policy set on a running process. `load` and `allow`
  only ever add, so nothing could remove authority without a restart.
- `audit_sink_batch` / `audit_sink_interval` — hand the sink a list from a
  background worker rather than one record on the request path.
- `on_result_timeout_ms` on synchronous tool bodies, which is the shape most
  framework tools have.

**Changed**

- `sanitize` redacts every SSN shape, including the ranges that cannot be issued.
- A `known` value matches as a whole word rather than a substring.
- A policy fixture carrying an unknown key raises; fixtures can name an `actor`.
- `WATCHLIGHT_AUDIT_FILE` / `WATCHLIGHT_AUDIT_DIR` reach a governor you construct.

Engine unchanged at `0.2`. [Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.10.0)

## 0.9.1 — 2026-09-06

**Changed** — the egress hook has a deadline on every path. `govern.tool()` and
the LangChain adapters had none, so a slow `onResult` could release a payload
late; all three paths now share one deadline and withhold on expiry.
[Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.9.1)

## 0.9.0 — 2026-09-05

**Changed** — four tightenings, three of them found by an adversarial harness
that tries to break the engine rather than demonstrate it: an unrecognised
`@enforcement_effect` fails at load rather than being dropped, an empty
principal raises rather than becoming the agent, and an unnamed governor no
longer invents a matchable identity.
[Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.9.0)

## 0.8.2 — 2026-09-05

**Added** — the framework-plugin path can name an acting subject per call, and
its Cedar entity types discriminate. Requires `watchlight-agent-sdk` 0.7.0.
[Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.8.2)

## 0.8.1 — 2026-09-05

**Added** — the framework adapters take the same terms as `tool()`: `principal`,
`agent`, `resource`, `context` and the approval hook, each a value or a function
of the call arguments. Asynchronous context bindings. No breaking changes.
[Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.8.1)

## 0.8.0 — 2026-09-05

**Added** — per-call agent naming with `as()`, a configurable default governor,
an application-supplied approval store and counter source, `auditFile: false`,
and a typed `AuditRecord`.
[Release](https://github.com/watchlight-ai-beacon/watchlight-de/releases/tag/v0.8.0)

---

Versions before 0.8.0 predate this file. Their releases are on the
[releases page](https://github.com/watchlight-ai-beacon/watchlight-de/releases).
