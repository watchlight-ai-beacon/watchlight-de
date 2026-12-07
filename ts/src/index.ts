// @watchlight/sdk — the Watchlight Developer-Edition govern glue for Node/TS.
//
// Thin, dependency-light glue over @watchlight/engine (the compiled wl-apdp
// core). It contains ZERO decision logic — every ALLOW/DENY comes from the
// engine. It mirrors the Python `watchlight` package: declare intent, govern a
// tool, get a fail-closed decision, and a value-free `.watchlight/audit.jsonl`
// trail.
//
//   import { govern, Denied } from "@watchlight/sdk";
//   govern.load("watchlight.policy.json");            // or govern.allow("permit(...);")
//   const search = govern.tool(webSearch, { intent: "research" });
//   await search(query);                              // ALLOW → runs; else throws Denied
//
// TypeScript uses a higher-order function (`govern.tool(fn, {intent})`) rather
// than a decorator — decorators are still awkward across TS build setups, and a
// HOF works everywhere with full type inference.

import * as fs from "node:fs";
import * as path from "node:path";
import { randomBytes, randomUUID, createHmac, timingSafeEqual } from "node:crypto";
import {
  Scope,
  DEFAULT_MAX_DELEGATION_DEPTH,
  type AttenuateOptions,
  ScopePreview,
  checkRootTimeBudget,
  attenuateScope,
  denyInvalidatedScope,
  mintedChildOf,
  isMinted,
  mintRoot,
  mintedChain,
  mintedMembership,
  invalidateScope,
  scopeInLineage,
  scopeLineageInvalidated,
  type ScopeDimension,
  type ScopeReasonCode,
} from "./attenuation";
import { MAX_CHAIN_LENGTH as DEPTH_BOUND, nowSeconds } from "./scope-token";
import {
  AuditTrail,
  type AuditRecord,
  type AuditSink,
  type BatchAuditSink,
  type DecisionRecord,
  type EgressRecord,
  type SanitizationRecord,
  type ScreeningRecord,
  type WritableAuditRecord,
} from "./audit";
import {
  ApprovalTokens,
  normalizeApprovalSecrets,
  resolveApprovalKeys,
  splitEnvSecrets,
  type ApprovalStore,
} from "./approval";
import {
  ScopeTokenError,
  normalizeSecrets,
  requireSecrets,
  sameSet,
  verifyScopeTokenAny,
  type SecretInput,
} from "./scope-token";
import {
  countAuditRecords,
  countFromSource,
  countFromSourceAsync,
  type Counters,
  type CountersOptions,
  type CounterSource,
} from "./counters";
import {
  AuthorizeError,
  PolicyCompileError,
  selectBackend,
  type GovernanceBackend,
  type Obligations,
} from "./backend";
import {
  sanitize as sanitizeText,
  SanitizeError,
  type SanitizeOptions,
  type SanitizeResult,
} from "./sanitize";
import { screen as screenText, ScreenError, type ScreenOptions, type ScreenResult } from "./screen";
import { assertAgentNameRules, assertName, assertNameList, assertPrincipal, principals } from "./principals";
import { PolicyError } from "./annotations";
import { policyEntries, readPolicyFile, type PolicyEntry } from "./policy-file";
import { DEFAULT_ON_RESULT_TIMEOUT_MS, EgressTimeout, resolveEgressTimeoutMs } from "./egress";
import {
  runPolicyTests,
  type PolicyTestCase,
  type PolicyTestReport,
  type PolicyTestResult,
} from "./policytest";

export {
  Scope,
  DEFAULT_MAX_DELEGATION_DEPTH,
  DELEGATION_DEPTH_EXCEEDED,
  AttenuationDenied,
  DelegationDepthExceeded,
  ScopePreview,
} from "./attenuation";
export type {
  AuditRecord,
  AuditRecordBase,
  AuditSink,
  AttenuationRecord,
  DecisionRecord,
  EgressRecord,
  SanitizationRecord,
  ScreeningRecord,
  UnknownAuditRecord,
  BatchAuditSink,
} from "./audit";
export { MAX_AUDIT_RECORD_BYTES } from "./audit";
export { ApprovalError, APPROVAL_KEY_LABEL, APPROVAL_PAYLOAD_VERSION, APPROVAL_MIN_SECRET_BYTES, DEFAULT_APPROVAL_STORE_TIMEOUT_MS, APPROVAL_PRUNE_INTERVAL_MS, APPROVAL_PRUNE_GRACE_MS } from "./approval";
export type { ApprovalStore, ApprovalErrorCode } from "./approval";
export type { ScopeTokenOptions, AttenuateOptions } from "./attenuation";
export { ScopeTokenError, SCOPE_TOKEN_PREFIX, MAX_TOKEN_LENGTH } from "./scope-token";
export type { ScopeTokenClaims, ScopeTokenErrorCode } from "./scope-token";
export {
  countAuditRecords,
  parseWindowSeconds,
  AuditTrailUnreadable,
  DEFAULT_COUNTERS_MAX_BYTES,
  MAX_COUNTERS_WINDOW_SECONDS,
  MAX_COUNTERS_LINE_BYTES,
  MAX_COUNTERS_NESTING,
  findUnreadableLines,
  UNREADABLE_REASONS,
} from "./counters";
export { CounterSourceError } from "./counters";
export type { Counters, CountersOptions, CounterOutcome, CounterWindow, UnreadableLines, UnreadableReason } from "./counters";
export type { CounterQuery, CounterSource, CounterSourceKind } from "./counters";
export { PolicyCompileError } from "./backend";
export { governedHooks } from "./claude-agent";
export { DEFAULT_ON_RESULT_TIMEOUT_MS, EgressTimeout } from "./egress";
export type {
  GovernedHooksOptions,
  GovernedHooksResult,
  HookCall,
  HookBinding,
} from "./claude-agent";
export { governTool, governTools } from "./langchain";
export type {
  LangChainToolLike,
  InvokeArgs,
  GovernToolOptions,
  GovernToolsOptions,
} from "./langchain";
export {
  sanitize,
  SanitizeError,
  DETECTOR_VERSION,
  DECISION_ID_MAX_LENGTH,
  KNOWN_MAX_VALUES,
  KNOWN_VALUE_MAX_LENGTH,
  KNOWN_MAX_TOTAL_LENGTH,
  DEFAULT_PII_TYPES,
  HEURISTIC_PII_TYPES,
  registerDetector,
  registeredDetectors,
  _clearCustomDetectors,
} from "./sanitize";
export type {
  PiiType,
  RedactMode,
  SanitizeOptions,
  SanitizeReport,
  SanitizeResult,
} from "./sanitize";
export {
  principals,
  entityRef,
  policyEntityRef,
  escapeCedarString,
  entityKey,
  MAX_NAME_BYTES,
  MAX_AGENT_NAME_BYTES,
  MAX_SCOPE_ENTRIES,
  MAX_SCOPE_LIST_BYTES,
  MAX_ACTOR_CHAIN_BYTES,
} from "./principals";
export {
  PolicyError,
  ENFORCEMENT_EFFECT_ANNOTATION,
  ENFORCEMENT_EFFECT_NAME_NEAR_MISS,
  POLICY_ERROR_CODES,
  UNRECOGNISED_ENFORCEMENT_EFFECT,
} from "./annotations";
export type { PolicyErrorCode } from "./annotations";
export {
  screen,
  ScreenError,
  SCREEN_DETECTOR_VERSION,
  SCREEN_FAMILIES,
  registerScreenFamily,
  registeredScreenFamilies,
  _clearCustomScreenFamilies,
} from "./screen";
export type { ScreenLabel } from "./screen";
export type { ScreenFamily, ScreenMode, ScreenOptions, ScreenReport, ScreenResult } from "./screen";
export type { GovernanceBackend, Decision, AuthorizeRequest } from "./backend";
export { InProcessBackend, NetworkedBackend } from "./backend";
export { runPolicyTests, loadTestSuite } from "./policytest";
export type { Obligations } from "./backend";
export { AuthorizeError };
export { OBLIGATIONS_INVALID_MESSAGE, MAX_REDACT_ENTRIES } from "./backend";
export type {
  ExpectedObligations,
  PolicyTestCase,
  PolicyTestReport,
  PolicyTestResult,
  PolicyTestSuite,
} from "./policytest";

// ── caller-facing decision reasons (SECURITY: uniform + non-revealing) ──────
// The reason surfaced to the caller NEVER explains WHY a request was denied — a
// specific reason ("no matching policy" vs "forbidden by X" vs "amount exceeds
// limit") would leak the authorization boundary to an attacker probing it, who
// could then tune an attack. Every denial returns the SAME opaque reason; the
// Denied message still names the caller's own request (intent + tool), which is
// their input, not a leak. Operators reconstruct the true cause from signed
// lineage / the decisionId (Enterprise), never from this string.
export const DENY_REASON = "not authorized";
const APPROVAL_REASON = "approval required";

/** The `decision_id` of a Deny decided against a delegated scope, which the
 *  engine never sees: a random UUID in the same hyphenated form as the
 *  engine's own decision ids. */
function scopeDenyId(): string {
  return randomUUID();
}

/** The tools a plain {@link Watchlight.authorize} call names, for a delegated
 *  scope: `action`, and the `<name>` of a `tool/<name>` resource. Every one must
 *  be in the scope's tools. */
function toolsOf(resource: string, action: string): string[] {
  if (resource.startsWith("tool/") && resource.length > "tool/".length) {
    const label = resource.slice("tool/".length);
    if (label !== action) return [action, label];
  }
  return [action];
}

/** A delegated governor's refusal of a call outside its scope. */
type ScopeGate = { reasonCode: ScopeReasonCode; violations: ScopeDimension[] };

function reasonForVerdict(verdict: "Allow" | "Deny" | "NeedsApproval"): string {
  if (verdict === "Deny") return DENY_REASON;
  if (verdict === "NeedsApproval") return APPROVAL_REASON;
  return "";
}

/** Raised when the policy engine refuses a governed tool call (fail-closed). */
export class Denied extends Error {
  readonly tool: string;
  readonly intent: string;
  readonly reason: string;
  constructor(tool: string, intent: string, reason: string) {
    super(`watchlight denied intent '${intent}' on tool/${tool}: ${reason}`);
    this.name = "Denied";
    this.tool = tool;
    this.intent = intent;
    this.reason = reason;
  }
}

/** Raised when a governed call is permitted only after a human confirmation
 *  (the matched permit carries the `require_approval` enforcement effect) and no
 *  valid approval was supplied. Fail-closed: the tool body did NOT run. */
export class NeedsApproval extends Error {
  readonly tool: string;
  readonly intent: string;
  readonly decisionId?: string;
  readonly reason: string;
  constructor(tool: string, intent: string, decisionId: string | undefined, reason: string) {
    super(`watchlight requires human approval for intent '${intent}' on tool/${tool}`);
    this.name = "NeedsApproval";
    this.tool = tool;
    this.intent = intent;
    this.decisionId = decisionId;
    this.reason = reason;
  }
}

/** A per-call binding: a fixed value, or a function of the tool's arguments. */
export type Binding<A extends unknown[]> = string | ((...args: A) => string);

/** A record of attributes passed into Cedar `context.*`, or a function of the
 *  tool's arguments. The function may be `async` (or return a promise): it is
 *  awaited BEFORE the decision, so a value that takes a round trip — a count
 *  from a durable store read with {@link Watchlight.countersAsync}, a lookup, a
 *  feature flag — can be part of the context the policy evaluates. The
 *  synchronous form behaves exactly as before. */
export type ContextBinding<A extends unknown[]> =
  | Record<string, unknown>
  | ((...args: A) => Record<string, unknown> | Promise<Record<string, unknown>>);

/** What a result hook learns about the call whose result it is inspecting.
 *  `decisionId` is the SAME id written on that call's decision record, so the
 *  decision line and the `egress` line in the audit trail join on one key. */
export interface EgressInfo {
  intent: string;
  resource: string;
  principal: string;
  decisionId?: string;
  /** The obligations the decision that let the body run carries (see
   *  {@link Obligations}) — honour them here. Absent when it carries none.
   *  Populated by `tool`, `governTool` / `governTools` and the `governedHooks`
   *  `PostToolUse` hook alike. */
  obligations?: Obligations;
}

/** A hook run over a governed tool's RESULT — after the body returns, before the
 *  caller (or the model) sees it. This is where you run `sanitize`, `screen`, or
 *  a second `authorize` against the result's classification. Return a value to
 *  REPLACE the payload (e.g. a redacted copy); return `undefined` or `null`
 *  (Python: `None`) to pass it through unchanged. Throw to WITHHOLD it: the
 *  error propagates and the raw result is never handed back (fail-closed).
 *  Bounded: a hook that has not settled within `onResultTimeoutMs`
 *  ({@link DEFAULT_ON_RESULT_TIMEOUT_MS} by default) withholds the payload the
 *  same way, rejecting with {@link EgressTimeout} — on `tool()`, on
 *  `governTool` / `governTools` and on `governedHooks` alike. A hook that
 *  settles after the deadline is ignored, so a slow hook cannot release a
 *  payload late. */
export type OnResult<R> = (
  result: R,
  info: EgressInfo
) => R | void | null | Promise<R | void | null>;

/** What a human-in-the-loop hook learns about the call it is being asked to
 *  confirm. `decisionId` is the id of the `NeedsApproval` decision on record. */
export interface ApprovalRequest {
  intent: string;
  resource: string;
  principal: string;
  decisionId?: string;
  reason: string;
}

/** A human-in-the-loop hook. Called when the decision is `NeedsApproval`;
 *  return `true` to proceed (which records an approval), `false` (or nothing) to
 *  hold — the call is refused and the body never runs. */
export type OnNeedsApproval = (info: ApprovalRequest) => boolean | Promise<boolean>;

/** Full result of {@link Watchlight.authorize}. */
export interface AuthorizeResult {
  /** `"Allow"` | `"Deny"` | `"NeedsApproval"`. */
  decision: "Allow" | "Deny" | "NeedsApproval";
  allowed: boolean;
  needsApproval: boolean;
  /** True when a valid approval token downgraded a NeedsApproval to Allow. */
  approved: boolean;
  /** Per-decision correlation id (engine `request_id`) — join to your records. */
  decisionId?: string;
  reason: string;
  /** Constraints the permitting policies attach to this `Allow` via
   *  `@obligate_*` annotations — `redact`, `maxItems`, `logValues`, and raw
   *  `extra` keys (see {@link Obligations}). Present only on an `Allow` (an
   *  approved one included) that carries at least one obligation; never on
   *  `Deny` or `NeedsApproval`. Honour it in your code or in `onResult`. An
   *  Allow whose known obligations cannot be read rejects with
   *  {@link AuthorizeError} instead of returning. */
  obligations?: Obligations;
}

// ── approval tokens (DE: local, single-use, HMAC, TTL) ───────────────
// Minting, verification, the signing key and the seen-token store all live in
// `./approval` — including the per-process defaults and what they do NOT cover
// (a second process, a second replica). Enterprise mints these KMS-signed and
// records them in signed lineage.

function resolveBinding<A extends unknown[]>(
  b: Binding<A> | undefined,
  args: A
): string | undefined {
  if (b === undefined) return undefined;
  return typeof b === "function" ? b(...args) : b;
}

/** Resolve a {@link ContextBinding} — awaiting an asynchronous one — into the
 *  attributes the decision is made against. Every path that resolves a context
 *  is async, so an awaited binding is never skipped or partially applied. */
async function resolveContext<A extends unknown[]>(
  b: ContextBinding<A> | undefined,
  args: A
): Promise<Record<string, unknown>> {
  if (b === undefined) return {};
  return typeof b === "function" ? await b(...args) : b;
}

/** A function governed by {@link Watchlight.tool} — always async (the engine's
 *  authorize path is async in WebAssembly). */
