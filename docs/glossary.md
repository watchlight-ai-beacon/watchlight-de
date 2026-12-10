# Glossary

Look a word up, or check one before you invent another.

## The four that carry the model

| Term | What it is | Where to read more |
|---|---|---|
| **Governor** | A `Watchlight` answers one question per call: may this subject, through this actor, take this action on this resource? It fails closed, and it governs only the calls you route through it. | [using the governor](using-the-governor.md) |
| **Subject** | The subject is whoever the call runs on behalf of. You pass it as `principal`. | [identity model](identity-model.md) |
| **Actor** | The actor is the runtime that made the call, and a policy reads it as `context.actor`. There is no request field for it. | [identity model](identity-model.md) |
| **Chain** | The chain is how the acting runtime got its authority: the ordered actors, root first, read as `context.actor_chain`. Outside a delegation it is `[agent]`. | [identity model](identity-model.md) |

A governor is not a sandbox — it cannot stop code that never asks. It is not a
verifier — it authorizes the identity your application asserts.

## Easy to confuse

| Pair | One | The other |
|---|---|---|
| **Subject vs actor** | The subject is *for whom* the call runs, and one person can be the subject of calls from many runtimes. | The actor is *who is running*, and one runtime can act for many people. |
| **Renaming vs delegating** | `as("name")` returns another governor under a different name, acting alone. Only a governor that was not delegated can rename. | `delegate(scope, "name")` narrows authority *and* appends to the chain. |
| **Scope vs policy** | A scope is what `delegate` may hand a sub-agent. A delegated governor's calls are checked against its scope (tool, resource, intent and time budget) before the policy; see [using the governor](using-the-governor.md#a-delegated-governor-checks-its-scope). | A policy decides each call inside the scope. Confining a sub-agent means narrowing the scope *and* writing the policy. |
| **Scope vs goal** | A scope bounds what a delegated agent may *hold*, and a delegated governor checks each of its calls against it. | A goal bounds what a *run* may do: its actions, its spend, its progress. Goals are Enterprise. |
| **Sanitizing vs screening** | Sanitizing strips personal data out of what leaves. | Screening decides whether what arrives is safe to act on. |
| **Approval token vs scope token** | An approval token records that a human confirmed one action, once. | A scope token carries a sub-agent's narrowed authority. |
| **Policy deny vs governance halt** | A policy deny is an answer: the action does not run, the refusal goes back to the agent, and the run goes on. Never retry it. | A governance halt means no answer could be had: the run ends, with no further model or tool call. |

## Terms

