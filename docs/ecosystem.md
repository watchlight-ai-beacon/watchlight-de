# Watchlight and the Cedar ecosystem

Watchlight is built on [Cedar](https://www.cedarpolicy.com/), and several other
projects use Cedar to authorize AI agents. They sit at different layers, so
this page is orientation, not a scoreboard.

- **[Cedar](https://www.cedarpolicy.com/)**: the decision core. *May this
  principal take this action on this resource, in this context?*, answered
  deterministically, **one request at a time**. Watchlight embeds real Cedar;
  every policy decision is made by Cedar.

- **[cedar-for-agents](https://github.com/cedar-policy/cedar-for-agents)**:
  build-time tooling. It generates a Cedar *schema* from an agent's MCP tool
  definitions, so your tools and your policies share one vocabulary. It is
  mainly authoring and analysis tooling.

- **[Dogwood](https://github.com/dogwood-policy/dogwood)**: a policy
  *language* that extends Cedar with temporal conditions. Where Cedar reasons
  about one request, Dogwood reasons about a **sequence**: rate limits,
  ordering, prerequisites, aggregate caps.

- **Watchlight**: a **runtime**. It embeds Cedar to make the decision, then
  enforces that decision against a live agent.

## Why the layer matters

Cedar and Dogwood are policy languages; cedar-for-agents is authoring tooling;
Watchlight is the enforcement runtime. A language decides. A runtime has to
*act*, and act on the messy cases: refusing a tool call before it executes,
confining a sub-agent to a strict subset of its parent's authority, routing an
action to a human for approval, and recording all of it in an audit trail. The
Developer Edition does these in-process. Watchlight Enterprise adds what needs
state outside your process, such as quarantining an agent, drift detection and
signed lineage.

Dogwood and Watchlight both care about behaviour over time, and they compose
rather than compete. Dogwood lets you *write* a temporal rule, such as "at most
five per hour". Watchlight checks a sub-agent's time budget when it is delegated
and on every call its delegated governor makes,
and the framework plugins also enforce the spawn deadline (see
[scope attenuation](scope-attenuation.md)).
`govern.counters(...)` folds past decisions into a number a policy can bound
(see the [quotas pattern](../examples/patterns/quotas.md)). Dogwood supports Cedar policies
and compiles to standard Cedar, and Watchlight already embeds Cedar.

## In one line each

- **Cedar** decides a single call.
- **Dogwood** expresses rules over a sequence of calls.
- **cedar-for-agents** generates the policy schema from your tools.
- **Watchlight** is the runtime that enforces those decisions on a live agent.