export type Governed<A extends unknown[], R> = (...args: A) => Promise<Awaited<R>>;

const norm = (x?: readonly string[] | null): string[] => (x ? [...x] : []);

/** The placeholder an egress record carries for a name that was refused. */
export const REFUSED_NAME = "<refused>";

export interface WatchlightOptions {
  /** Stable agent identity for the audit trail and the reserved
   *  `context.actor` key. Falls back to the {@link AGENT_ENV}
   *  (`WATCHLIGHT_AGENT`) environment variable; a blank one counts as unset.
   *  With NEITHER, the governor is {@link Watchlight.unconfigured}: it runs, it
   *  is recorded as the reserved {@link UNCONFIGURED_AGENT} placeholder, and it
   *  asserts NO actor, so no policy can match it by name. `null` is a value,
   *  not an absent option, and raises like `""`. */
  agent?: string;
  /** Directory for the audit trail. `audit.jsonl` is written inside it.
   *  Defaults to `.watchlight`. Every governor pointed at the same directory —
   *  concurrent instances in one process included — appends to the same file,
   *  so those records interleave and are told apart only by their fields. */
  auditDir?: string;
  /** Write the local `audit.jsonl` at all. Defaults to `true`. Set `false` to
   *  make {@link WatchlightOptions.auditSink} the SOLE destination: no
   *  `.watchlight` directory and no file are created, and {@link
   *  Watchlight.counters} — which reads the local file — throws. With the file
   *  off and no sink, records have nowhere to go and the SDK says so once. */
  auditFile?: boolean;
  /** Additive destination for every audit record — decisions, sanitizations
   *  and attenuations (including those of scopes derived via {@link
   *  Watchlight.scope}). Receives a frozen copy with exactly the fields the
   *  `audit.jsonl` line carries; the local file stays on. Fire-and-forget: a
   *  returned promise is not awaited, and a throw or rejection is reported once
   *  and never blocks or changes a decision. */
  auditSink?: AuditSink | BatchAuditSink;
  /** Hand the sink ARRAYS of up to this many records from a timer instead of one
   *  record on the request path. A durable destination is too slow to call
   *  inside a decision. Setting this or `auditSinkInterval` turns batching on,
   *  and the sink then receives an array rather than a single record. */
  auditSinkBatch?: number;
  /** Milliseconds a partial batch waits before it is handed over anyway
   *  (default 2000). The queue is bounded: under sustained pressure the oldest
   *  records are dropped and the count is reported, rather than growing without
   *  limit inside the application being audited. */
  auditSinkInterval?: number;
  /** Graduate to the networked control plane: authorize against this APDP URL
   *  instead of the in-process engine. Defaults to `WATCHLIGHT_APDP_URL`. When
   *  unset, governance runs fully in-process (Developer Edition). */
  apdpUrl?: string;
  /** Bearer token for the networked control plane. Defaults to
   *  `WATCHLIGHT_PLUGIN_TOKEN`. Ignored in-process. */
  token?: string;
  /** Tenant id (`X-Wl-Tenant-Id`) for the networked control plane. Defaults to
   *  `WATCHLIGHT_TENANT_ID`. Ignored in-process. */
  tenantId?: string;
  /** Shared secret (>= 16 bytes) that lets tokens cross a process boundary:
   *  scope tokens ({@link Scope.toToken} / {@link Watchlight.scopeFromToken}),
   *  and approval tokens unless {@link approvalSecret} overrides them. Defaults
   *  to `WATCHLIGHT_SIGNING_SECRET`. Unset, minting and verifying scope tokens
   *  fail closed; there is no built-in default.
   *
   *  Pass an ORDERED LIST to rotate without a cutover: the first entry signs,
   *  every entry verifies. Add the new secret at the front, deploy, wait out
   *  the longest token lifetime, then drop the old one and deploy again.
   *  Never logged or written. */
  signingSecret?: SecretInput;
  /** Former name of {@link signingSecret}. Still accepted, at lower precedence,
   *  and warns once per process. Supplying both a `signingSecret` and a
   *  `tokenSecret` that differ is refused at construction rather than resolved
   *  silently.
   *  @deprecated Use `signingSecret` (and `WATCHLIGHT_SIGNING_SECRET`). */
  tokenSecret?: SecretInput;
  /** Accepted only as `true`. A call that names no `principal` is always
   *  decided and recorded as the typed `Agent::"<name>"` (build one with
   *  {@link principals}). `false`, which recorded the bare agent name, was
   *  removed in 0.15.0 and throws a `RangeError`: the engine reads a bare name
   *  as a `User`. See the 0.15.0 entry in the breaking-changes log:
   *  https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/breaking-changes.md */
  strictPrincipal?: true;
  /** How many attenuation hops a sub-agent tree may go below its root (depth 0)
   *  — a governance control, like a privilege-escalation depth limit in
   *  traditional IAM. Defaults to {@link DEFAULT_MAX_DELEGATION_DEPTH} (8); `0`
   *  allows no sub-agents. A hop past it is a deny
   *  ({@link DelegationDepthExceeded}, reason code `DELEGATION_DEPTH_EXCEEDED`),
   *  written to the audit trail with the observed depth and the limit.
   *  {@link Watchlight.scope} can lower it per tree. */
  maxDelegationDepth?: number;
  /** Shared secret (>= 16 bytes) that approval tokens are signed under, so a
   *  token minted in one process verifies in another and survives a redeploy
   *  inside its TTL. Defaults to `WATCHLIGHT_APPROVAL_SECRET`, then to
   *  {@link signingSecret} — one value configures both kinds of token, under
   *  separate keys. Takes an ordered list, and rotates, exactly as
   *  `signingSecret` does. With nothing configured a RANDOM PER-PROCESS key is used:
   *  tokens then never cross a process boundary, and a restart invalidates
   *  every outstanding approval. A token presented to a governor holding a
   *  different key is refused exactly like an expired one — the decision stays
   *  `NeedsApproval` with the uniform `approval required` reason. Never logged
   *  or written. Shared with every governor made by {@link Watchlight.as}. */
  approvalSecret?: SecretInput;
  /** Where consumed approval-token ids are reserved, which is what makes an
   *  approval single-use. Defaults to an IN-PROCESS map shared by every
   *  governor in this process and by nothing else — atomic within the process
   *  (of N concurrent consumes of one token, exactly one is approved) but
   *  behind two replicas the same token can be consumed once on each. Supply a
   *  shared store ({@link ApprovalStore}) and single-use holds across every
   *  replica. Its `add(id, expiresAt)` MUST be an atomic check-and-set
   *  returning `true` when the reservation was new and `false` when the id was
   *  already present — a read followed by an unconditional write cannot enforce
   *  single use. Fail-closed: `false`, a throw, a timeout, or a non-boolean
   *  return all refuse the approval; none of them admits one. The reservations
   *  are YOURS — the SDK never deletes one, and `expiresAt` is the
   *  epoch-millisecond deadline after which an id is safe to drop; give the row
   *  a TTL, or implement the optional `prune(before)` and the SDK will ask for
   *  the deletion on the same code path as the reservation. Shared with every
   *  governor made by {@link Watchlight.as}. */
  approvalStore?: ApprovalStore;
  /** Read side of {@link auditSink}: where {@link Watchlight.counters} gets its
   *  number. Defaults to folding the local `audit.jsonl`. Configure it and
   *  `counters` folds your durable store instead — the same store the sink
   *  writes to — so a quota spans every replica and survives a redeploy. A
   *  source that throws, or returns anything but a non-negative integer, fails
   *  the read closed ({@link CounterSourceError}); it never falls back to the
   *  local file. An async source is read with {@link Watchlight.countersAsync}.
   *  Shared with every governor made by {@link Watchlight.as}. */
  counterSource?: CounterSource;
}

/**
 * The Cedar `context` key the SDK reserves for the ACTOR — the runtime that
 * made the call, as distinct from the subject it acted for. The pair follows
 * RFC 8693 (OAuth 2.0 Token Exchange), which separates the subject (`sub`, here
 * `principal`) from the actor (`act`, here `context.actor`):
 *
 *     // this agent may book, whoever it is acting for
 *     permit(principal, action == Action::"book", resource)
 *     when { context.actor == "flight-booker" };
 *
 * Every governed call carries it, so an agent acting alone
 * (`principal = Agent::"flight-booker"`) and the same agent acting for a person
 * (`principal = User::"alice"`) are one policy vocabulary and two distinct
 * lines in the trail.
 *
 * It is a context key rather than an entity attribute because `context.*` with
 * `==`, `is`, `like` and set `contains` is the operator surface the engine
 * resolves; an entity attribute would silently deny.
 */
export const ACTOR_CONTEXT_KEY = "actor";

/**
 * The Cedar `context` key the SDK reserves for the ordered ACTOR CHAIN, root
 * first — RFC 8693's nested `act`, flattened into the shape the engine
 * resolves. A set-valued entry supports `contains`, so a policy can ask whether
 * an agent was anywhere in the delegation:
 *
 *     // this booking agent's delegation may pick seats, at any depth
 *     permit(principal is User, action == Action::"pick_seat", resource)
 *     when { context.actor_chain.contains("flight-booker") };
 *
 * `context.actor` answers a different question — *which* agent made this call —
 * and remains the leaf, so policies written against it are unaffected. Both
 * keys are set on every authorization; the chain of a call made outside any
 * delegation is the single-element `[agent]`.
 */
export const ACTOR_CHAIN_CONTEXT_KEY = "actor_chain";

/** The longest an actor chain can be: the root agent plus one entry per
 *  attenuation level. A governor's chains are bounded by its
 *  `maxDelegationDepth` + 1; this is that bound for the largest value the setting
 *  accepts. */
export const MAX_ACTOR_CHAIN = DEPTH_BOUND + 1;

/** `maxDelegationDepth` is a whole number from 0 (no sub-agents) to
 *  {@link MAX_CHAIN_LENGTH}. */
function checkMaxDelegationDepth(value: unknown): number {
  if (typeof value !== "number" || !Number.isInteger(value)) {
    throw new TypeError("maxDelegationDepth must be an integer");
  }
  if (value < 0 || value > DEPTH_BOUND) {
    throw new RangeError(`maxDelegationDepth must be between 0 and ${DEPTH_BOUND}, got ${value}`);
  }
  return value;
}

/** Fixed, value-free message of {@link AuthorizeRequestError}. */
export const REQUEST_INVALID_MESSAGE =
  "the authorization request is not valid for the engine (check the principal " +
  "and resource entity types)";

/** Thrown when the engine cannot evaluate the request at all — most often an
 *  entity type it does not recognise, e.g. `Service::"x"` as a principal. The
 *  call is refused (fail-closed, the tool body never runs) and the refusal is
 *  audited as a `Deny` like any other. The engine's own message is never
 *  echoed: it is not a caller-facing reason. */
export class AuthorizeRequestError extends Error {
  constructor() {
    super(REQUEST_INVALID_MESSAGE);
    this.name = "AuthorizeRequestError";
  }
}

/** Fixed, value-free message of {@link ReservedContextError}. */
export const RESERVED_CONTEXT_MESSAGE =
  "context keys 'actor' and 'actor_chain' are reserved for the acting agent and are set by the SDK";

/** Thrown when a caller's `context` sets a reserved actor key to a value that
 *  differs from the governor's own — the acting agent, or the delegation chain
 *  of the scope the call was made through. Refused rather than overwritten, so
 *  a policy reading either key can trust it. An identical value is fine. */
/** Fixed, value-free message of {@link UnresolvedContextError}. */
export const UNRESOLVED_CONTEXT_MESSAGE =
  "`context` is an unresolved promise. Resolve it before the call — " +
  "`context: await govern.countersAsync(...)` — or use an async `context` " +
  "binding on a governed tool, where the SDK awaits it before the decision";

/** Thrown when `context` is a promise that was never awaited.
 *
 *  Spreading one yields an object without the caller's attributes, so the
 *  policy would be evaluated against a context the caller never produced —
 *  which reads as an ordinary Deny. This refuses instead, before anything
 *  reaches the engine and without writing a decision record. */
export class UnresolvedContextError extends TypeError {
  constructor() {
    super(UNRESOLVED_CONTEXT_MESSAGE);
    this.name = "UnresolvedContextError";
  }
}

export class ReservedContextError extends Error {
  constructor() {
    super(RESERVED_CONTEXT_MESSAGE);
    this.name = "ReservedContextError";
  }
}

const sameChain = (a: unknown, b: readonly string[]): boolean =>
  Array.isArray(a) && a.length === b.length && a.every((v, i) => v === b[i]);

const hasOwn = (o: object, k: string): boolean => Object.prototype.hasOwnProperty.call(o, k);

/**
 * The name a governor carries when NO agent name was configured — neither the
 * `agent` option nor {@link AGENT_ENV}.
 *
 * It is a placeholder, not a name: it is RESERVED (passing it as `agent` is a
 * `TypeError`), so `"agent": "<unconfigured>"` on an audit row proves the agent
 * was never configured rather than looking like somebody's real agent. An
 * unconfigured governor also asserts NO actor — it sets neither
 * {@link ACTOR_CONTEXT_KEY} nor {@link ACTOR_CHAIN_CONTEXT_KEY} — so no policy
 * naming it can match. Name the agent and both keys appear.
 */
export const UNCONFIGURED_AGENT = "<unconfigured>";

/** The environment variable that names the agent when the `agent` option does
 *  not. A blank value counts as unset. */
export const AGENT_ENV = "WATCHLIGHT_AGENT";

/** Reject an agent name that cannot be recorded or referenced unambiguously —
 *  in the constructor, in {@link Watchlight.as} and in
 *  {@link Watchlight.delegate} alike, so it fails at the name rather than
 *  later, inside the engine. `null` is a value, not an absent option: a caller
 *  who passed one meant to pass a name. */
function assertAgentName(agent: unknown, where: string): asserts agent is string {
  // Non-empty, no control characters, and at most MAX_AGENT_NAME_BYTES, so the
  // principal derived from it (Agent::"<name>") is itself a bounded name.
  assertAgentNameRules(agent, where);
  if (agent === UNCONFIGURED_AGENT) {
    throw new TypeError(
      `${where}: '${UNCONFIGURED_AGENT}' is reserved for a governor whose agent name was ` +
        "never configured — it must not name a real agent"
    );
  }
}

/** One process-wide notice that no agent name was configured. Said once, on the
 *  first record an unconfigured governor writes, and it names both ways to fix
 *  it. The governor still runs — the first five minutes must work with no
 *  configuration — but it asserts no actor while it does. */
let warnedUnconfiguredAgent = false;
function warnUnconfiguredAgent(): void {
  if (warnedUnconfiguredAgent) return;
  warnedUnconfiguredAgent = true;
  // eslint-disable-next-line no-console
  console.warn(
    `watchlight: no agent name configured — recorded as '${UNCONFIGURED_AGENT}', and it ` +
      `asserts no actor: context.${ACTOR_CONTEXT_KEY} and ` +
      `context.${ACTOR_CHAIN_CONTEXT_KEY} are unset, so a policy reading either cannot ` +
      "match it. It is still the recorded subject when a call names no principal, and a " +
      "policy naming that subject does match. Name the agent: " +
      'new Watchlight({ agent: "…" }), configureDefault({ agent: "…" }) for the exported ' +
      `\`govern\`, or ${AGENT_ENV}.`
  );
}

/** The configured agent name, or `undefined` when none was configured. `null`
 *  is a value and is rejected; a blank environment variable counts as unset,
 *  because an exported-but-empty variable is how a shell says "not set". */
function resolveAgentName(opts: WatchlightOptions, where: string): string | undefined {
  if (opts.agent !== undefined) {
    assertAgentName(opts.agent, where);
    return opts.agent;
  }
  const fromEnv = process.env[AGENT_ENV];
  if (fromEnv === undefined || !fromEnv.trim()) return undefined;
  assertAgentName(fromEnv, AGENT_ENV);
  return fromEnv;
}