| Term | What it means | More |
|---|---|---|
| **Action** | The action is the verb of a request, matched as `Action::"book"`. It is what an `intent` names on a governed tool. | |
| **Agent name** | The agent name is what a governor acts under, stamped on every record and read as `context.actor`. An unnamed governor still runs, but it asserts no actor and records `<unconfigured>`. | |
| **Approval store** | An approval store is a shared store you supply, so a used approval token is recorded once across replicas. It needs one method, `add`, which must reserve atomically. | [destructive actions](../examples/patterns/destructive-actions.md) |
| **Approval token** | An approval token is a single-use grant, minted after a person confirms, that turns one `NeedsApproval` into an `Allow` for that subject, action and resource. | [human in the loop](../examples/showcase/human-in-the-loop/README.md) |
| **Attenuation** | Attenuation is narrowing a scope for a sub-agent, strictly to a subset. A child can never hold what its parent lacked, including time: a named time budget larger than the whole seconds the parent has left is refused, never shortened. | [scope attenuation](scope-attenuation.md) |
| **Audit record** | An audit record is one line of the trail: who acted, on whose behalf, the intent, the resource, the verdict, never argument values. The five kinds — `decision`, `sanitization`, `screening`, `egress`, `attenuation` — are discriminated by `event`. | [audit forensics](../examples/showcase/audit-forensics/README.md) |
| **Audit sink** | An audit sink is a destination you supply that receives every record, alongside the local file. | [the audit trail](audit-trail.md) |
| **Audit trail** | The audit trail is the local `.watchlight/audit.jsonl` that every governor appends to. | [the audit trail](audit-trail.md) |
| **Basis** | The basis of an evidence item is what it rests on: `tested` (run in this CI job by the real engine; only these can pass or fail), `configured` (found in code or config, not run) or `unverified` (neither run nor clear from the code). | [running in CI](ci.md) |
| **Context** | The context is the extra facts a policy may read on a request, such as an amount. `actor` and `actor_chain` are reserved within it. | |
| **Counter** | A counter is a count of past decisions for a subject and a window, and it is what a quota is built from. A **counter source** answers the same query from your durable store instead of the local file. | [quotas](../examples/patterns/quotas.md) |
| **Coverage** | Coverage is the share of the tools the `watchlight test --ci` scan found that are governed. `--min-coverage 100` fails a run with any ungoverned tool. | [running in CI](ci.md) |
| **Decision id** | The decision id is the correlation id on a verdict and on every record it produced. Join your own logs and traces to it. | |
| **Delegated governor** | A delegated governor is the governor `delegate(scope, name)` returns for a sub-agent. Each of its calls is checked against its scope before the policy, and its first call outside the scope invalidates it. | [using the governor](using-the-governor.md#a-delegated-governor-checks-its-scope) |
| **Delegation** | Delegation is spawning a sub-agent under a narrowed scope, which appends it to the actor chain. The subject does not change. | |
| **Delegation depth** | Delegation depth is how many attenuation hops a sub-agent sits below its root, which is depth 0. `max_delegation_depth` on the governor caps it — default 8 — and a hop past it is a deny with reason code `DELEGATION_DEPTH_EXCEEDED`. | [scope attenuation](scope-attenuation.md) |
| **Deny case** | A deny case is a policy test case that expects `Deny` for a governed tool's action. It shows the policies refuse that tool when they should. | [running in CI](ci.md) |
| **Deny reason** | The deny reason is what a refused caller is told: a uniform *not authorized*. The specific reason stays in the trail. | |
| **Detail code** | A detail code names what happened to one evidence item, such as `case_failed` or `tool_ungoverned`. Each code has one sentence and a step to take. | [detail codes](ci.md#detail-codes) |
| **Detector** | A detector is one rule that finds one kind of identifier in text — email, SSN, card. `sanitize` runs the built-in set, plus any you register for your own vocabulary. Not to be confused with a framework scanner. | [extending Watchlight](extending.md) |
| **Egress** | An egress record is written when a result leaves a governed call, and it says whether the result was withheld or rewritten. | [data egress](../examples/patterns/data-egress.md) |
| **Enforcement effect** | An enforcement effect is what a matched policy does beyond allow or deny, declared as `@enforcement_effect("<verb>")`. The Developer Edition acts on `require_approval`, and an unrecognised verb fails at load. | [enforcement effects](enforcement-effects.md) |
| **Evidence** | Evidence is what `watchlight test --ci` records about your policies and tools, one item per result, each with its basis. It is hashed, not signed. | [hashed, not signed](ci.md#hashed-not-signed) |
| **Evidence file** | The evidence file is the JSON report `watchlight test --ci` writes (`watchlight.evidence/v1`): one item per result, with its basis. It is hashed, not signed. | [running in CI](ci.md) |
| **Execution** | An execution is one governed run of an agent or a sub-agent, named by its `execution_id`. The decision records and lifecycle lines of that run carry the id. | [what the plugin records](integrations.md#what-the-plugin-records) |
| **Fail closed** | Failing closed means that no matching policy denies, and that an evaluation which cannot be reached denies too. | |
| **Framework scanner** | A framework scanner is the part of the `watchlight test --ci` code scan that reads one framework's wiring (Watchlight decorators, LangChain, LangGraph, MCP). A file that imports a framework without one gets a `no_detector` item. | [scan rules](ci-scan-rules.md) |
| **Governance halt** | A governance halt ends a run when governance gives no answer: an authorize call with no decision behind it (`refusal` `"unreachable"`), a hosted-tool decision that did not come in time, a start record or a plan the server did not take, or a sub-agent spawn with no answer. It covers the root run and every sub-agent, and is never cleared. The agent makes no further model or tool call, every later governed call raises `GovernanceUnavailable` (a `GovernanceHalt`, `code` `"governance_unavailable"`), and the run ends with one `execution_failed` whose `reason_code` is `governance_unavailable`. `handle.is_halted()` says whether a run halted. A policy deny never halts a run. | [the SDK README](../integrations/plugins/python/watchlight-core/README.md#when-governance-cannot-be-reached-the-run-halts) |
| **Governed tool** | A governed tool is a function wrapped so the engine authorizes before the body runs. On a Deny the body is never entered. | [denied before execute](../examples/showcase/denied-before-execute/README.md) |
| **Intent** | The intent is the purpose you declare for a governed tool, and the action a policy matches. You declare it; it is never inferred. | |
| **Lineage** | Lineage is the record of how an execution ran: its `execution_started` and `execution_completed` lines and the tool and model events between them, written to the audit trail with no argument values. | [what the plugin records](integrations.md#what-the-plugin-records) |
| **Objective** | The objective is one sentence that says what a run is for, such as "Collect the Q3 filings". An operator can declare it: with `watchlight.langgraph`, use `handle.callback_handler(declared_intent_objective=...)` before the run's first call, because a later or conflicting declaration raises `WatchlightContractError`. A declared objective must be a non-empty string: a blank one, or one that is not a string, raises `WatchlightContractError` too, and `None` declares none. An agent can declare it through `watchlight.declare_intent`. Some plugins, such as ADK and Bedrock, derive it from the user's message instead; a LangGraph run with none declared carries no objective. The run's start record carries it with its source: `declared`, `plugin_derived` or `proxy_inferred`. | [declare the run's objective first](integrations.md#langgraph-declare-the-runs-objective-first) |
| **Obligation** | An obligation is a constraint attached to an Allow that the caller must honour, such as redacting named fields. | [allow but redact](../examples/patterns/allow-but-redact.md) |
| **PEP** | A policy enforcement point sits in front of an MCP server and authorizes each call in its own process before passing it on, so a denied call never reaches the server. | [an MCP server](integrations.md#an-mcp-server) |
| **Policy** | A policy is one Cedar rule, `permit` or `forbid`, optionally guarded by a `when` clause over context. A **policy set** is what one governor holds; a **policy suite** is a JSON file of policies *and* their golden tests. | [testing your policies](testing-policies.md) |
| **Policy service** | The policy service is the Watchlight Enterprise server that makes decisions over the network. A framework plugin uses it when `WATCHLIGHT_APDP_URL` is set, and the engine inside your process when it is not. | [moving to Enterprise](integrations.md#moving-to-enterprise-watchlight_apdp_url) |
| **Policy suite** | A policy suite is a JSON file of policy test cases, each a request and the verdict you expect, run by `watchlight policy test` and `watchlight test --ci`. | [testing your policies](testing-policies.md) |
| **Principal** | The principal is the field the subject is passed in. Write it typed, such as `User::"db:4412"` or `Agent::"flight-booker"`; a bare id is read as a `User`. | [how policy works](policies.md#name-the-entity-type) | |
| **Quarantine** | Runtime quarantine is an Enterprise capability: a containment policy quarantines a running agent, and its later calls are refused. In the Developer Edition a `forbid` policy with the `quarantine` effect denies the call it matches but does not quarantine the agent; to refuse every later call of an agent, use a kill-switch policy. | [editions](editions.md), [enforcement effects](enforcement-effects.md#what-containment-does-and-does-not-do-here), [kill switch](../examples/patterns/kill-switch.md) |
| **Quota** | A quota is a limit on how often something may happen in a window, enforced by reading counters from the trail. | [quotas](../examples/patterns/quotas.md) |
| **Resource** | The resource is what the action is taken on. You choose the string, such as `trip/AX8821`. | |
| **Rotation** | Rotation replaces a signing secret without breaking tokens in flight: pass an ordered list, newest first, then drop the old value one deploy later. | [the signing secret](signing-secret.md) |
| **Run handle** | A run handle is the object a framework plugin's `start_run` or `spawn_subagent` returns for one run. You authorize actions with `handle.authorize_action` and spawn sub-agents from it. | [the run handle](integrations.md#pydantic-ai-and-the-claude-agent-sdk) |
| **Sanitization** | Sanitization removes personal data from text before it goes further, and records that it happened. | [PII before read](../examples/patterns/pii-before-read.md) |
| **Scope** | A scope is the authority `delegate` may hand a sub-agent: which tools, resources and intents, and for how long. A **scope token** is its signed carrier between processes, and it does not carry the actor chain. | [scope attenuation](scope-attenuation.md) |
| **Screening** | Screening decides whether incoming text is safe to act on, and withholds it when it is not. | [screen before model](../examples/patterns/screen-before-model.md) |
| **Screening family** | A screening family is a named category of injection phrasing that `screen` counts — `INSTRUCTION_OVERRIDE`, `ROLE_SWITCH`, and seven more. One label covers many phrasings of the same trick, and you can register families of your own. | [extending Watchlight](extending.md) |
| **Signing secret** | The signing secret is what makes a scope token or an approval token verifiable in another of your processes. It is never logged, written, or echoed in an error. | [the signing secret](signing-secret.md) |
| **Strict mode** | Strict mode (`watchlight test --ci --strict`) fails the CI run on any `unverified` item, not only on failed ones. | [running in CI](ci.md#strict-mode) |
| **Unverified** | An unverified evidence item is one that was neither run nor clear from the code. `watchlight test --ci --strict` fails the run on any unverified item. | [strict mode](ci.md#strict-mode) |
| **Verdict** | A verdict is the answer to one call: `Allow`, `Deny`, or `NeedsApproval`. | |
