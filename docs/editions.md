# Developer Edition and Enterprise

This page lists what the Developer Edition includes and what Enterprise adds.
Every row comes from one file, [`editions.yaml`](editions.yaml), which also
renders the table in the [README](../README.md) and ships inside both packages
(`watchlight/_editions.json` in the Python package, `dist/editions.json` in
`@watchlight/sdk`). A row is listed only when the capability is released and
running.

**Included** means the edition ships the capability. **In-process** means the
Developer Edition runs it inside your own process, with no server.
**Not included** means the edition does not ship it.

<!-- editions:start -->
<!-- Generated from docs/editions.yaml by scripts/gen_editions.py. Edit the YAML and re-run the script; do not edit this table by hand. -->

| Capability | What it is | Developer Edition | Enterprise |
|---|---|---|---|
| Framework integration | Governs agents built with LangGraph, LangChain, Deep Agents, Pydantic AI, Claude Agent SDK, ADK, Strands and Bedrock. | Included | Included |
| Local, in-process authorization | Each governed tool call is decided by the policy engine inside your process, and an error is a denial. | In-process (decided inside your process, with no server to run) | Included |
| Cedar policies | Policies are written in Cedar, and can be added in code, loaded from files and reloaded at runtime. | Included | Included |
| Delegation attenuation | A sub-agent holds a strict subset of its parent's authority, and each of its calls is checked against that scope. | Included | Included |
| Human approval tokens | An action that needs a person's approval is refused until it is retried with a token that is single use and bound to that call. | Included | Included |
| Policy unit testing | Policy test cases run from code or the command line, and fail a CI run when a decision changes. | Included | Included |
| Local, value-free audit records | Each decision is written to a local audit trail that records the decision without argument values. | Included | Included |
| MCP policy enforcement point | An enforcement point in front of an MCP server decides each tool call against your policies. | Included | Included |
| OpenTelemetry export | Runs governed through the framework plugins can export value-free events over OTLP to a collector you choose, when you configure it. | Included | Included |
| Sanitization and screening | Personal data is tagged or redacted, and text is screened for prompt-injection and output-leak patterns, with value-free reports. | Included | Included |
| Quotas and counters | Decision counts from the local audit trail feed quota policies, such as a limit on reads per hour. | Included | Included |
| Centralized policy management | Policies for every agent are managed from a central API and dashboard. | Not included | Included |
| Network egress enforcement proxy | A network proxy outside the agent process enforces policy on the agent's outbound requests. | Not included | Included |
| Credential brokering | Agents receive credentials for an allowed call from a broker instead of holding them. | Not included | Included |
| Fleet-wide revocation | Revoking an agent's trust takes effect across the fleet. | Not included | Included |
| Runtime quarantine | A containment policy quarantines a running agent, and its later calls are refused. | Not included | Included |
| Delegation subtree containment | Containment can sever a delegating agent together with the sub-agents it started. | Not included | Included |
| Behavioral drift detection | Changes in an agent's behavior over time are detected and reported. | Not included | Included |
| Hash-chained, signed audit log with verification | Audit records are hash-chained and signed, and the chain can be verified for tampering. | Not included | Included |
| Signed run-lifecycle lineage | Run start, completion and failure events are signed and recorded as the run's lineage. | Not included | Included |
| Workload identity | Agents authenticate with workload identity: SPIFFE, AWS STS web identity, mTLS or OIDC. | Not included | Included |
| Centralized approval queue | Pending approvals are collected in a central queue that reviewers act on from an API or dashboard. | Not included | Included |
| Agent and MCP discovery and registry | Agents and MCP servers are discovered and recorded in a central registry. | Not included | Included |
| Multi-tenant RBAC and SSO | Operators are organized by tenant, with role-based access and single sign-on. | Not included | Included |
| Enterprise support and SLAs | Commercial support with agreed response times. | Not included | Included |

<!-- editions:end -->

## What Enterprise adds

The Developer Edition decides each call inside the process that makes it, so
its controls end where that process ends. Enterprise runs a set of services
beside your agents: a policy service, an egress proxy, an audit service, a
lineage service, a registry and a dashboard. Through these, policy is managed
centrally, requests are enforced outside the agent process, agents across a
fleet can be revoked or quarantined, and audit records and run-lifecycle
events (start, completion, failure) are signed. Your policies and the governed code stay the same: the SDK and the
framework plugins ask the policy service for each decision instead of the
in-process engine.

## How the table is checked

`scripts/gen_editions.py --check` runs in the preflight. It fails when a copy of
the table differs from `editions.yaml`, when the file does not match
[`schemas/editions-v1.json`](../schemas/editions-v1.json), or when a Developer
Edition row points at code that does not exist. Each Developer Edition row lists
its basis as `path::symbol` pointers into this repository, so you can read the
code behind it.