/** The caller's context with the reserved actor keys stamped on it — or, when
 *  the governor has no configured name (`actor` is `undefined`), with NEITHER
 *  key set. Both stay reserved either way: a caller-supplied value is refused,
 *  and with no actor to agree with, ANY supplied value disagrees. An absent
 *  `context.actor` makes `context has actor` false and makes a policy that
 *  READS `context.actor` fail — closed, in both directions: an erroring permit
 *  does not grant and an erroring forbid still denies — so no policy naming the
 *  unconfigured placeholder can allow anything. */
function withActorContext(
  context: Record<string, unknown> | undefined,
  actor: string | undefined,
  chain: readonly string[]
): Record<string, unknown> {
  // Checked BEFORE the spread: `{...promise}` yields an object with none of
  // the caller's attributes, which the engine would evaluate as an ordinary
  // Deny. Not disposed of — the caller made this promise, not the SDK.
  if (context !== undefined && typeof (context as { then?: unknown }).then === "function") {
    throw new UnresolvedContextError();
  }
  const out: Record<string, unknown> = { ...(context ?? {}) };
  // The SDK's values always win — and a caller who disagreed is told, never
  // silently overruled. The chain is derived from the scope the call was made
  // through, so a caller can neither supply nor extend one.
  // `hasOwn`, not `in`: an inherited property is not a caller-supplied key.
  if (hasOwn(out, ACTOR_CONTEXT_KEY) && out[ACTOR_CONTEXT_KEY] !== actor) {
    throw new ReservedContextError();
  }
  if (hasOwn(out, ACTOR_CHAIN_CONTEXT_KEY) && !sameChain(out[ACTOR_CHAIN_CONTEXT_KEY], chain)) {
    throw new ReservedContextError();
  }
  if (actor !== undefined) {
    out[ACTOR_CONTEXT_KEY] = actor;
    out[ACTOR_CHAIN_CONTEXT_KEY] = [...chain];
  }
  return out;
}

/** Everything a governor owns that is NOT its name: the engine and its compiled
 *  policies, the audit trail (file + sink), the scope-token secret, and the
 *  counters. Another governor made by {@link Watchlight.as} shares this object by
 *  reference, so it is provably the same engine, the same policies and the same
 *  trail — only the name stamped on records and decisions differs.
 *  @internal */
interface GovernorState {
  trail: AuditTrail;
  backend: GovernanceBackend;
  /** Signing secrets, newest first: the first signs, every one verifies. */
  signingSecrets?: Uint8Array[];
  /** The approval signing key + seen-token store. On the SHARED state, so an
   *  approval minted through one name is consumed — and, once consumed, refused
   *  — through every other name of the same governor. A governor that had its own
   *  store would let one token be spent once per name. */
  approval: ApprovalTokens;
  /** The approval options in force, so {@link Watchlight._configure} can apply
   *  one of them without dropping the others. */
  approvalOptions: { secret?: SecretInput; store?: ApprovalStore };
  /** The read side of the trail, shared for the same reason: `counters()` must
   *  answer the same number whichever name asks. */
  counterSource?: CounterSource;
  policyCount: number;
  announced: boolean;
  /** Resolved sources already loaded — the key of {@link Watchlight.load}'s
   *  idempotence. */
  sources: Set<string>;
  /** The sub-agent depth limit — shared, so every name of one governor
   *  attenuates under the same governance control. */
  maxDelegationDepth: number;
  /** The audit options in force, so {@link Watchlight._configure} can apply one
   *  of them without dropping the others. */
  auditOptions: { dir?: string; file?: boolean; sink?: AuditSink | BatchAuditSink; batch?: number; interval?: number };
  /** The backend options in force, for the same reason — and so a repeat
   *  {@link configureDefault} can tell "the same backend" from a different one. */
  backendOptions: { apdpUrl?: string; token?: string; tenantId?: string };
  /** Whether the environment layer ({@link AUDIT_DIR_ENV} / {@link
   *  AUDIT_FILE_ENV}) has been folded in — read once, lazily, and only for the
   *  default governor. */
  auditEnvApplied: boolean;
  /** Set on the exported default governor, for the "no sink configured"
   *  notice. */
  isDefault: boolean;
  wroteRecord: boolean;
  warnedDefaultSink: boolean;
}

/** Directory the DEFAULT governor writes `audit.jsonl` into, when nothing named
 *  one in code. The Python lane's `watchlight dev` reads the same variable, so
 *  the dashboard follows the trail. */
export const AUDIT_DIR_ENV = "WATCHLIGHT_AUDIT_DIR";
/** Whether the DEFAULT governor writes the local `audit.jsonl` at all, when
 *  nothing named it in code. Set it to `0` and a process — a test run, most
 *  usefully — writes no file into the working directory an application is also
 *  using, with no code change and no try/catch. */
export const AUDIT_FILE_ENV = "WATCHLIGHT_AUDIT_FILE";

// Both are read LAZILY, at the default governor's first use, so the variable
// works whether it is set before or after the SDK is imported. Precedence, the
// same order every other option in this SDK resolves in:
//
//     an explicit configureDefault(...) option  >  the environment  >  the default
//
// A governor you construct yourself resolves the same way: an option you pass
// wins, and one you leave undefined falls through to the variable.

const ENV_TRUE = new Set(["1", "true", "yes", "on"]);
const ENV_FALSE = new Set(["0", "false", "no", "off"]);
const warnedEnvFlags = new Set<string>();

/** A boolean environment variable: `true`/`false`, or `undefined` when it is
 *  unset, empty, or spelled in a way this SDK does not recognize.
 *
 *  An unrecognized value is reported once and then IGNORED rather than guessed
 *  at. The conservative reading of an audit switch is "keep writing the trail":
 *  a typo must never quietly turn a trail off, and must never take an
 *  application down either. */
function envFlag(name: string): boolean | undefined {
  const raw = process.env[name];
  if (raw === undefined) return undefined;
  const value = raw.trim().toLowerCase();
  if (!value) return undefined;
  if (ENV_TRUE.has(value)) return true;
  if (ENV_FALSE.has(value)) return false;
  if (!warnedEnvFlags.has(name)) {
    warnedEnvFlags.add(name);
    // eslint-disable-next-line no-console
    console.warn(
      `watchlight: ${name} is set to a value this SDK does not recognize, so it is ` +
        "ignored and the default applies — write one of 1/true/yes/on or 0/false/no/off."
    );
  }
  return undefined;
}

/** The audit directory an option value names, defaulting to `.watchlight`. */
function auditDirOf(value: string | undefined): string {
  return value && value.length > 0 ? value : ".watchlight";
}

/** Two spellings of one directory are one directory. Compared as absolute,
 *  normalized paths — never resolved through symlinks, which would touch the
 *  filesystem to answer a configuration question. */
function auditDirKey(value: string | undefined): string {
  return path.resolve(auditDirOf(value));
}

/** The one place the `(dir, file, sink)` triple becomes a destination. */
function rebuildAuditTrail(state: GovernorState): void {
  const audit = state.auditOptions;
  state.trail = new AuditTrail(
    audit.file === false ? null : path.join(auditDirOf(audit.dir), "audit.jsonl"),
    audit.sink,
    { sinkBatch: audit.batch, sinkInterval: audit.interval }
  );
}

/** The memo key of a policy source: its real path, so two names for one file
 *  (a symlink included) are one source. Falls back to the resolved path when
 *  the file cannot be realpath'd — a missing file is not remembered anyway. */
function resolveSource(file: string): string {
  try {
    return fs.realpathSync(file);
  } catch {
    return path.resolve(file);
  }
}

/** Fixed, value-free message when the new and old names disagree. */
export const SIGNING_SECRET_CONFLICT_MESSAGE =
  "signingSecret and tokenSecret are both set to different values; tokenSecret is the " +
  "former name of signingSecret — set one of them (the same applies to " +
  "WATCHLIGHT_SIGNING_SECRET and WATCHLIGHT_TOKEN_SECRET)";

let warnedTokenSecretName = false;

/** Clear the once-per-process deprecation notice. Test-only; the Python package
 *  exposes the same flag for the same reason. @internal */
export function __resetSigningSecretWarning(): void {
  warnedTokenSecretName = false;
}

function warnTokenSecretName(): void {
  if (warnedTokenSecretName) return;
  warnedTokenSecretName = true;
  // eslint-disable-next-line no-console
  console.warn(
    "watchlight: `tokenSecret` / WATCHLIGHT_TOKEN_SECRET is the former name of " +
      "`signingSecret` / WATCHLIGHT_SIGNING_SECRET, which is what it is called now that it " +
      "signs approval tokens as well as scope tokens. The old name still works; rename it."
  );
}

/** Same bytes, in the same order? Two spellings of one secret are not a conflict. */
function sameSecrets(a: Uint8Array[] | undefined, b: Uint8Array[] | undefined): boolean {
  if (a === undefined || b === undefined) return a === b;
  if (a.length !== b.length) return false;
  return a.every((entry, i) => Buffer.from(entry).equals(Buffer.from(b[i])));
}

/**
 * The signing secrets in force, newest first. Sources, in precedence order:
 *
 *   1. the `signingSecret` option
 *   2. `WATCHLIGHT_SIGNING_SECRET`
 *   3. the `tokenSecret` option        (former name)
 *   4. `WATCHLIGHT_TOKEN_SECRET`       (former name)
 *
 * and then nothing, which leaves scope tokens failing closed. The former names
 * still work and warn once. A source under the new name and one under the old
 * name holding DIFFERENT values is refused rather than resolved silently — the
 * option/environment split does not matter, only that the two names disagree.
 */
function resolveSigningSecrets(opts: WatchlightOptions): Uint8Array[] | undefined {
  // Resolved in precedence order within each name, so `signingSecret` beats
  // WATCHLIGHT_SIGNING_SECRET and `tokenSecret` beats WATCHLIGHT_TOKEN_SECRET.
  const underNewName =
    normalizeSecrets(opts.signingSecret) ??
    normalizeSecrets(splitEnvSecrets(process.env.WATCHLIGHT_SIGNING_SECRET));
  const underOldName =
    normalizeSecrets(opts.tokenSecret) ??
    normalizeSecrets(splitEnvSecrets(process.env.WATCHLIGHT_TOKEN_SECRET));
  if (
    underNewName !== undefined &&
    underOldName !== undefined &&
    !sameSecrets(underNewName, underOldName)
  ) {
    throw new ScopeTokenError("mismatch", SIGNING_SECRET_CONFLICT_MESSAGE);
  }
  if (underOldName !== undefined) warnTokenSecretName();
  return underNewName ?? underOldName;
}

function newState(opts: WatchlightOptions): GovernorState {
  checkStrictPrincipal(opts.strictPrincipal);
  // Resolved once: the approval key falls back to the scope-token secret, so
  // both are derived from the same configured value.
  const signingSecrets = resolveSigningSecrets(opts);
  // Precedence: an option you pass > the environment > the built-in default.
  // An option left undefined falls through to the variable, so a process that
  // asked for no local trail does not get one anyway. Naming `auditDir` IS
  // naming a file destination, so AUDIT_FILE_ENV does not silence a trail the
  // caller gave a location to — losing a trail is the worse failure.
  const envDir = process.env[AUDIT_DIR_ENV];
  const auditDir = opts.auditDir ?? (envDir && envDir.trim() ? envDir : undefined);
  const auditFile =
    opts.auditFile ?? (opts.auditDir !== undefined ? undefined : envFlag(AUDIT_FILE_ENV));
  return {
    trail: new AuditTrail(
      auditFile === false ? null : path.join(auditDir ?? ".watchlight", "audit.jsonl"),
      opts.auditSink,
      { sinkBatch: opts.auditSinkBatch, sinkInterval: opts.auditSinkInterval }
    ),
    backend: selectBackend({
      apdpUrl: opts.apdpUrl,
      token: opts.token,
      tenantId: opts.tenantId,
    }),
    signingSecrets,
    approval: new ApprovalTokens(
      resolveApprovalKeys(opts.approvalSecret, signingSecrets),
      opts.approvalStore
    ),
    approvalOptions: { secret: opts.approvalSecret, store: opts.approvalStore },
    counterSource: opts.counterSource,
    policyCount: 0,
    announced: false,
    sources: new Set<string>(),
    maxDelegationDepth:
      opts.maxDelegationDepth === undefined
        ? DEFAULT_MAX_DELEGATION_DEPTH
        : checkMaxDelegationDepth(opts.maxDelegationDepth),
    auditOptions: {
      dir: auditDir,
      file: auditFile,
      sink: opts.auditSink,
      batch: opts.auditSinkBatch,
      interval: opts.auditSinkInterval,
    },
    backendOptions: { apdpUrl: opts.apdpUrl, token: opts.token, tenantId: opts.tenantId },
    auditEnvApplied: false,
    isDefault: false,
    wroteRecord: false,
    warnedDefaultSink: false,
  };
}

/** Why `strictPrincipal: false` is refused. The bare agent name it recorded is
 *  read by the engine as a `User`, so the agent was decided as a user with that
 *  id. The message is fixed. */
const STRICT_PRINCIPAL_REMOVED_MESSAGE =
  "strictPrincipal: false was removed in 0.15.0: a call that names no principal is " +
  'always decided and recorded as the typed Agent::"<name>". Name the subject at the ' +
  "call site with `principal` (see `principals.user`), and write agent-scoped policies " +
  'against Agent::"<name>". See docs/breaking-changes.md';

/** `strictPrincipal` is accepted only as `true` (or left out), so a deployment
 *  that still asks for the removed behaviour fails at start-up instead of being
 *  decided as a user. */
function checkStrictPrincipal(value: unknown): void {
  if (value !== undefined && value !== true) throw new RangeError(STRICT_PRINCIPAL_REMOVED_MESSAGE);
}

export interface ScopeOptions {
  tools?: readonly string[];
  resources?: readonly string[];
  intents?: readonly string[];
  /** Lowers this tree's depth limit below the governor's `maxDelegationDepth`;
   *  it never raises it. */
  maxDepth?: number;
  /** The root's time budget: a whole number of seconds from 1 to 2**32 - 1
   *  (omitted: 3600; `null` or a non-integer is a `TypeError`, out of range a
   *  `RangeError`). Each sub-agent
   *  scope gets at most what its parent has left: a larger named budget is
   *  refused, never shortened. */
  timeBudgetSeconds?: number;
}

/**
 * An in-process policy decision point for a single agent. Wraps the
 * `@watchlight/engine` core; policies are loaded from a file or added inline and
 * each governed call is authorized against them. Fail-closed: with no matching
 * policy, every call is denied.
 */
/** A root or renamed governor's own name — held in {@link GOVERNORS}. */
type Identity = { agent: string; unconfigured: boolean };
/** What {@link Watchlight.delegate} granted a governor: the minted scope and
 *  the actor chain recorded when it was minted. */
type Delegation = { readonly scope: Scope | undefined; readonly chain: readonly string[] };

const weakMapGetG = Function.prototype.call.bind(WeakMap.prototype.get) as unknown as <K extends object, V>(
  m: WeakMap<K, V>,
  k: K
) => V | undefined;
const weakMapSetG = Function.prototype.call.bind(WeakMap.prototype.set) as unknown as <K extends object, V>(
  m: WeakMap<K, V>,
  k: K,
  v: V
) => WeakMap<K, V>;

/** Governor → its shared state and identity, for every governor the SDK made
 *  (`new Watchlight`, `as`, `delegate`). Module-private: never exported. */
const GOVERNORS = new WeakMap<object, { shared: GovernorState; identity: Identity | undefined }>();
/** Governor → its {@link Delegation}, for every governor `delegate` made.
 *  "Delegated" means present here — never the length of a public field. */
const DELEGATIONS = new WeakMap<object, Delegation>();

const NOT_MADE_BY_SDK =
  "this governor was not made by watchlight (new Watchlight, as or delegate): a copy has no " +
  "engine and cannot decide";

/** The state a governor the SDK made shares with its renames and delegates —
 *  read from the registry, never from the object, so a copy has none. */
function sharedOf(gov: object): GovernorState {
  const g = weakMapGetG(GOVERNORS, gov);
  if (g === undefined) throw new TypeError(NOT_MADE_BY_SDK);
  return g.shared;
}

function identityOf(gov: object): Identity {
  const g = weakMapGetG(GOVERNORS, gov);
  if (g === undefined || g.identity === undefined) throw new TypeError(NOT_MADE_BY_SDK);
  return g.identity;
}

export class Watchlight {
  // Who a governor is, and what it may do, lives in module-private registries
  // the SDK alone writes (GOVERNORS, DELEGATIONS) — never on the object. A copy
  // of a governor (`Object.assign(Object.create(proto), gov)`) is in neither:
  // it has no engine and cannot decide.

  /** This governor's agent name: what decisions and records carry. */
  get agent(): string {
    const d = weakMapGetG(DELEGATIONS, this);
    if (d !== undefined) return d.chain[d.chain.length - 1];
    return identityOf(this).agent;
  }
  set agent(value: string) {
    if (weakMapGetG(DELEGATIONS, this) !== undefined) this._refuseAuthority("set", "governor attribute");
    identityOf(this).agent = value;
  }
  /** `true` when NO agent name was configured — neither the `agent` option nor
   *  {@link AGENT_ENV} — so {@link agent} is the reserved
   *  {@link UNCONFIGURED_AGENT} placeholder and this governor asserts no actor.
   *  `as`, `delegate` and `configureDefault({ agent })` all name it, and clear
   *  this. */
  get unconfigured(): boolean {
    if (weakMapGetG(DELEGATIONS, this) !== undefined) return false;
    return identityOf(this).unconfigured;
  }
  set unconfigured(value: boolean) {
    if (weakMapGetG(DELEGATIONS, this) !== undefined) this._refuseAuthority("set", "governor attribute");
    identityOf(this).unconfigured = value;
  }
  /** The delegation chain this governor acts under, root first; the last entry
   *  is {@link agent}. A governor that was not delegated to acts alone, so its
   *  chain is just its own name. Set by {@link delegate} from the scope the
   *  sub-agent was spawned under — never by a caller. */
  get actorChain(): readonly string[] {
    const d = weakMapGetG(DELEGATIONS, this);
    if (d !== undefined) return d.chain;
    return Object.freeze([identityOf(this).agent]);
  }
  set actorChain(_value: readonly string[]) {
    this._refuseAuthority("set", "governor attribute");
  }
  /** The scope a delegated governor acts under — the one {@link delegate}
   *  derived. Pass this governor (or this scope) to {@link delegate} again to
   *  go one level deeper. Undefined on a governor that is not a delegate. */
  get delegatedScope(): Scope | undefined {
    return weakMapGetG(DELEGATIONS, this)?.scope;
  }
  set delegatedScope(_value: Scope | undefined) {
    this._refuseAuthority("set", "governor attribute");
  }
  /** @internal What {@link delegate} granted this governor; `undefined` for a
   *  governor that was not delegated. The only test of "delegated". */
  _delegation(): Delegation | undefined {
    return weakMapGetG(DELEGATIONS, this);
  }

  // The state below is reached through accessors so that a renamed governor and the
  // governor it came from read and write ONE copy of it.
  private get _trail(): AuditTrail {
    this._applyEnvDefaults();
    return sharedOf(this).trail;
  }
  private get _signingSecrets(): Uint8Array[] | undefined {
    return sharedOf(this).signingSecrets;
  }
  private get _approval(): ApprovalTokens {
    return sharedOf(this).approval;
  }
  private get _counterSource(): CounterSource | undefined {
    return sharedOf(this).counterSource;
  }
  private get _announced(): boolean {
    return sharedOf(this).announced;
  }
  private set _announced(v: boolean) {
    sharedOf(this).announced = v;
  }

  constructor(opts: WatchlightOptions = {}) {
    const configured = resolveAgentName(opts, "new Watchlight({ agent })");
    // No name anywhere is not an error — the first five minutes must work with
    // no configuration — but it is not a name either: the governor carries the
    // reserved placeholder, asserts no actor, and says so once.
    weakMapSetG(GOVERNORS, this, {
      shared: newState(opts),
      identity: { agent: configured ?? UNCONFIGURED_AGENT, unconfigured: configured === undefined },
    });
  }

  /**
   * Another Watchlight acting under a different agent name, backed by THIS
   * governor's engine. It shares the engine, the compiled policies, the audit trail, the sink, the
   * scope-token secret and the policy count by reference — nothing is
   * reloaded, no second engine is constructed, and a policy added through
   * either one is immediately visible to both. Only the name stamped on audit
   * records and passed to the engine differs. Any number of names therefore
   * costs one engine and one policy load.
   *
   *     const billing = govern.as("billing-agent");
   *     const research = govern.as("research-agent");   // same engine
   */
  as(agent: string): Watchlight {
    assertAgentName(agent, "as(agent)");
    // A delegate's name is what the delegation granted. Renaming it — directly,
    // or through a per-call `agent` override, which lands here — would drop the
    // actor chain from the context and the record, so it is refused rather than
    // silently losing the delegation.
    if (this._delegation() !== undefined) {
      this._refuseAuthority(
        "as",
        "governor name",
        "as(agent): a delegated governor cannot be renamed — its name is part of the " +
          "actor chain. Use delegate(from, agent) to spawn a sub-agent under it."
      );
    }
    const renamed = Object.create(Watchlight.prototype) as Watchlight;
    // Shared BY REFERENCE — the whole point of the rename. Renaming is not
    // delegating: it acts alone under its own name. A rename NAMES it: the
    // renamed governor is configured even when the one it came from never was.
    weakMapSetG(GOVERNORS, renamed, { shared: sharedOf(this), identity: { agent, unconfigured: false } });
    Object.preventExtensions(renamed);
    return renamed;
  }

  /**
   * Spawn a governor for a SUB-AGENT under `scope`, and record the delegation.
   *
   * The sub-agent's authority is `scope` narrowed by `opts` — the engine's
   * strict-subset attenuation, so it can never hold what its parent lacks — and
   * its identity is the parent's {@link actorChain} with `agent` appended.
   * Every decision and every record it produces then carries the ordered chain
   * (root first) alongside the leaf actor, and a policy can ask either
   * question: `context.actor == "seat-picker"` (who made this call) or
   * `context.actor_chain.contains("flight-booker")` (whose delegation is this).
   *
   *     const root = await govern.scope({ tools: ["search", "book"] });
   *     const picker = govern.delegate(root, "seat-picker", { tools: ["search"] });
   *     await picker.authorize({ action: "search", principal: principals.user("alice") });
   *     govern.delegate(picker, "row-checker");          // one level deeper
   *
   * The engine, the compiled policies, the audit trail and the sink are shared
   * with this governor, exactly as for {@link as}. Throws
   * {@link AttenuationDenied} if `opts` widens the scope and
   * {@link DelegationDepthExceeded} past `maxDelegationDepth` — which also
   * bounds the chain at `maxDelegationDepth + 1` entries.
   *
   * The returned governor checks every {@link authorize} and {@link tool} call
   * against its scope before the policy is consulted: the tool, the resource,
   * the intent and the time budget. A call outside the scope is a `Deny`,
   * recorded with a `reason_code` and the dimension names that refused it, and
   * never reaches the engine. A tool, resource or intent outside the scope also
   * invalidates the governor: every later call through it, or through any
   * governor delegated from it, is denied, and {@link delegate} from it throws
   * {@link AttenuationDenied}. The time budget is checked when a call is
   * decided; a body already running is not interrupted. Invalidation is
   * process-local: a scope rebuilt with {@link scopeFromToken} does not carry
   * it.
   *
   * `from` must be a scope the SDK minted ({@link scope}, `attenuate`,
   * `delegate`, {@link scopeFromToken}); a scope built by hand throws
   * `TypeError` and the refusal is recorded. On a delegated governor, `from`
   * must also be its own scope or a scope minted under it.
   * Nor can a delegated governor make new authority — {@link scope},
   * {@link previewScope}, {@link scopeFromToken}, {@link mintApproval} and
   * {@link as} all throw `TypeError`. Nor can it change shared state:
   * {@link allow}, {@link load} and {@link reload} throw `TypeError`, and so
   * does setting its `agent`, `actorChain`, `delegatedScope` or
   * `unconfigured`. Each refusal is recorded.
   */
  delegate(from: Scope | Watchlight, agent: string, opts: AttenuateOptions = {}): Watchlight {
    assertAgentName(agent, "delegate(from, agent)");
    const parent = from instanceof Watchlight ? weakMapGetG(DELEGATIONS, from)?.scope : from;
    // A ScopePreview is data, never authority: only a real scope can delegate.
    if (!(parent instanceof Scope)) {
      throw new TypeError(
        "delegate(from, agent): `from` must be a scope, or a governor that was itself delegated"
      );
    }
    // Only a scope the SDK minted is authority. A scope built by hand — whatever
    // its fields or its parent say — is refused and recorded.
    if (!isMinted(parent)) {
      this._refuseAuthority(
        "delegate",
        `scope for ${agent}`,
        "delegate(from, agent): the scope was not minted by watchlight " +
          "(scope, attenuate, delegate or scopeFromToken)"
      );
    }
    const ownGrant = this._delegation();
    if (ownGrant !== undefined) {
      // A delegated governor delegates only what it was delegated: its own scope
      // or a scope minted under it. An invalidated lineage is refused first,
      // through the scope's own recorded deny.
      const own = ownGrant.scope;
      if (own === undefined || !isMinted(own)) this._refuseAuthority("delegate", `scope for ${agent}`);
      if (scopeLineageInvalidated(own)) {
        denyInvalidatedScope(own, assertNameList(opts.tools, "tools") ?? [...own.allowedTools], agent);
      }
      if (!scopeInLineage(parent, own)) this._refuseAuthority("delegate", `scope for ${agent}`);
    }
    // Attenuated through the SDK's own captured method, never the object's; and
    // the result is accepted only when the SDK minted it directly under
    // `parent`, for this agent.
    const child = attenuateScope(parent, { ...opts, agent });
    const chain = mintedChain(child);
    if (chain === undefined || !mintedChildOf(child, parent, agent)) {
      this._refuseAuthority(
        "delegate",
        `scope for ${agent}`,
        "delegate(from, agent): the granted scope was not minted under `from` for this agent"
      );
    }
    const sub = Object.create(Watchlight.prototype) as Watchlight;
    // `delegate(from, agent)` names the sub-agent explicitly; its name and chain
    // are the minted scope's, captured when it was granted.
    weakMapSetG(GOVERNORS, sub, { shared: sharedOf(this), identity: undefined });
    weakMapSetG(DELEGATIONS, sub, Object.freeze({ scope: child, chain }));
    Object.preventExtensions(sub);
    return sub;
  }

  /** `"in-process"` (Developer Edition) or `"networked"` (graduated to the
   *  control plane via WATCHLIGHT_APDP_URL). */
  get mode(): "in-process" | "networked" {
    return sharedOf(this).backend.kind;
  }

  // ── policy loading ────────────────────────────────────────────────

  /** Deliver every audit record still queued for a batching `auditSink`, and
   *  wait up to `timeoutMs` (default 5000) for an asynchronous sink to settle.
   *  Call it before a deliberate shutdown. Without batching there is no queue
   *  and it returns at once. Allowed on a delegated governor: it flushes the
   *  trail it shares with its root and changes no authority. */
  async flushAudit(timeoutMs = 5000): Promise<void> {
    if (!(Number.isFinite(timeoutMs) && timeoutMs >= 0)) {
      throw new RangeError("flushAudit: timeoutMs must be a non-negative number of milliseconds");
    }
    await this._trail.flushAndWait(timeoutMs);
  }

  /** Audit records the batching queue has dropped, oldest first, because the
   *  sink was slower than the rate records were produced. Above zero means the
   *  trail has holes that cannot be recovered — watch it. Read-only. */
  get auditDropped(): number {
    return this._trail.dropped;
  }

  /** How many policies this governor holds — the count shared with every governor
   *  from {@link as}. Counts what was added, not what the engine merged. */
  get policyCount(): number {
    return sharedOf(this).policyCount;
  }

  /** Whether any policy is loaded. `false` means every call is denied
   *  (fail-closed), which is a configuration mistake worth asserting on at
   *  start-up. */
  get hasPolicies(): boolean {
    return sharedOf(this).policyCount > 0;
  }

  /** Add one Cedar policy inline. Chainable. Always additive: calling it twice
   *  with the same code adds it twice (use {@link load} for a set you may load
   *  more than once). (In networked mode policies are managed by the control
   *  plane and this is ignored, with a one-time warning.)
   *
   *  REFUSED IF THE EFFECT CANNOT BE HONOURED: the engine refuses a policy whose
   *  `@enforcement_effect` value it does not implement, or whose annotation
   *  name is a near miss for `enforcement_effect`. That surfaces as
   *  {@link PolicyError} (its `code` names which), the same way a compile error
   *  does, below: the set never decides without the effect, which on a
   *  `permit` would turn an approval hold into a plain allow. Any other
   *  annotation is your own. Every policy entry point goes through here,
   *  {@link load} and the CLI included.
   *
   *  COMPILED BEFORE THE FIRST DECISION, NEVER SKIPPED. The engine compiles
   *  asynchronously, so a Cedar syntax error surfaces at {@link ready} or the
   *  first decision as {@link PolicyCompileError} — and from then on every
   *  decision throws it until {@link reload} replaces the set. A policy that
   *  does not compile is never left out of a set that goes on deciding.
   *
   *  A delegated governor cannot add a policy (`TypeError`, recorded): the
   *  policy set is shared, and only the root governor changes it. */
  allow(cedarCode: string, name?: string): this {
    this._refuseOnDelegate("allow", "policies");
    return this._add(cedarCode, name);
  }

  private _add(cedarCode: string, name?: string, source?: string): this {
    const policyName = name ?? `policy-${sharedOf(this).policyCount}`;
    sharedOf(this).backend.addPolicy({ name: policyName, code: cedarCode, source });
    sharedOf(this).policyCount += 1;
    return this;
  }

  /** Compile every queued policy now. Resolves to this governor, or rejects
   *  with {@link PolicyCompileError} naming the policy and the file it came
   *  from. `await govern.load("watchlight.policy.json").ready()` surfaces a
   *  Cedar error at start-up instead of at the first decision. On a networked
   *  backend the control plane holds the policies, and this resolves at once. */
  async ready(): Promise<this> {
    const engine = sharedOf(this).backend.engine();
    if (engine) await engine;
    return this;
  }

  /** Load policies from a JSON file in one of three shapes: a list of
   *  `{name, code}`, `{policies:[...]}`, or a single `{name, code}` object (the
   *  MCP PEP's one-policy-per-file shape, so one file serves both). Other keys
   *  on a policy (`id`, `description`) are ignored; `"active": false` is
   *  refused, because every loaded policy is enforced. Chainable.
   *
   *  NEVER EMPTY BY ACCIDENT. A missing path, a directory, invalid JSON, an
   *  unrecognised shape or a malformed entry throws, naming the file. A file
   *  that holds no policies throws too, unless you pass `{ allowEmpty: true }`:
   *  Cedar denies by default, so an empty set is safe but denies every governed
   *  call, and that should never happen unseen.
   *
   *  IDEMPOTENT PER SOURCE: the source is remembered under its real path
   *  (symlinks resolved), or under `sourceId` when you give one, and loading the
   *  same source again is a no-op — priming an engine in a factory and loading
   *  the same file again from an initialiser cannot double the set. A file that
   *  throws is not remembered, so loading it again once it is fixed works
   *  without `force`. Two different paths to the same file are one source; two files with the same
   *  content are two, unless you give them a shared `sourceId`. The memo is
   *  shared with every governor from {@link as}.
   *
   *  The memo is keyed on identity, not content: EDITING a file already loaded
   *  and calling `load` again is a no-op, and the new policies do not apply.
   *  Pass `{ force: true }` to load it again — policies are only ever added, so
   *  the previous copy stays and `policyCount` grows; construct a fresh
   *  governor when you need the old set gone.
   *
   *  A policy the engine refuses, for a Cedar error or for an
   *  `@enforcement_effect` it cannot honour, surfaces at {@link ready} or the
   *  next decision as {@link PolicyCompileError} or {@link PolicyError}, and
   *  every decision throws it until {@link reload} replaces the set. See
   *  {@link allow}.
   *
   *  A delegated governor cannot load policies (`TypeError`, recorded): the
   *  policy set is shared, and only the root governor changes it. */
  load(
    file: string,
    opts: { sourceId?: string; force?: boolean; allowEmpty?: boolean } = {}
  ): this {
    this._refuseOnDelegate("load", "policies");
    const key = opts.sourceId ?? resolveSource(file);
    if (!opts.force && sharedOf(this).sources.has(key)) return this;
    const entries = readPolicyFile(file, { op: "load", allowEmpty: opts.allowEmpty });
    for (const e of entries) this._add(e.code, e.name, file);
    sharedOf(this).sources.add(key);
    return this;
  }

  /**
   * REPLACE the policy set with this one. The counterpart to {@link load},
   * which only ever adds.
   *
   * ```ts
   * govern.reload("watchlight.policy.json");
   * govern.reload({ policies: [{ name: "read", code: "permit(...);" }] });
   * ```
   *
   * Everything the governor held is gone afterwards — policies from earlier
   * `load` calls, and every inline {@link allow}. That is the point: with only
   * `load` and `allow`, a live reload could add a permit but never remove one,
   * so it could only ever WIDEN authority. An operator console that can edit a
   * policy set has to be able to take one away.
   *
   * FAIL-CLOSED ON THE WAY IN. The new set is parsed before anything is
   * swapped, so a missing file or an empty set leaves the governor exactly as
   * it was and throws. Only those checks are atomic.
   *
   * A policy the engine refuses is not: the engine compiles asynchronously, so
   * it cannot throw here. The new set is swapped in, and the refusal surfaces at
   * {@link ready} or the next decision as {@link PolicyCompileError} (a Cedar
   * error) or {@link PolicyError} (an `@enforcement_effect` the engine cannot
   * honour). From then on every decision throws it until a reload with a set
   * that loads: the old set is gone, and the new one never decides without the
   * policy that failed. `await govern.reload(...).ready()` surfaces it at once.
   *
   * It reads the same file shapes as {@link load} and refuses the same
   * mistakes. A missing file or an empty set throws rather than replacing the
   * policies with nothing; there is no `allowEmpty` here. Cedar default-denies,
   * so an accidental empty reload would be safe but total — every governed call
   * in the process refused — and that is a failure to refuse loudly, not to
   * absorb.
   *
   * Governors made by {@link as} share the state and so share the reload. The
   * {@link load} memo is cleared, so a file loaded before can be loaded again
   * without `force`.
   *
   * A delegated governor cannot replace the policy set (`TypeError`,
   * recorded): only the root governor changes it.
   */
  reload(source: string | { policies: { name?: string; code: string }[]; sourceId?: string }): this {
    this._refuseOnDelegate("reload", "policies");
    if (sharedOf(this).backend.kind !== "in-process") {
      // On a networked backend the plane owns the policy set; addPolicy is a
      // no-op there, so a "reload" would look like it worked and change nothing.
      throw new Error(
        "reload replaces the local policy set, which a networked backend does not hold"
      );
    }
    // An empty set is refused either way: replacing the policies with nothing
    // would deny every governed call in this process.
    let entries: PolicyEntry[];
    let key: string | undefined;
    if (typeof source === "string") {
      entries = readPolicyFile(source, { op: "reload" });
      key = resolveSource(source);
    } else {
      if (!Array.isArray(source.policies)) {
        throw new Error('reload: { policies } takes a list of {"name", "code"} objects');
      }
      entries = policyEntries(source.policies, "the policies given", { op: "reload" });
      key = source.sourceId;
    }
    const backend = selectBackend(sharedOf(this).backendOptions);
    entries.forEach((e, offset) =>
      backend.addPolicy({
        name: e.name ?? `policy-${offset}`,
        code: e.code,
        source: typeof source === "string" ? source : undefined,
      })
    );
    sharedOf(this).backend = backend;
    sharedOf(this).policyCount = entries.length;
    sharedOf(this).sources = new Set<string>();
    if (key !== undefined) sharedOf(this).sources.add(key);
    return this;
  }

  /** The subject of a call that named none: a TYPED reference to this agent,
   *  `Agent::"<name>"` — when no human is on whose behalf the call runs, the
   *  agent is the subject, and typing it says so on sight and in a policy.
   *  Framework adapters use this so their
   *  `egress` records carry the same subject as the decision they join.
   *  @internal */
  _principal(explicit?: string, makeError?: (message: string) => Error): string {
    // An explicitly supplied principal is CHECKED, never quietly replaced.
    // `""` (from `user?.id ?? ""`) used to fall through to the agent here, so a
    // person's action was attributed to the runtime; it now raises.
    if (explicit !== undefined) return assertPrincipal(explicit, makeError);
    return principals.agent(this.agent);
  }

  // ── sub-agent scope attenuation ───────────────────────────────────

  /** Create a root capability scope for this agent, from which sub-agent scopes
   *  are attenuated (strict-subset). Async because the engine initializes
   *  lazily; `attenuate()` on the returned scope is synchronous. The tree is
   *  bounded by {@link maxDelegationDepth} (default 8); `maxDepth` lowers it for
   *  this tree only. A hop past the limit throws {@link DelegationDepthExceeded}. */
  /** The sub-agent depth limit in force for this governor — shared with every
   *  name made by {@link as} or {@link delegate}. */
  get maxDelegationDepth(): number {
    return sharedOf(this).maxDelegationDepth;
  }

  async scope(opts: ScopeOptions = {}): Promise<Scope> {
    this._refuseOnDelegate("scope", "root scope");
    return this._newRoot(opts, undefined);
  }

  /** {@link scope}, issued at `issuedAt` (epoch seconds; `undefined`: now). */
  private async _newRoot(opts: ScopeOptions, issuedAt: number | undefined): Promise<Scope> {
    this._refuseOnDelegate("scope", "root scope");
    // Bounded before the engine: the root's tools are recorded. The checked
    // arrays are the ones used — each iterable is read exactly once.
    opts = {
      ...opts,
      tools: assertNameList(opts.tools, "tools"),
      resources: assertNameList(opts.resources, "resources"),
      intents: assertNameList(opts.intents, "intents"),
    };
    const budget = this._rootBudget(opts.maxDepth);
    const timeBudgetSeconds = checkRootTimeBudget(opts.timeBudgetSeconds === undefined ? 3600 : opts.timeBudgetSeconds);
    const eng = sharedOf(this).backend.engine();
    if (!eng) {
      throw new Error(
        "sub-agent attenuation runs in-process; with WATCHLIGHT_APDP_URL set it is " +
          "enforced by the control plane server-side. Use the Enterprise API for networked attenuation."
      );
    }
    const engine = await eng;
    const issued = issuedAt ?? nowSeconds();
    const agent = this.agent;
    const tools = norm(opts.tools);
    const resources = norm(opts.resources);
    const intents = norm(opts.intents);
    const root = new Scope({
      engine,
      audit: this._trail,
      agent,
      allowedTools: tools,
      allowedResources: resources,
      allowedIntents: intents,
      maxDepth: budget,
      maxDelegationDepth: budget,
      timeBudgetSeconds,
      depth: 0,
      signingSecrets: this._signingSecrets,
      issuedAt: issued,
    });
    // Minted by the SDK, from the limits checked above — never read back from
    // the scope object: authority a delegate can be granted from.
    mintRoot(root, {
      agent,
      allowedTools: tools,
      allowedResources: resources,
      allowedIntents: intents,
      expiresAt: issued + timeBudgetSeconds,
      maxDepth: budget,
      timeBudgetSeconds,
      maxDelegationDepth: budget,
    });
    root.emitRoot();
    return root;
  }

  /**
   * What {@link scope} would grant, without granting it or recording anything —
   * for a page that shows an agent's authority. Call
   * {@link ScopePreview.previewAttenuate} on the result to preview each
   * sub-agent's scope, decided by the same engine check as
   * {@link Scope.attenuate}. A preview is data, never a scope: it cannot
   * authorize, delegate, or mint a token. A delegated governor cannot preview a
   * root scope (`TypeError`, recorded).
   */
  async previewScope(opts: ScopeOptions = {}): Promise<ScopePreview> {
    this._refuseOnDelegate("previewScope", "root scope");
    // Bounded before the engine: the root's tools are recorded. The checked
    // arrays are the ones used — each iterable is read exactly once.
    opts = {
      ...opts,
      tools: assertNameList(opts.tools, "tools"),
      resources: assertNameList(opts.resources, "resources"),
      intents: assertNameList(opts.intents, "intents"),
    };
    const budget = this._rootBudget(opts.maxDepth);
    const timeBudgetSeconds = checkRootTimeBudget(opts.timeBudgetSeconds === undefined ? 3600 : opts.timeBudgetSeconds);
    const eng = sharedOf(this).backend.engine();
    if (!eng) {
      throw new Error(
        "sub-agent attenuation runs in-process; with WATCHLIGHT_APDP_URL set it is " +
          "enforced by the control plane server-side. Use the Enterprise API for networked attenuation."
      );
    }
    return new ScopePreview({
      engine: await eng,
      allowed: true,
      allowedTools: norm(opts.tools),
      allowedResources: norm(opts.resources),
      allowedIntents: norm(opts.intents),
      maxDepth: budget,
      timeBudgetSeconds,
      depth: 0,
      maxDelegationDepth: budget,
      actorChain: [this.agent],
    });
  }

  /** A root scope's depth budget: the governor's limit, lowered (never raised)
   *  by `maxDepth`. */
  private _rootBudget(maxDepth: number | undefined): number {
    const limit = sharedOf(this).maxDelegationDepth;
    if (maxDepth === undefined) return limit;
    if (typeof maxDepth !== "number" || !Number.isInteger(maxDepth)) {
      throw new TypeError("maxDepth must be an integer");
    }
    if (maxDepth < 0) throw new RangeError("maxDepth must not be negative");
    return Math.min(maxDepth, limit);
  }

  /**
   * Re-establish a scope minted by {@link Scope.toToken} in another process.
   * Verifies the token's format, HMAC (constant-time), agent binding, `iat`/`exp`
   * window and lifetime bound, then rebuilds the root grant and replays every
   * level of the chain through the engine's strict-subset attenuation — exactly
   * as if `attenuate()` had been called here. The engine, not the token, decides
   * whether each level is a subset: a widened chain throws
   * {@link AttenuationDenied} even with a valid signature, and a chain whose
   * engine-granted result differs from the token's claim is rejected. Throws
   * {@link ScopeTokenError} when `signingSecret` is unset (fail-closed) or the
   * token is malformed, tampered, expired, or bound to a different agent. The
   * returned scope cannot outlive the token's `exp`, and a sub-agent scope
   * attenuated from it gets at most the whole seconds left before that `exp`: a
   * larger named budget is refused.
   *
   * The chain is replayed at one whole-second instant, the replayed root's issue
   * time, so each level's budget is checked against the level above it exactly
   * as granted, and a second ticking over mid-replay cannot refuse a valid
   * token.
   *
   * A delegated governor cannot re-establish a scope from a token (`TypeError`,
   * recorded): its authority is the scope it was delegated.
   */
  async scopeFromToken(token: string): Promise<Scope> {
    this._refuseOnDelegate("scopeFromToken", "scope token");
    // Any configured secret may have signed it — a rotation is two deploys, not
    // a cutover. Which one verified is never reported.
    const secrets = requireSecrets(this._signingSecrets);
    const claims = verifyScopeTokenAny(token, secrets, { agent: this.agent });
    // The receiving governor's own maxDelegationDepth still applies: a token
    // cannot carry a deeper tree than this governor permits.
    const rootBudget = Math.min(claims.root.max_depth, sharedOf(this).maxDelegationDepth);
    // Every level's budget is a whole number of seconds from 1 to 2**32 - 1,
    // checked before anything is replayed.
    try {
      checkRootTimeBudget(claims.root.time_budget_seconds);
    } catch {
      throw new ScopeTokenError("malformed", "claims.root.time_budget_seconds is out of range");
    }
    for (const step of claims.chain) {
      try {
        checkRootTimeBudget(step.time_budget_seconds);
      } catch {
        throw new ScopeTokenError("malformed", "claims.chain time_budget_seconds is out of range");
      }
    }
    const replayAt = nowSeconds();
    const root = await this._newRoot(
      {
        tools: claims.root.tools,
        resources: claims.root.resources,
        intents: claims.root.intents,
        maxDepth: rootBudget,
        timeBudgetSeconds: claims.root.time_budget_seconds,
      },
      replayAt
    );
    let scope = root;
    for (const step of claims.chain) {
      scope = scope._attenuateAt(
        {
          tools: step.tools,
          resources: step.resources,
          intents: step.intents,
          timeBudgetSeconds: step.time_budget_seconds,
        },
        replayAt
      );
    }
    // The engine's grant must be exactly what the token claimed for this level.
    const claimed = claims.chain.length ? claims.chain[claims.chain.length - 1] : claims.root;
    if (
      scope.depth !== claims.depth ||
      !sameSet(scope.allowedTools, claimed.tools) ||
      !sameSet(scope.allowedResources, claimed.resources) ||
      !sameSet(scope.allowedIntents, claimed.intents) ||
      scope.timeBudgetSeconds !== claimed.time_budget_seconds ||
      (claims.chain.length === 0 && scope.maxDepth !== rootBudget)
    ) {
      throw new ScopeTokenError("mismatch", "engine grant does not match the token's claim");
    }
    scope._bindExpiry(claims.exp);
    return scope;
  }

  // ── governing tools ───────────────────────────────────────────────

  /**
   * Wrap a function as a governed tool with the given `intent`. On every call
   * the engine authorizes `(agent, intent, tool/<name>)`. On ALLOW the function
   * runs; on anything else a {@link Denied} is thrown and the body never
   * executes. The returned function is async.
   */
  tool<A extends unknown[], R>(
    fn: (...args: A) => R,
    opts: {
      intent: string;
      /** Acting principal — value or `(args) => value`; build it with
       *  {@link principals} (`principals.user(sub)`). With none, the agent is
       *  the subject and is recorded as `Agent::"<name>"`. */
      principal?: Binding<A>;
      /** Agent name for this tool, overriding the governor's — the same rename
       *  {@link as} returns, applied to one tool. */
      agent?: string;
      /** Cedar resource entity — value or `(args) => value`. Defaults to
       *  `tool/<name>`. */
      resource?: Binding<A>;
      /** Attributes for Cedar `context.*` — object, `(args) => object`, or an
       *  async `(args) => Promise<object>` awaited before the decision, so a
       *  quota read from a durable store (`await govern.countersAsync(...)`)
       *  can feed the policy. */
      context?: ContextBinding<A>;
      /** Human-in-the-loop hook. Called when the decision is `NeedsApproval`;
       *  return `true` to proceed (records an approval), `false`/absent to hold
       *  (throws `NeedsApproval`). Refused on a delegated governor when the tool
       *  is wrapped (`TypeError`, recorded): a sub-agent never approves its own
       *  call — approve through the root governor ({@link mintApproval} there,
       *  then {@link authorize} with the token). */
      onNeedsApproval?: OnNeedsApproval;
      /** Egress hook. Awaited AFTER the body returns and BEFORE the result is
       *  handed back, with `{ intent, resource, principal, decisionId,
       *  obligations? }` — the `decisionId` and obligations of the decision
       *  that let the body run. Return a value to
       *  replace the payload; `void` passes it through; a throw propagates and
       *  the raw result is withheld (fail-closed). Writes a value-free `egress`
       *  audit record joined to the decision by `decision_id`. */
      onResult?: OnResult<Awaited<R>>;
      /** Deadline for `onResult`, in ms (default
       *  {@link DEFAULT_ON_RESULT_TIMEOUT_MS}). A hook that has not settled
       *  within it withholds the payload exactly as a throwing hook does: the
       *  call rejects with {@link EgressTimeout}, the `egress` record says
       *  `withheld: true`, and a hook that settles later is ignored — the
       *  payload is never released late. Must be a positive, finite number;
       *  there is no value that disables the deadline (see
       *  {@link DEFAULT_ON_RESULT_TIMEOUT_MS}). Validated here, where the tool
       *  is wrapped. */
      onResultTimeoutMs?: number;
    }
  ): Governed<A, R> {
    const intent = opts.intent;
    // A sub-agent never approves its own call: a delegate's NeedsApproval is
    // approved through the root governor.
    if (opts.onNeedsApproval) this._refuseApprovalHook("tool");
    // A delegated governor checks the tool's name against its scope: an unnamed
    // function has none to check, so it is refused rather than checked as
    // `anonymous`.
    if (this._delegation() !== undefined && !fn.name) {
      throw new TypeError(
        "tool(): a delegated governor checks the tool's name against its scope; wrap a named function"
      );
    }
    const name = fn.name || "anonymous";
    // Eager: a bad deadline is a wiring mistake, and it should not wait for the
    // first call — let alone the first payload it fails to bound — to say so.
    const timeoutMs = resolveEgressTimeoutMs(opts.onResultTimeoutMs);
    // A per-tool `agent` is exactly a rename of this governor (same engine, same
    // policies, same trail) with a different name on it.
    const gov = opts.agent ? this.as(opts.agent) : this;
    // The delegated scope, checked before the binding the next step evaluates:
    // an out-of-scope call never runs one. Recorded like any other decision,
    // then thrown.
    const refuseOutOfScope = (resource: string | undefined): void => {
      const gate = gov._scopeGate(name, resource, intent);
      if (!gate) return;
      const label =
        resource ?? (typeof opts.resource === "string" ? opts.resource : `tool/${name}`);
      gov._audit(intent, label, "Deny", DENY_REASON, {
        principal: typeof opts.principal === "string" ? opts.principal : undefined,
        decisionId: scopeDenyId(),
        reasonCode: gate.reasonCode,
        violations: gate.violations,
      });
      throw new Denied(name, intent, DENY_REASON);
    };
    return async (...args: A): Promise<Awaited<R>> => {
      // 1. tool, intent and time budget, before any binding runs.
      refuseOutOfScope(undefined);
      // 2. the resource, before the principal and context bindings.
      const resource = resolveBinding(opts.resource, args) ?? `tool/${name}`;
      refuseOutOfScope(resource);
      const principal = gov._principal(resolveBinding(opts.principal, args));
      // 3. the context; 4. the policy (authorize).
      // Awaited before the decision: an async binding (a durable counter, a
      // lookup) is part of the context the policy evaluates, never dropped.
      const context = await resolveContext(opts.context, args);
      // Run the body, then the egress hook (if any) over its result. `decisionId`
      // is the id of the decision that authorized THIS run.
      const run = async (d: AuthorizeResult): Promise<Awaited<R>> => {
        const out = (await fn(...args)) as Awaited<R>;
        if (!opts.onResult) return out;
        const info: EgressInfo = { intent, resource, principal, decisionId: d.decisionId };
        if (d.obligations) info.obligations = d.obligations;
        const { value } = await gov._applyOnResult(out, opts.onResult, info, { timeoutMs });
        return value;
      };

      const d = await gov._authorize({ principal, action: intent, resource, context }, name);
      if (d.allowed) return run(d);
      if (d.needsApproval) {
        if (opts.onNeedsApproval) {
          const ok = await opts.onNeedsApproval({
            intent,
            resource,
            principal,
            decisionId: d.decisionId,
            reason: d.reason,
          });
          if (ok) {
            const token = gov._mintApproval({ principal, action: intent, resource });
            const d2 = await gov._authorize(
              { principal, action: intent, resource, context, approval: token },
              name
            );
            if (d2.allowed) return run(d2);
          }
        }
        throw new NeedsApproval(name, intent, d.decisionId, d.reason);
      }
      throw new Denied(name, intent, d.reason || DENY_REASON);
    };
  }

  /**
   * Authorize a raw `(intent, tool)` pair, audit the decision, and return it.
   * Fail-closed. For a gate that decides for itself rather than wrapping a
   * function — the decision is {@link tool}'s, without running a body, under
   * this governor's agent and `tool/<name>`. To name a subject, supply a
   * `context`, or choose the resource, use {@link authorize}.
   */
  async check(
    intent: string,
    toolName: string
  ): Promise<{ allowed: boolean; decision: string; reason: string; principal: string; decisionId?: string; obligations?: Obligations }> {
    // On a delegated governor the scope checks the named tool, as tool() does:
    // the action is the intent, not a tool.
    const d = await this._authorize({ action: intent, resource: `tool/${toolName}` }, toolName);
    const out: { allowed: boolean; decision: string; reason: string; principal: string; decisionId?: string; obligations?: Obligations } = {
      allowed: d.allowed, decision: d.decision, reason: d.reason,
      // The subject the decision was recorded against — no acting subject was
      // named, so adapters report exactly what the decision record carries.
      principal: this._principal(),
      decisionId: d.decisionId,
    };
    if (d.obligations) out.obligations = d.obligations;
    return out;
  }

  /**
   * Authorize an action with full control — per-call `principal`, `resource`,
   * and Cedar `context` — and get a correlation id back. The low-level primitive
   * behind {@link tool}; use it directly for any consequential action.
   *
   * Returns a three-state verdict: `Allow` / `Deny` / `NeedsApproval`. A
   * `NeedsApproval` (matched permit annotated `require_approval`) is downgraded
   * to `Allow` when a valid single-use `approval` token — from
   * {@link mintApproval}, minted after a human confirms — is supplied.
   * Fail-closed and audited (value-free).
   *
   * On a governor from {@link delegate}, the call is first checked against the
   * delegated scope. The scope's tools must hold `action` and, for a
   * `tool/<name>` resource, `<name>` too — `authorize({ action: "book",
   * resource: "tool/search" })` is a `Deny` on a scope holding only `search` —
   * and the intent is `action`. ({@link check} and {@link governedHooks} check
   * the named tool, as {@link tool} does.) A call outside the scope is
   * a `Deny` the engine never sees, and an approval token cannot admit it (the
   * token is not consumed).
   */
  async authorize(req: {
    action: string;
    principal?: string;
    resource?: string;
    context?: Record<string, unknown>;
    /** A token from {@link mintApproval} (after human confirmation). */
    approval?: string;
    /** Agent name for this one call, overriding the governor's — the same rename
     *  {@link as} returns, applied to a single decision. It is what the record
     *  carries and what the policy reads as `context.actor`. A governor from
     *  {@link delegate} cannot be renamed, so on one it throws `TypeError`. */
    agent?: string;
  }): Promise<AuthorizeResult> {
    return this._authorize(req, undefined);
  }

  /** {@link authorize}, with `scopeTool`: the tool name {@link tool}
   *  checks against a delegated scope, whatever the resource says. */
  /** @internal {@link authorize}, with `scopeTool` naming the one tool a
   *  delegated scope checks ({@link tool}, {@link check}, governedHooks). */
  async _authorize(
    req: {
      action: string;
      principal?: string;
      resource?: string;
      context?: Record<string, unknown>;
      approval?: string;
      agent?: string;
    },
    scopeTool: string | undefined
  ): Promise<AuthorizeResult> {
    if (req.agent && req.agent !== this.agent) {
      const { agent, ...rest } = req;
      return this.as(agent)._authorize(rest, scopeTool);
    }
    // Before the try, so a malformed principal raises as itself rather than
    // being recorded and re-raised as an engine refusal — the same place a
    // ReservedContextError is raised, and for the same reason: it is the
    // caller's own input, not a verdict.
    if (req.principal !== undefined) assertPrincipal(req.principal);
    // Names longer than MAX_NAME_BYTES are refused here, before the engine and
    // before the trail: nothing is decided and nothing is recorded, so no record
    // is ever too long for the counters to read back.
    // A non-string or control character is refused too: the engine would
    // refuse it, and that refusal is recorded with the value it was given.
    assertName(req.action, "action");
    if (req.resource !== undefined) assertName(req.resource, "resource");
    let decided;
    try {
      decided = await this._decide(req, { scopeTool });
    } catch (e) {
      // A request the engine cannot evaluate is a refusal like any other: it is
      // recorded, then raised typed. (A `ReservedContextError` is the caller's
      // own context and is raised before anything reaches the engine.)
      if (
        e instanceof ReservedContextError ||
        e instanceof UnresolvedContextError ||
        e instanceof AuthorizeError
      )
        throw e;
      this._audit(req.action, req.resource ?? "resource", "Deny", DENY_REASON, {
        principal: req.principal,
      });
      // A policy set that did not compile is a configuration error, not a bad
      // request: raised as itself, so the message says which policy to fix.
      if (e instanceof PolicyCompileError || e instanceof PolicyError) throw e;
      throw new AuthorizeRequestError();
    }
    const { result, principal, resource, decisionId, gate } = decided;
    this._audit(req.action, resource, result.decision, result.reason, {
      principal,
      decisionId,
      approved: result.approved,
      reasonCode: gate?.reasonCode,
      violations: gate?.violations,
    });
    return result;
  }

  /**
   * The pure decision core behind {@link authorize}: check a delegated
   * governor's scope, run the engine, apply the approval-token downgrade, and
   * compute the three-state verdict — WITHOUT writing to the audit trail. Used
   * by {@link authorize} (which then audits) and by {@link test} (which must
   * not pollute the trail with fixture runs, and passes `invalidate: false` so
   * a fixture run never invalidates the governor).
   *
   * The scope check runs first: a call outside a delegated scope is a `Deny`
   * decided here, before the engine and before an approval token is consumed;
   * `gate` then carries its reason code and dimension names.
   */
  private async _decide(
    req: {
      action: string;
      principal?: string;
      resource?: string;
      context?: Record<string, unknown>;
      approval?: string;
    },
    opts: { scopeTool?: string; invalidate?: boolean } = {}
  ): Promise<{
    result: AuthorizeResult;
    principal: string;
    resource: string;
    decisionId?: string;
    gate?: ScopeGate;
  }> {
    const principal = this._principal(req.principal);
    const resource = req.resource ?? "resource";
    const tools = opts.scopeTool !== undefined ? [opts.scopeTool] : toolsOf(resource, req.action);
    const gate = this._scopeGate(tools[0], resource, req.action, opts.invalidate ?? true, tools.slice(1));
    if (gate) {
      const decisionId = scopeDenyId();
      const refused: AuthorizeResult = {
        decision: "Deny",
        allowed: false,
        needsApproval: false,
        approved: false,
        decisionId,
        // The same uniform reason as every other Deny.
        reason: reasonForVerdict("Deny"),
      };
      return { result: refused, principal, resource, decisionId, gate };
    }
    const raw = await sharedOf(this).backend.authorize({
      principal,
      action: req.action,
      resource,
      // The acting agent is the ACTOR, and its delegation chain the ACTOR
      // CHAIN — reserved context keys the SDK owns, so a policy can name the
      // runtime (`context.actor == "…"`) or its delegation
      // (`context.actor_chain.contains("…")`) independently of the subject it
      // acts for. A caller value that disagrees with either is refused.
      context: withActorContext(
        req.context,
        this.unconfigured ? undefined : this.agent,
        this.actorChain
      ),
    });
    let allowed = raw.decision === "Allow";
    let needsApproval = allowed && !!raw.needsApproval;
    let approved = false;
    if (needsApproval) {
      if (req.approval && (await this._approval.consume(req.approval, principal, req.action, resource))) {
        approved = true;
        needsApproval = false; // human-confirmed → proceed
      } else {
        allowed = false; // hold for approval
      }
    }
    const decision: AuthorizeResult["decision"] = allowed
      ? "Allow"
      : needsApproval
        ? "NeedsApproval"
        : "Deny";
    const result: AuthorizeResult = {
      decision,
      allowed,
      needsApproval,
      approved,
      decisionId: raw.decisionId,
      // Non-revealing, uniform reason (never the engine's specific one).
      reason: reasonForVerdict(decision),
    };
    // Obligations ride only on a final Allow: a NeedsApproval hold or a Deny
    // has nothing to honour, whatever the matched permits declared.
    if (decision === "Allow" && raw.obligations) result.obligations = raw.obligations;
    return { result, principal, resource, decisionId: raw.decisionId };
  }

  /**
   * Check one call against this governor's delegated scope.
   *
   * `undefined` lets the call go on to the policy. Otherwise the call is
   * refused, with a reason code and the dimension names:
   *
   * - `scope_missing` — a delegated governor (an actor chain longer than one)
   *   with no valid {@link Scope}. A root governor is never checked.
   * - `delegation_invalidated` — this scope, or a scope it was delegated from,
   *   was invalidated by an earlier call outside it.
   * - `scope_violation` — the tool, resource or intent is outside the scope. It
   *   invalidates the scope (unless `invalidate` is false).
   * - `time_budget_exceeded` — the scope is spent. It does not invalidate.
   * - `intent_required` — the scope restricts intents and the call names none.
   *   It does not invalidate.
   *
   * The checks run in that order, so an invalidated governor records
   * `delegation_invalidated` for every later call: never a second
   * `scope_violation`, and it is never invalidated again.
   *
   * `resource` `undefined` leaves the resource unchecked, for {@link tool} to
   * check the tool, intent and time before resolving any binding. The time
   * budget is checked when the call is decided; a body that is already running
   * is not interrupted. Invalidation is process-local: a scope rebuilt with
   * {@link scopeFromToken} in another process does not carry it.
   */
  private _scopeGate(
    tool: string | undefined,
    resource: string | undefined,
    intent: string | undefined,
    invalidate = true,
    also: readonly string[] = []
  ): ScopeGate | undefined {
    const grant = weakMapGetG(DELEGATIONS, this);
    if (grant === undefined) return undefined;
    const scope = grant.scope;
    // The limits are the record captured when the scope was minted — never the
    // scope object's own fields or prototype.
    if (scope === undefined || !isMinted(scope)) return { reasonCode: "scope_missing", violations: [] };
    if (scopeLineageInvalidated(scope)) return { reasonCode: "delegation_invalidated", violations: [] };
    // Membership checks one tool: the first named tool the record does not hold,
    // so any one outside it is a violation. A plain authorize names its action
    // and a `tool/<name>` label; tool(), check() and governedHooks name only the
    // tool, and their action is the intent.
    const out = mintedMembership(scope, tool, also, resource, intent, nowSeconds());
    if (out === undefined) return { reasonCode: "scope_missing", violations: [] };
    if (out.allowed) return undefined;
    if (out.reasonCode === "scope_violation" && invalidate) invalidateScope(scope);
    return { reasonCode: out.reasonCode, violations: [...out.violations] };
  }

  /**
   * Run a list of policy fixtures against the loaded policies and report which
   * pass — a golden-test harness for CI, so a policy change is verified before
   * it gates real actions. Each case asserts the expected verdict
   * (`Allow` / `Deny` / `NeedsApproval`) for a `(principal, action, resource,
   * context)`; set `approved: true` to mint a valid approval token and assert
   * the human-confirmed downgrade; set `obligations: { redact, maxItems,
   * logValues, extra }` to also assert the obligations an `Allow` must carry.
   * Does NOT write to the audit trail. A verdict mismatch is a failed result
   * (inspect `report.failed` and assert on it in your test runner); a malformed
   * fixture — missing `action`/`expect`, or an ill-typed `obligations` — throws.
   */
  async test(cases: readonly PolicyTestCase[]): Promise<PolicyTestReport> {
    return runPolicyTests(
      (req) => this._decide(req, { invalidate: false }).then((d) => d.result),
      (challenge) => this._mintApproval(challenge),
      cases,
      (name) => {
        // A renamed view shares this governor's engine, policies, secrets and
        // approval store — the same loaded set under a different `context.actor`.
        const other = this.as(name);
        return {
          decide: (req) => other._decide(req, { invalidate: false }).then((d) => d.result),
          mint: (challenge) => other._mintApproval(challenge),
        };
      }
    );
  }

  /**
   * Mint a single-use approval token for a specific `(principal, action,
   * resource)`, to pass to {@link authorize} after a human confirms a
   * `NeedsApproval` decision. Local HMAC, TTL-bounded (default 2 min). In
   * Enterprise these are KMS-signed and recorded in signed lineage.
   *
   * SCOPE OF THE DEFAULTS — both are per-process, and neither is upgraded
   * silently:
   *
   * * **The signing key.** With no `approvalSecret` (or `signingSecret`) the key
   *   is random and per-process: a token minted here is refused by any other
   *   process, and a redeploy invalidates every outstanding approval —
   *   indistinguishably from a genuine hold, since the reason is uniform.
   *   Configure `approvalSecret` to mint in one process and consume in another.
   * * **Single use.** "Used once" is reserved in the `approvalStore`, which
   *   defaults to a map in THIS process. It is atomic there — of N concurrent
   *   consumes of one token exactly one is approved — but behind two replicas
   *   the same token can be consumed once on EACH: single-use is per-replica,
   *   not per token, and that degrades silently under a routine scaling change.
   *   Configure `approvalStore` with a store every replica shares and
   *   single-use holds across all of them.
   *
   * Both live on the state a governor made by {@link as} shares, so a token minted
   * through one name and consumed through another is the SAME token: the second
   * use is refused as a replay, not admitted a second time.
   *
   * A delegated governor cannot mint an approval (`TypeError`, recorded): a
   * sub-agent never approves its own call. Mint on the governor the human
   * approves through, naming the sub-agent's principal.
   */
  mintApproval(
    challenge: { action: string; principal?: string; resource?: string },
    opts: { ttlMs?: number } = {}
  ): string {
    this._refuseOnDelegate("mintApproval", "approval");
    return this._mintApproval(challenge, opts);
  }

  /** @internal {@link mintApproval} for the governor's own approval paths — the
   *  `onNeedsApproval` hook of {@link tool} and {@link governedHooks}, and
   *  {@link test} — which run after the human (or the test) has decided. */
  _mintApproval(
    challenge: { action: string; principal?: string; resource?: string },
    opts: { ttlMs?: number } = {}
  ): string {
    return this._approval.mint(
      this._principal(challenge.principal),
      challenge.action,
      challenge.resource ?? "resource",
      opts.ttlMs ?? 120_000
    );
  }

  /**
   * Strip PII from text before an agent reads it (governed data minimization).
   * Deterministic, fail-closed. Writes a value-free `sanitization` record to the
   * audit trail (counts by PII type + mode — never the values, including any
   * `known` dictionary values) and returns the redacted text plus the report.
   * Operates on extracted text — extract a document to text first (never hand
   * the agent a "redacted PDF").
   *
   * `principal` names WHO the text was sanitized for and is written to the
   * record under the same key the decision line uses, so "what was redacted,
   * for whom" is answerable from that record alone — including when the
   * sanitization runs BEFORE any decision exists to join to. Omit it and the
   * agent is the subject, recorded as `Agent::"<name>"` exactly as a decision
   * with no named principal is. It is an identifier the caller supplies; never
   * anything derived from the content.
   */
  sanitize(content: string, opts: SanitizeOptions & { agent?: string } = {}): SanitizeResult {
    if (opts.agent && opts.agent !== this.agent) {
      const { agent, ...rest } = opts;
      return this.as(agent).sanitize(content, rest);
    }
    const { intent = "read", resource = "document", mode, types, decisionId, known, personExclusions } = opts;
    // Refused before anything is recorded, as on `authorize`.
    assertName(intent, "intent", (m) => new SanitizeError(m));
    assertName(resource, "resource", (m) => new SanitizeError(m));
    // The subject the redaction was performed FOR. A call that names none has
    // this agent as its subject — recorded as the TYPED `Agent::"<name>"`, the
    // same reference the decision line carries, never a bare name.
    // The primitive's own error type, so a bad principal fails as a
    // SanitizeError here exactly as it does on the module function.
    const principal = this._principal(opts.principal, (m) => new SanitizeError(m));
    // `decisionId` and `principal` are validated (bounded, no control chars)
    // inside sanitizeText before they are echoed onto the report and written to
    // the audit line; `known` values are redacted in-process and never reach the
    // report or the audit line.
    const result = sanitizeText(content, { mode, types, decisionId, principal, known, personExclusions });
    this._auditSanitize(intent, resource, result);
    return result;
  }

  /**
   * Screen text for prompt-injection / output-leak shapes before it (re-)enters
   * the model — a retrieved page, a tool result, a document — or before model
   * output leaves. Rule-based, deterministic, fail-closed. Writes a value-free
   * `screening` record to the audit trail (counts per family + `flagged` — never
   * the text) and returns the text (untouched in `report` mode, family markers
   * in `redact` mode) plus the report. Pass the `decisionId` of the decision
   * that governed the read to join the two records on `decision_id`, and
   * `principal` to name whom it was screened for (the agent, typed, when the
   * call names no subject — as on {@link sanitize}).
   */
  screen(
    content: string,
    opts: ScreenOptions & { intent?: string; resource?: string; agent?: string } = {}
  ): ScreenResult {
    if (opts.agent && opts.agent !== this.agent) {
      const { agent, ...rest } = opts;
      return this.as(agent).screen(content, rest);
    }
    const { intent = "read", resource = "content", mode, families, decisionId } = opts;
    assertName(intent, "intent", (m) => new ScreenError(m));
    assertName(resource, "resource", (m) => new ScreenError(m));
    // As in `sanitize`: the subject the screening was performed for, typed when
    // the call names none.
    // As above: the primitive's own error type.
    const principal = this._principal(opts.principal, (m) => new ScreenError(m));
    // `decisionId` and `principal` are validated (bounded, no control chars)
    // inside screenText before they are echoed onto the report and written to
    // the audit line.
    const result = screenText(content, { mode, families, decisionId, principal });
    this._auditScreen(intent, resource, result);
    return result;
  }

  /**
   * Fold this governor's local audit trail into a count the caller places in
   * Cedar `context` — the input to a quota policy such as
   * `permit(...) when { context.reads_this_hour < 100 }`. Counts DECISION
   * records (never `sanitization` / `egress` / `attenuation`) for this
   * `principal` — and, when given, this `intent` and `resource` — in any
   * spelling (a bare `u1` is `User::"u1"`), whose `ts` falls in
   * `(now - window, now]`. `outcome` selects `allowed` (default),
   * `denied` (Deny + NeedsApproval holds) or `all`. Reads only the local file
   * (an `auditSink` mirrors records elsewhere but is never read back), streams
   * it, and scans at most `maxBytes` from its end — `truncated` flags a lower
   * bound. A line it cannot read never lowers the count: it counts toward the
   * limit and is reported in `unreadable` (see {@link countAuditRecords});
   * nothing about it is echoed. A missing file is zero counts; an unreadable one throws
   * {@link AuditTrailUnreadable}. Synchronous, so it can run inside a `context`
   * binding right before the decision it feeds.
   *
   * With a `counterSource` configured this folds THAT store instead of the local
   * file — same query, same filters, same window — and `source` says which. A
   * source that throws or returns a non-count throws {@link CounterSourceError};
   * an asynchronous source throws too, naming {@link countersAsync}, rather than
   * quietly handing back a local number. The source is on the shared state, so
   * every governor made by {@link as} counts from the same place.
   */
  counters(opts: CountersOptions): Counters {
    if (this._counterSource) return countFromSource(this._counterSource, opts);
    return countAuditRecords(this._localTrailPath(), opts);
  }

  /**
   * {@link counters} for an asynchronous `counterSource` — the only way to read
   * one that returns a promise. Identical in every other respect, and identical
   * to `counters` when no source is configured (the local file is read
   * synchronously either way), so a caller can use it unconditionally. Await it
   * inside an async `context` binding — `context: async (...) => ({
   * reads_this_hour: (await govern.countersAsync(...)).count })` — or before the
   * `authorize` whose `context` it feeds.
   */
  async countersAsync(opts: CountersOptions): Promise<Counters> {
    if (this._counterSource) return countFromSourceAsync(this._counterSource, opts);
    return countAuditRecords(this._localTrailPath(), opts);
  }

  /** The local file counters fold when no `counterSource` is configured.
   *  Counters are folded from the LOCAL file; with `auditFile: false` there is
   *  nothing to fold, and a quota that cannot be counted must not read as zero
   *  (that would silently widen it). Fail closed instead — unless a
   *  `counterSource` answers, which is exactly the pairing `auditFile: false`
   *  calls for: the sink holds the records and the source counts them. */
  private _localTrailPath(): string {
    const trailPath = this._trail.path;
    if (trailPath === null) {
      throw new Error(
        "counters() reads the local audit file, which is disabled by `auditFile: false`; " +
          "configure a `counterSource` to count your own sink's records instead"
      );
    }
    return trailPath;
  }

  // ── internals ─────────────────────────────────────────────────────

  private _auditSanitize(intent: string, resource: string, result: SanitizeResult): void {
    this._announce();
    const { report } = result;
    // eslint-disable-next-line no-console
    console.log(
      `watchlight: SANIT ${intent.padEnd(9)} ${resource}     redacted ${report.total} (${report.mode})`
    );
    // Value-free: counts by PII type + mode only — never the PII values.
    const record: WritableAuditRecord<SanitizationRecord> = {
      ts: new Date().toISOString(),
      agent: this.agent,
      ...this._chainField(),
      intent,
      event: "sanitization",
      resource,
      mode: report.mode,
      detector: report.detectorVersion,
      counts: report.counts,
      total: report.total,
    };
    // Same key as the `authorize` line, so the two records join on `decision_id`.
    if (report.decisionId) record.decision_id = report.decisionId;
    // Same key, and the same typed vocabulary, as the `authorize` line: the
    // record names its subject even with no decision to join to.
    if (report.principal) record.principal = report.principal;
    this._writeAudit(record);
  }

  /**
   * Run an egress hook over a governed tool's result and audit the outcome.
   * Shared by {@link tool} and the framework adapters (`governTool`, the Claude
   * `PostToolUse` hook) so all three behave identically. An `undefined` or
   * `null` return passes the payload through; any other value replaces it. If
   * the hook throws — or outruns `timeoutMs`, which every caller now supplies
   * (`onResultTimeoutMs`, defaulting to {@link DEFAULT_ON_RESULT_TIMEOUT_MS}) —
   * the error propagates and NO value is returned — the raw result is withheld
   * (fail-closed) — after an `egress` record marks the payload as withheld. A
   * hook that settles after the deadline is ignored (never audited twice, never
   * released), and the deadline's timer is always cleared, so neither the timer
   * nor this frame outlives the call. The record is value-free: never the
   * result, nor anything derived from it.
   * @internal
   */
  async _applyOnResult<R>(
    result: R,
    hook: OnResult<R>,
    info: EgressInfo,
    opts: { timeoutMs?: number } = {}
  ): Promise<{ value: R; replaced: boolean }> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    // A copy: the record is written from `info`, which the hook must not be
    // able to change.
    const attempt = Promise.resolve().then(() => hook(result, { ...info }));
    // A late rejection after the deadline must not surface as an unhandled one.
    attempt.catch(() => {});
    const deadline = new Promise<never>((_, reject) => {
      if (opts.timeoutMs === undefined) return;
      timer = setTimeout(() => reject(new EgressTimeout()), opts.timeoutMs);
    });
    let replacement: R | void | null;
    try {
      replacement = await Promise.race([attempt, deadline]);
    } catch (e) {
      this._auditEgress(info, { replaced: false, withheld: true });
      throw e;
    } finally {
      if (timer !== undefined) clearTimeout(timer);
    }
    const replaced = replacement !== undefined && replacement !== null;
    this._auditEgress(info, { replaced });
    return { value: replaced ? (replacement as R) : result, replaced };
  }

  /**
   * The trace of an egress that was refused before its hook ran, because a name
   * it would have recorded broke a rule (the Claude hooks' PostToolUse fallback,
   * which has no decision to take checked names from). Value-free: the names are
   * the fixed placeholder {@link REFUSED_NAME} and the subject is this agent, so
   * nothing the caller supplied is written. An `egress` record never counts
   * toward a quota, so it cannot lower a count. @internal
   */
  _auditEgressRefused(): void {
    this._auditEgress(
      { intent: REFUSED_NAME, resource: REFUSED_NAME, principal: this._principal() },
      { replaced: false, withheld: true }
    );
  }

  private _auditEgress(info: EgressInfo, outcome: { replaced: boolean; withheld?: boolean }): void {
    this._announce();
    const disposition = outcome.withheld ? "withheld" : outcome.replaced ? "replaced" : "passthrough";
    // eslint-disable-next-line no-console
    console.log(`watchlight: EGRESS ${info.intent.padEnd(9)} ${info.resource}     ${disposition}`);
    // Value-free: the disposition of the payload only — never the payload, its
    // size, or anything derived from it. `decision_id` joins this line to the
    // call's decision record.
    const record: WritableAuditRecord<EgressRecord> = {
      ts: new Date().toISOString(),
      agent: this.agent,
      ...this._chainField(),
      principal: info.principal,
      intent: info.intent,
      event: "egress",
      resource: info.resource,
      replaced: outcome.replaced,
    };
    if (info.decisionId) record.decision_id = info.decisionId;
    if (outcome.withheld) record.withheld = true;
    this._writeAudit(record);
  }

  private _auditScreen(intent: string, resource: string, result: ScreenResult): void {
    this._announce();
    const { report } = result;
    // eslint-disable-next-line no-console
    console.log(
      `watchlight: SCREEN ${intent.padEnd(9)} ${resource}     flagged ${report.total} (${report.mode})`
    );
    // Value-free: counts per rule family + mode + flagged — never the text.
    const record: WritableAuditRecord<ScreeningRecord> = {
      ts: new Date().toISOString(),
      agent: this.agent,
      ...this._chainField(),
      intent,
      event: "screening",
      resource,
      mode: report.mode,
      detector: report.detectorVersion,
      counts: report.counts,
      total: report.total,
      flagged: report.flagged,
    };
    // Same key as the `authorize` line, so the two records join on `decision_id`.
    if (report.decisionId) record.decision_id = report.decisionId;
    // Same key, and the same typed vocabulary, as the `authorize` line: the
    // record names its subject even with no decision to join to.
    if (report.principal) record.principal = report.principal;
    this._writeAudit(record);
  }

  /** `actor_chain` for a record, and nothing at all when this governor is not
   *  a delegate — a call outside any delegation keeps the record shape it has
   *  always had, and its chain is the single-element `[agent]` anyway. */
  private _chainField(): { actor_chain?: string[] } {
    return this._delegation() !== undefined ? { actor_chain: [...this.actorChain] } : {};
  }

  private _announce(): void {
    if (this.unconfigured) warnUnconfiguredAgent();
    if (!this._announced) {
      // eslint-disable-next-line no-console
      console.log(`watchlight: governing '${this.agent}' (${sharedOf(this).backend.label})`);
      this._announced = true;
    }
  }

  /** Refuse new authority on a delegated governor (see
   *  {@link _refuseAuthority}); a governor that was not delegated passes. */
  private _refuseOnDelegate(method: string, label: string): void {
    if (this._delegation() !== undefined) this._refuseAuthority(method, label);
  }

  /** A delegated governor acts only under the scope it was delegated: it never
   *  makes a root scope, a scope from a token, an approval token, or a
   *  delegation from a scope outside its own lineage. Record a value-free `Deny`
   *  (`reason_code` `authority_refused`), then throw `TypeError`. */
  private _refuseAuthority(method: string, label: string, message?: string): never {
    this._audit(method, label, "Deny", DENY_REASON, {
      decisionId: scopeDenyId(),
      reasonCode: "authority_refused",
    });
    throw new TypeError(
      message ??
        `${method}: a delegated governor acts only under the scope it was delegated. ` +
          "Use delegate(this, agent) to narrow it for a sub-agent."
    );
  }

  /** @internal Refuse an approval hook on a delegated governor (`TypeError`,
   *  recorded): a sub-agent never approves its own call. */
  _refuseApprovalHook(where: string): void {
    if (this._delegation() !== undefined) {
      this._refuseAuthority(
        where,
        "approval hook",
        `${where}: a delegated governor cannot take onNeedsApproval — a sub-agent never ` +
          "approves its own call; approve through the root governor (mintApproval, then " +
          "authorize with the token)"
      );
    }
  }

  private _audit(
    intent: string,
    resource: string,
    decision: DecisionRecord["decision"],
    reason: string,
    extra: {
      principal?: string;
      decisionId?: string;
      approved?: boolean;
      reasonCode?: ScopeReasonCode;
      violations?: readonly ScopeDimension[];
    } = {}
  ): void {
    this._announce();
    const tag =
      decision === "Allow" ? (extra.approved ? "OK✓" : "ALLOW") : decision === "NeedsApproval" ? "APPRV?" : "DENY";
    const trailer = decision === "Allow" ? "" : `     ${reason || DENY_REASON}`;
    // eslint-disable-next-line no-console
    console.log(`watchlight: ${tag.padEnd(6)} ${intent.padEnd(9)} ${resource}${trailer}`);
    // Value-free audit: argument VALUES never enter the trail — only the
    // governance decision + correlation id. Mirrors the production audit contract.
    const record: WritableAuditRecord<DecisionRecord> = {
      ts: new Date().toISOString(),
      agent: this.agent,
      ...this._chainField(),
      // Never the agent standing in for an unnamed subject: `_principal` has
      // already resolved it (to the typed Agent::"<name>" by default).
      principal: this._principal(extra.principal),
      intent,
      event: "decision",
      resource,
      decision,
    };
    if (extra.decisionId) record.decision_id = extra.decisionId;
    if (extra.approved) record.approved = true;
    // A delegated governor's refusal of a call outside its scope: the reason
    // code and the dimension NAMES that refused it — never the scope's contents.
    if (extra.reasonCode) record.reason_code = extra.reasonCode;
    if (extra.violations && extra.violations.length) record.violations = [...extra.violations];
    this._writeAudit(record);
  }

  /** The single funnel for every audit record this governor produces: the local
   *  `audit.jsonl` append, then the optional `auditSink` (fire-and-forget). */
  private _writeAudit(record: AuditRecord): void {
    if (!sharedOf(this).wroteRecord) {
      sharedOf(this).wroteRecord = true;
      // The exported default governor is pre-constructed, so nothing has had a
      // chance to give it a durable destination. Say it once, the first time it
      // writes — a trail that exists only in the working directory is a
      // configuration choice, not an accident.
      // Only when the local file IS the whole trail: with the file off the trail
      // says its own, different thing (nothing has a destination).
      if (
        sharedOf(this).isDefault &&
        this._trail.path !== null &&
        !this._trail.hasSink &&
        !sharedOf(this).warnedDefaultSink
      ) {
        sharedOf(this).warnedDefaultSink = true;
        // eslint-disable-next-line no-console
        console.warn(
          "watchlight: the default governor writes only to the local audit file — " +
            "no auditSink is configured. Call configureDefault({ auditSink }) before the " +
            "first governed call to send records to a durable destination."
        );
      }
    }
    this._trail.write(record);
  }

  /** Apply options to a governor that has not written an audit record yet.
   *  Behind {@link configureDefault}; not part of the public surface. Refused
   *  on a delegated governor.
   *  @internal */
  _configure(opts: WatchlightOptions): void {
    this._refuseOnDelegate("configure", "configuration");
    const shared = sharedOf(this);
    checkStrictPrincipal(opts.strictPrincipal);
    // The environment layer lands FIRST, so an explicit option below overwrites
    // it — option > environment > default, in every order the two can arrive in.
    this._applyEnvDefaults();
    if (shared.wroteRecord) {
      const conflict = this._configurationConflict(opts);
      // Every option passed is already in force, so there is nothing to change
      // and no trail to split. A defensive second call — the same configuration
      // applied twice, from two entry points into one process — is not an error.
      if (conflict === undefined) return;
      throw new Error(
        "configureDefault ran after the default governor wrote its first audit record, " +
          `and ${conflict}. The records already written would not reach the new ` +
          "destination, and a trail split across two of them reads like a data bug. " +
          "Options identical to the ones already in force are accepted; ask " +
          "canConfigureDefault() whether a change is still possible."
      );
    }
    if (opts.agent !== undefined) {
      assertAgentName(opts.agent, "configureDefault({ agent })");
      const identity = identityOf(this);
      identity.agent = opts.agent;
      identity.unconfigured = false;
    }
    if (opts.auditDir !== undefined || opts.auditFile !== undefined || opts.auditSink !== undefined) {
      // MERGE: a later call that names only one audit option must not drop the
      // sink (or the directory) an earlier one configured.
      const audit = shared.auditOptions;
      if (opts.auditDir !== undefined) audit.dir = opts.auditDir;
      if (opts.auditFile !== undefined) audit.file = opts.auditFile;
      if (opts.auditSink !== undefined) audit.sink = opts.auditSink;
      rebuildAuditTrail(shared);
    }
    // The signing secrets and the approval state are rebuilt TOGETHER: the
    // approval key falls back to the signing secret, so changing one without the
    // other would leave approvals on a key nothing else holds.
    const approvalChanged =
      opts.approvalSecret !== undefined || opts.approvalStore !== undefined;
    if (opts.signingSecret !== undefined || opts.tokenSecret !== undefined) {
      shared.signingSecrets = resolveSigningSecrets(opts);
      shared.approvalOptions.secret = opts.approvalSecret ?? shared.approvalOptions.secret;
      shared.approvalOptions.store = opts.approvalStore ?? shared.approvalOptions.store;
      shared.approval = new ApprovalTokens(
        resolveApprovalKeys(shared.approvalOptions.secret, shared.signingSecrets),
        shared.approvalOptions.store
      );
    } else if (approvalChanged) {
      // MERGE, like the audit options: naming only the store must not drop a
      // secret an earlier call configured.
      if (opts.approvalSecret !== undefined) shared.approvalOptions.secret = opts.approvalSecret;
      if (opts.approvalStore !== undefined) shared.approvalOptions.store = opts.approvalStore;
      shared.approval = new ApprovalTokens(
        resolveApprovalKeys(shared.approvalOptions.secret, shared.signingSecrets),
        shared.approvalOptions.store
      );
    }
    if (opts.counterSource !== undefined) shared.counterSource = opts.counterSource;
    if (opts.maxDelegationDepth !== undefined) {
      shared.maxDelegationDepth = checkMaxDelegationDepth(opts.maxDelegationDepth);
    }
    if (opts.apdpUrl !== undefined || opts.token !== undefined || opts.tenantId !== undefined) {
      // A different backend is a different policy holder: the policies added to
      // the old one do not move with it.
      shared.backendOptions = {
        apdpUrl: opts.apdpUrl,
        token: opts.token,
        tenantId: opts.tenantId,
      };
      shared.backend = selectBackend(shared.backendOptions);
      shared.policyCount = 0;
      shared.sources.clear();
    }
  }

  /** Fold the environment layer — {@link AUDIT_DIR_ENV} and {@link
   *  AUDIT_FILE_ENV} — into the DEFAULT governor's audit destination, once, at
   *  its first use.
   *
   *  Lazy on purpose: reading it at import time would make the variable's effect
   *  depend on whether the application imported the SDK before or after setting
   *  it. A governor constructed by an application names its own audit options at
   *  the call site, so neither variable touches it.
   *  @internal */
  private _applyEnvDefaults(): void {
    const state = sharedOf(this);
    if (state.auditEnvApplied || !state.isDefault) return;
    state.auditEnvApplied = true;
    const envDir = process.env[AUDIT_DIR_ENV];
    const envFile = envFlag(AUDIT_FILE_ENV);
    let changed = false;
    if (envDir !== undefined && envDir.trim().length > 0) {
      state.auditOptions.dir = envDir;
      changed = true;
    }
    if (envFile !== undefined) {
      state.auditOptions.file = envFile;
      changed = true;
    }
    if (changed) rebuildAuditTrail(state);
  }

  /** The first option that would CHANGE the configuration already in force,
   *  described without ever naming a secret's value — or `undefined` when every
   *  option passed already matches, which makes the call a no-op.
   *
   *  A callable or an object — `auditSink`, `approvalStore`, `counterSource` —
   *  matches only when it is the SAME function reference (`===`). A method read
   *  off an object twice (`store.insert`) is one reference and matches; anything
   *  BUILT a second time does not — a fresh arrow function, a new closure, and
   *  `fn.bind(obj)`, which returns a new function on every call, so bind once and
   *  pass the result. An equivalent callable built again is reported as a
   *  conflict rather than assumed equal: the reverse would silently keep the
   *  first one and quietly discard the records the caller believed it had just
   *  redirected. (The Python lane compares identity then `==`, so a bound method
   *  such as `records.append` — a new object on every attribute access — matches
   *  itself; the two lanes agree on every case a caller can observe.)
   *  @internal */
  private _configurationConflict(opts: WatchlightOptions): string | undefined {
    const shared = sharedOf(this);
    const audit = shared.auditOptions;
    if (opts.agent !== undefined && opts.agent !== this.agent) {
      return `agent would change from "${this.agent}" to "${opts.agent}"`;
    }
    if (opts.auditDir !== undefined && auditDirKey(opts.auditDir) !== auditDirKey(audit.dir)) {
      return `auditDir would change from "${auditDirOf(audit.dir)}" to "${auditDirOf(opts.auditDir)}"`;
    }
    const inForceFile = audit.file !== false;
    const requestedFile = opts.auditFile !== false;
    if (opts.auditFile !== undefined && requestedFile !== inForceFile) {
      return `auditFile would change from ${inForceFile} to ${requestedFile}`;
    }
    if (opts.auditSink !== undefined && opts.auditSink !== audit.sink) {
      return (
        "auditSink would change — a sink matches only when it is the SAME object, which " +
        "is the only way two functions can be compared"
      );
    }
    if (
      (opts.signingSecret !== undefined || opts.tokenSecret !== undefined) &&
      !sameSecrets(resolveSigningSecrets(opts), shared.signingSecrets)
    ) {
      return "signingSecret would change (a secret's value is never reported)";
    }
    if (
      opts.approvalSecret !== undefined &&
      !sameSecrets(
        normalizeApprovalSecrets(opts.approvalSecret),
        normalizeApprovalSecrets(shared.approvalOptions.secret)
      )
    ) {
      return "approvalSecret would change (a secret's value is never reported)";
    }
    if (opts.approvalStore !== undefined && opts.approvalStore !== shared.approvalOptions.store) {
      return "approvalStore would change — a store matches only when it is the SAME object";
    }
    if (opts.counterSource !== undefined && opts.counterSource !== shared.counterSource) {
      return "counterSource would change — a source matches only when it is the SAME object";
    }
    if (opts.maxDelegationDepth !== undefined && opts.maxDelegationDepth !== shared.maxDelegationDepth) {
      return `maxDelegationDepth would change from ${shared.maxDelegationDepth} to ${opts.maxDelegationDepth}`;
    }
    for (const key of ["apdpUrl", "tenantId"] as const) {
      if (opts[key] !== undefined && opts[key] !== shared.backendOptions[key]) {
        return `${key} would change from ${JSON.stringify(shared.backendOptions[key])} to ${JSON.stringify(opts[key])}`;
      }
    }
    // The bearer token is a credential: compared, never echoed.
    if (opts.token !== undefined && opts.token !== shared.backendOptions.token) {
      return "token would change (a credential's value is never reported)";
    }
    return undefined;
  }
}

// The SDK never dispatches its own calls through a prototype a caller can
// patch: a governor's methods — the scope gate among them — are frozen at load.
Object.freeze(Watchlight.prototype);

/** A ready-to-use default governor so `import { govern } from "@watchlight/sdk"`
 *  just works. Starts with NO policies — fail-closed — until you `govern.load()`
 *  a file or `govern.allow()` a policy inline, and with no audit sink until
 *  {@link configureDefault} gives it one. */
export const govern = new Watchlight();
// Marked so the first record it writes can point out that it has no sink.
sharedOf(govern).isDefault = true;

/**
 * Configure the exported {@link govern} — the one governor an application never
 * constructs, and therefore the one that could not otherwise be given an
 * `auditSink`, an `auditDir`, a `signingSecret` or a name.
 *
 *     import { govern, configureDefault } from "@watchlight/sdk";
 *     configureDefault({ agent: "billing-agent", auditSink: (r) => ship(r) });
 *
 * Call it before the first governed call. Only the options you pass are
 * applied, and they MERGE with any earlier call's — configuring `auditDir`
 * after an `auditSink` keeps the sink. Policies already added survive — except
 * when `apdpUrl` / `token` / `tenantId` switch the backend, which replaces the
 * policy holder and resets the count.
 *
 * Calling it AFTER the default governor has written its first audit record is
 * accepted when every option passed matches what is already in force — a
 * defensive second call is a no-op, not an exception path — and throws naming
 * the first option that would CHANGE otherwise: records written before a sink
 * existed cannot be sent to it, and a trail split across two destinations reads
 * like a data bug. Ask {@link canConfigureDefault} when you want to know first.
 * A callable or an object (`auditSink`, `approvalStore`, `counterSource`)
 * matches only when it is the same function reference — `store.insert` read
 * twice is one reference, while a fresh arrow function or a new `fn.bind(obj)`
 * is a different sink and conflicts. Secret values are compared in constant time
 * and never appear in the message.
 *
 * An explicit option here always wins over {@link AUDIT_DIR_ENV} / {@link
 * AUDIT_FILE_ENV}, which in turn win over the built-in defaults.
 */
export function configureDefault(opts: WatchlightOptions): Watchlight {
  govern._configure(opts);
  return govern;
}

/**
 * Whether {@link configureDefault} can still CHANGE the default governor's
 * configuration: `true` until it has written its first audit record, `false`
 * afterwards. It is the question the defensive try/catch was really asking, and
 * asking it mutates nothing.
 *
 *     import { canConfigureDefault, configureDefault } from "@watchlight/sdk";
 *
 *     if (canConfigureDefault()) {
 *       configureDefault({ agent: "billing-agent", auditSink: ship });
 *     }
 *
 * `false` does not mean every call fails: options identical to the ones already
 * in force are still accepted, because applying them changes nothing.
 */
export function canConfigureDefault(): boolean {
  return !sharedOf(govern).wroteRecord;
}
