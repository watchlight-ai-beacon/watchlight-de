// Sub-agent scope attenuation — the TS mirror of Python `watchlight.attenuation`.
//
// A Scope is a capability set that can spawn strictly-narrower child scopes. Any
// dimension a child requests that the parent does not hold is denied by the real
// engine strict-subset validator (@watchlight/engine), and every attenuation is
// written to the value-free audit trail. Every tree is bounded by its
// maxDelegationDepth — a governance control (default 8); a hop past it is a deny
// with reason code DELEGATION_DEPTH_EXCEEDED.
//
// A child's timeBudgetSeconds is granted exactly or refused, never shortened. A
// child that names none inherits the whole seconds its parent has left
// (Scope.remainingSeconds()); a named budget larger than that, or than the
// parent's own budget, is refused with a TimeBudget violation.

import * as crypto from "node:crypto";
import type { Engine, GrantedScope, RequestedScope } from "@watchlight/engine";
import * as path from "node:path";
import { AuditTrail, type AttenuationRecord, type WritableAuditRecord } from "./audit";
import { assertActorChain, assertAgentNameRules, assertNameList } from "./principals";
import {
  MAX_CHAIN_LENGTH,
  ScopeTokenError,
  nowSeconds,
  signingSecret,
  signScopeToken,
  type ScopeRootClaim,
  type ScopeStepClaim,
  type ScopeTokenClaims,
} from "./scope-token";

/** Default `maxDelegationDepth`: how many attenuation hops a sub-agent tree may go
 *  below its root (depth 0). A governance control, not an edition limit. */
export const DEFAULT_MAX_DELEGATION_DEPTH = 8;

/** Reason code on a refused attenuation that would exceed `maxDelegationDepth`. */
export const DELEGATION_DEPTH_EXCEEDED = "DELEGATION_DEPTH_EXCEEDED" as const;

/** Raised when a requested child scope is not a strict subset of its parent. */
export class AttenuationDenied extends Error {
  readonly violations: string[];
  readonly reason: string;
  constructor(violations: string[], reason: string) {
    super(`sub-agent scope denied: ${reason}`);
    this.name = "AttenuationDenied";
    this.violations = violations;
    this.reason = reason;
  }
}

/** Thrown when an attenuation would take a sub-agent tree deeper than its
 *  `maxDelegationDepth`. A deny like any other refused attenuation — the child is
 *  never created — with a distinct {@link code} so it can be told apart from a
 *  scope that is not a strict subset. `depth` is the depth the refused child
 *  would have had; `limit` is the limit it exceeded. */
export class DelegationDepthExceeded extends AttenuationDenied {
  readonly code: typeof DELEGATION_DEPTH_EXCEEDED = DELEGATION_DEPTH_EXCEEDED;
  readonly depth: number;
  readonly limit: number;
  constructor(depth: number, limit: number) {
    super(["MaxDepth"], `delegation depth ${depth} exceeds max_delegation_depth ${limit}`);
    this.name = "DelegationDepthExceeded";
    this.depth = depth;
    this.limit = limit;
  }
}

const norm = (x?: readonly string[] | null): string[] => (x ? [...x] : []);

/** The largest time budget the engine accepts (an unsigned 32-bit count of seconds). */
export const MAX_TIME_BUDGET_SECONDS = 2 ** 32 - 1;

/** The fixed reason for a named time budget the parent cannot give. It states
 *  only the whole seconds available, never the requested value. */
function budgetRefusal(available: number): string {
  if (available <= 0) return "the parent scope has less than one second left; at most 0 seconds are available";
  return `time_budget_seconds exceeds the parent's remaining time; at most ${available} seconds are available`;
}

/** Fixed reason for a named child budget that is not a whole number of seconds
 *  in range. Never carries the value. */
const INVALID_BUDGET = `time_budget_seconds must be a whole number of seconds from 1 to ${MAX_TIME_BUDGET_SECONDS}`;

/** Whether `value` is a whole number of seconds from 1 to
 *  {@link MAX_TIME_BUDGET_SECONDS}. */
const isValidBudget = (value: unknown): value is number =>
  typeof value === "number" && Number.isInteger(value) && value >= 1 && value <= MAX_TIME_BUDGET_SECONDS;

/** A root scope's time budget: a whole number of seconds from 1 to
 *  {@link MAX_TIME_BUDGET_SECONDS}. Value-free `TypeError` or `RangeError`
 *  otherwise, so a root can never start spent, negative or unbounded. */
export function checkRootTimeBudget(timeBudgetSeconds: unknown): number {
  if (typeof timeBudgetSeconds !== "number" || !Number.isInteger(timeBudgetSeconds)) {
    throw new TypeError("timeBudgetSeconds must be an integer");
  }
  if (!isValidBudget(timeBudgetSeconds)) {
    throw new RangeError(`timeBudgetSeconds must be from 1 to ${MAX_TIME_BUDGET_SECONDS}`);
  }
  return timeBudgetSeconds;
}

/** The bounds on a child scope's request (see `principals.ts`): each list
 *  bounded in entries and bytes, the sub-agent's name a valid agent name, and
 *  the chain it extends within `MAX_ACTOR_CHAIN_BYTES`. Value-free `TypeError`;
 *  nothing is decided or recorded. */
function checkRequest(opts: AttenuateOptions, chain: readonly string[], where: string): AttenuateOptions {
  // The checked arrays replace the caller's: each iterable is read exactly once.
  const checked: AttenuateOptions = {
    ...opts,
    tools: assertNameList(opts.tools, "tools"),
    resources: assertNameList(opts.resources, "resources"),
    intents: assertNameList(opts.intents, "intents"),
  };
  if (opts.agent !== undefined && opts.agent !== null && opts.agent !== "") {
    assertAgentNameRules(opts.agent, where);
    assertActorChain([...chain, opts.agent], where);
  }
  return checked;
}
/** Fixed message for a spent scope (never carries scope or token details). */
const EXPIRED_SCOPE = "scope has expired";
const nodeId = (): string => crypto.randomBytes(4).toString("hex");

// ── per-call scope membership ───────────────────────────────────────────────
//
// A delegated governor checks every call against the scope it was delegated
// under, before the policy is consulted.
// The TS mirror of Python `attenuation._scope_membership`; both lanes run
// tests/fixtures/scope_membership.json.

/** Reason codes a delegated governor records on a call its scope refuses. */
export type ScopeReasonCode =
  | "scope_violation"
  | "intent_required"
  | "time_budget_exceeded"
  | "delegation_invalidated"
  | "scope_missing"
  | "authority_refused";

/** A scope dimension a refused call names. */
export type ScopeDimension = "AllowedTools" | "AllowedResources" | "AllowedIntents" | "TimeBudget";

/** The outcome of {@link scopeMembership}. */
export type ScopeMembership =
  | { allowed: true }
  | { allowed: false; reasonCode: ScopeReasonCode; violations: ScopeDimension[] };

const DIMENSIONS: readonly ScopeDimension[] = ["AllowedTools", "AllowedResources", "AllowedIntents", "TimeBudget"];

/** The one character a resource matcher gives a meaning to. */
const WILDCARD = "*";

/** Recorded when a delegated governor is refused new authority, or when a
 *  scope or a delegated governor's identity would be changed. */
export const AUTHORITY_REFUSED = "authority_refused" as const;

// The built-ins the scope check uses, captured at module load: a prototype
// patched later (`Set.prototype.has`, `String.prototype.startsWith`, …) changes
// no verdict.
const callOf = Function.prototype.call;
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const uncurry = <F extends (...args: any[]) => any>(fn: F) => callOf.bind(fn) as unknown as (self: unknown, ...args: Parameters<F>) => ReturnType<F>;
const SetCtor = Set;
const setHas = uncurry(Set.prototype.has) as (s: ReadonlySet<unknown>, v: unknown) => boolean;
const setAdd = uncurry(Set.prototype.add) as <T>(s: Set<T>, v: T) => Set<T>;
const setSize = uncurry(Object.getOwnPropertyDescriptor(Set.prototype, "size")!.get!) as (s: ReadonlySet<unknown>) => number;
const strStartsWith = uncurry(String.prototype.startsWith) as (s: string, p: string) => boolean;
const strSlice = uncurry(String.prototype.slice) as (s: string, a: number, b?: number) => string;
const strSplit = uncurry(String.prototype.split) as unknown as (s: string, sep: string) => string[];
const strIncludes = uncurry(String.prototype.includes) as (s: string, p: string) => boolean;
const strNormalize = uncurry(String.prototype.normalize) as (s: string, form: string) => string;
const regexTest = uncurry(RegExp.prototype.test) as (r: RegExp, s: string) => boolean;
const weakMapGet = uncurry(WeakMap.prototype.get) as <K extends object, V>(m: WeakMap<K, V>, k: K) => V | undefined;
const weakMapSet = uncurry(WeakMap.prototype.set) as <K extends object, V>(m: WeakMap<K, V>, k: K, v: V) => WeakMap<K, V>;
const weakSetHas = uncurry(WeakSet.prototype.has) as <K extends object>(m: WeakSet<K>, k: K) => boolean;
const weakSetAdd = uncurry(WeakSet.prototype.add) as <K extends object>(m: WeakSet<K>, k: K) => WeakSet<K>;

/** A copy of `values`, made with an indexed loop. */
function copyOf(values: readonly string[]): string[] {
  const out: string[] = [];
  for (let i = 0; i < values.length; i++) out[i] = values[i];
  return out;
}

/** A Set of `values`, built with an indexed loop. */
function setOf(values: readonly string[] | undefined): Set<string> {
  const out = new SetCtor<string>();
  if (!values) return out;
  for (let i = 0; i < values.length; i++) setAdd(out, values[i]);
  return out;
}

// ── the minted-scope registry ───────────────────────────────────────────────
//
// What a delegated governor may do is decided only from state this module
// wrote: a frozen record of every scope the SDK minted (a root from
// `Watchlight.scope`, a child from `attenuate`, a scope rebuilt by
// `scopeFromToken`), captured when it was minted. A scope built by hand is not
// in the registry, and nothing a caller sets on a scope object — or on its
// prototype — changes its record. The records never leave this module.

type ScopeRecord = {
  readonly agent: string;
  readonly allowedTools: readonly string[];
  readonly allowedResources: readonly string[];
  readonly allowedIntents: readonly string[];
  readonly expiresAt: number;
  readonly depth: number;
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly actorChain: readonly string[];
  readonly maxDelegationDepth: number;
  readonly parent: ScopeRecord | undefined;
};

/** Scope → its record, for every scope the SDK minted. */
const MINTED = new WeakMap<Scope, ScopeRecord>();
/** Every record invalidated by a call outside it. */
const INVALIDATED = new WeakSet<ScopeRecord>();
/** Scope → its expiry (epoch seconds); kept off the frozen scope object. */
const EXPIRY = new WeakMap<Scope, number>();

const restricted = (values: readonly string[]): boolean => values.length > 0 && !setHas(setOf(values), WILDCARD);

/** Whether `matcher` is a prefix matcher: one `*`, as its last character. */
function validPrefix(matcher: unknown): matcher is string {
  if (typeof matcher !== "string" || matcher.length < 2 || matcher[matcher.length - 1] !== WILDCARD) return false;
  for (let i = 0; i < matcher.length - 1; i++) if (matcher[i] === WILDCARD) return false;
  return true;
}

/** Whether the parent matcher `parent` admits everything the child matcher
 *  `child` admits: the two are equal, or `child` is an exact resource `parent`
 *  admits, or a prefix at or under `parent`'s prefix. */
function matcherWithin(parent: string, child: unknown): boolean {
  if (typeof child !== "string" || child.length === 0) return false;
  if (parent === child) return true;
  if (!validPrefix(parent)) return false;
  if (validPrefix(child)) {
    const pre = strSlice(parent, 0, -1);
    const inner = strSlice(child, 0, -1);
    if (!strStartsWith(inner, pre) || !resourceSafe(inner, false)) return false;
    // What the child adds to the parent's prefix must be a remainder the parent
    // admits, and must not end in a run of dots that a resource could complete
    // into `..` or `..;` (`docs/.*` is not within `docs/*`: `docs/../x` is
    // under it).
    const ext = strSlice(inner, pre.length);
    if (!remainderAdmitted(ext)) return false;
    const segs = strSplit(strNormalize(ext, "NFKC"), "/");
    const tail = segs[segs.length - 1];
    if (tail.length === 0) return true;
    for (let i = 0; i < tail.length; i++) if (tail[i] !== ".") return true;
    return false;
  }
  if (strIncludes(child, WILDCARD)) return false;
  return matcherAdmits(parent, child) === true;
}

/** @internal A child's resource matchers held against its parent's:
 *  `{ granted, refused }`. An unrestricted parent (no matchers, or `*`) grants
 *  the child's list as asked. An unrestricted child under a restricted parent
 *  inherits the parent's list. Otherwise each child matcher must be within some
 *  parent matcher; every one that is not is in `refused` — never dropped. */
export function resourcesWithin(
  parent: readonly string[],
  child: readonly string[]
): { granted: string[]; refused: string[] } {
  if (!restricted(parent)) return { granted: copyOf(child), refused: [] };
  if (!restricted(child)) return { granted: copyOf(parent), refused: [] };
  const refused: string[] = [];
  for (let i = 0; i < child.length; i++) {
    let within = false;
    for (let j = 0; !within && j < parent.length; j++) within = matcherWithin(parent[j], child[i]);
    if (!within) refused[refused.length] = child[i];
  }
  return { granted: copyOf(child), refused };
}

/** The parent matchers the engine is asked for, for a child granted `granted`
 *  (already within `parent`): the child's own list under an unrestricted
 *  parent, else, for each child matcher, the first parent matcher it is
 *  within, once each. */
function covering(parent: readonly string[], granted: readonly string[]): string[] {
  if (!restricted(parent)) return copyOf(granted);
  const out: string[] = [];
  const seen = new SetCtor<string>();
  for (let i = 0; i < granted.length; i++) {
    for (let j = 0; j < parent.length; j++) {
      if (matcherWithin(parent[j], granted[i])) {
        if (!setHas(seen, parent[j])) {
          setAdd(seen, parent[j]);
          out[out.length] = parent[j];
        }
        break;
      }
    }
  }
  return out;
}

/** What the engine granted a child, and the chain and expiry it is minted
 *  with: the only source of a child's record. */
type ChildLimits = {
  readonly allowedTools: readonly string[];
  readonly allowedResources: readonly string[];
  readonly allowedIntents: readonly string[];
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly depth: number;
  readonly expiresAt: number;
  readonly actorChain: readonly string[];
};

/** @internal What the governor checked before it built a root scope: the
 *  only source of a root's record. */
export type RootLimits = {
  readonly agent: string;
  readonly allowedTools: readonly string[];
  readonly allowedResources: readonly string[];
  readonly allowedIntents: readonly string[];
  readonly expiresAt: number;
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly maxDelegationDepth: number;
};

/** Record a ROOT `scope` the SDK just built, from `limits` only — never read
 *  back from the scope object. */
function mintRootRecord(scope: Scope, limits: RootLimits): void {
  weakMapSet(MINTED, scope, Object.freeze({
    agent: limits.agent,
    allowedTools: Object.freeze(copyOf(limits.allowedTools)),
    allowedResources: Object.freeze(copyOf(limits.allowedResources)),
    allowedIntents: Object.freeze(copyOf(limits.allowedIntents)),
    expiresAt: limits.expiresAt,
    depth: 0,
    maxDepth: limits.maxDepth,
    timeBudgetSeconds: limits.timeBudgetSeconds,
    actorChain: Object.freeze([limits.agent]),
    maxDelegationDepth: Math.min(limits.maxDelegationDepth, MAX_CHAIN_LENGTH),
    parent: undefined,
  }));
}

/** Record a child `scope` as minted under `parent`, from `limits` only — what
 *  the engine granted, computed from the parent's record — clamped to the
 *  parent's record: tools and intents are intersected with the parent's,
 *  resources must be within the parent's, the expiry and budgets are capped,
 *  the depth is the parent's plus one within the maximum, and the chain extends
 *  the parent's by at most one name. Returns whether it was minted: a child of
 *  a scope that is not minted, or one whose limits do not fit, is not. */
function mintChild(scope: Scope, parent: Scope, limits: ChildLimits): boolean {
  const parentRec = weakMapGet(MINTED, parent);
  if (parentRec === undefined) return false;
  const held = setOf(parentRec.allowedTools);
  const tools: string[] = [];
  for (let i = 0; i < limits.allowedTools.length; i++) {
    if (setHas(held, limits.allowedTools[i])) tools[tools.length] = limits.allowedTools[i];
  }
  let intents = copyOf(limits.allowedIntents);
  if (restricted(parentRec.allowedIntents)) {
    if (restricted(intents)) {
      const allowed = setOf(parentRec.allowedIntents);
      const kept: string[] = [];
      for (let i = 0; i < intents.length; i++) if (setHas(allowed, intents[i])) kept[kept.length] = intents[i];
      if (kept.length === 0) return false; // nothing in common: never "unrestricted"
      intents = kept;
    } else {
      intents = copyOf(parentRec.allowedIntents);
    }
  }
  const res = resourcesWithin(parentRec.allowedResources, limits.allowedResources);
  if (res.refused.length > 0) return false;
  const depth = parentRec.depth + 1;
  if (limits.depth !== depth || depth > parentRec.maxDelegationDepth) return false;
  const chain = copyOf(limits.actorChain);
  const pc = parentRec.actorChain;
  const extra = chain.length - pc.length;
  if (extra !== 0 && extra !== 1) return false;
  for (let i = 0; i < pc.length; i++) if (chain[i] !== pc[i]) return false;
  weakMapSet(MINTED, scope, Object.freeze({
    agent: parentRec.agent,
    allowedTools: Object.freeze(tools),
    allowedResources: Object.freeze(res.granted),
    allowedIntents: Object.freeze(intents),
    expiresAt: Math.min(limits.expiresAt, parentRec.expiresAt),
    depth,
    maxDepth: Math.min(limits.maxDepth, Math.max(0, parentRec.maxDepth - 1)),
    timeBudgetSeconds: Math.min(limits.timeBudgetSeconds, parentRec.timeBudgetSeconds),
    actorChain: Object.freeze(chain),
    maxDelegationDepth: parentRec.maxDelegationDepth,
    parent: parentRec,
  }));
  return true;
}

/** A minted scope's limits in the shape the attenuation check reads a parent —
 *  read from its record, never from the scope object. */
type RecordLimits = ScopeDims & {
  readonly agent: string;
  readonly expiresAt: number;
  readonly actorChain: readonly string[];
};

function limitsOf(rec: ScopeRecord): RecordLimits {
  return {
    agent: rec.agent,
    allowedTools: copyOf(rec.allowedTools),
    allowedResources: copyOf(rec.allowedResources),
    allowedIntents: copyOf(rec.allowedIntents),
    maxDepth: rec.maxDepth,
    timeBudgetSeconds: rec.timeBudgetSeconds,
    depth: rec.depth,
    maxDelegationDepth: rec.maxDelegationDepth,
    expiresAt: rec.expiresAt,
    actorChain: rec.actorChain,
  };
}

function availableAt(lim: { expiresAt: number; timeBudgetSeconds: number }, now: number): number {
  const left = Math.floor(lim.expiresAt - now);
  return Math.max(0, Math.min(lim.timeBudgetSeconds, left));
}

/** A minted level's granted dimensions, as a token claim. */
function stepClaimOf(rec: ScopeRecord): ScopeStepClaim {
  return {
    tools: copyOf(rec.allowedTools),
    resources: copyOf(rec.allowedResources),
    intents: copyOf(rec.allowedIntents),
    time_budget_seconds: rec.timeBudgetSeconds,
  };
}

/** @internal Record a ROOT scope the SDK just made ({@link Watchlight.scope}).
 *  A root is authority only for a governor that holds it; it is in no
 *  delegate's lineage. */
export function mintRoot(scope: Scope, limits: RootLimits): void {
  if (weakMapGet(MINTED, scope) === undefined) mintRootRecord(scope, limits);
}

/** @internal A copy of the limits the SDK recorded when it minted `scope`
 *  (no parent link); `undefined` for a scope it did not mint. */
export function mintedLimits(scope: Scope): Omit<ScopeRecord, "parent"> | undefined {
  const rec = weakMapGet(MINTED, scope);
  if (rec === undefined) return undefined;
  return {
    agent: rec.agent,
    allowedTools: copyOf(rec.allowedTools),
    allowedResources: copyOf(rec.allowedResources),
    allowedIntents: copyOf(rec.allowedIntents),
    expiresAt: rec.expiresAt,
    depth: rec.depth,
    maxDepth: rec.maxDepth,
    timeBudgetSeconds: rec.timeBudgetSeconds,
    actorChain: copyOf(rec.actorChain),
    maxDelegationDepth: rec.maxDelegationDepth,
  };
}

/** @internal Whether the SDK minted `scope`. */
export function isMinted(scope: unknown): boolean {
  return typeof scope === "object" && scope !== null && weakMapGet(MINTED, scope as Scope) !== undefined;
}

/** @internal Whether `scope` is `ancestor` or was minted under it — walking the
 *  registry's own parent links only. Bounded (fail closed: foreign). */
export function scopeInLineage(scope: Scope, ancestor: Scope): boolean {
  const rec = weakMapGet(MINTED, scope);
  const anc = weakMapGet(MINTED, ancestor);
  if (rec === undefined || anc === undefined) return false;
  let r: ScopeRecord | undefined = rec;
  for (let i = 0; i <= rec.maxDelegationDepth; i++) {
    if (r === undefined) return false;
    if (r === anc) return true;
    r = r.parent;
  }
  return false;
}

/** @internal Whether `scope`'s record, or any record above it, is invalidated.
 *  A scope that is not minted has nothing recorded against it. Bounded: a
 *  lineage longer than its limit is treated as invalidated (fail closed). */
export function scopeLineageInvalidated(scope: Scope): boolean {
  const rec = weakMapGet(MINTED, scope);
  if (rec === undefined) return false;
  let r: ScopeRecord | undefined = rec;
  for (let i = 0; i <= rec.maxDelegationDepth; i++) {
    if (r === undefined) return false;
    if (weakSetHas(INVALIDATED, r)) return true;
    r = r.parent;
  }
  return r !== undefined;
}

/** @internal Invalidate `scope`'s record (a call outside it). */
export function invalidateScope(scope: Scope): void {
  const rec = weakMapGet(MINTED, scope);
  if (rec !== undefined) weakSetAdd(INVALIDATED, rec);
}

/** @internal The membership of one call in a minted scope's RECORD — never the
 *  scope object's fields. `also` names more tools the call must hold; the
 *  first one the record does not hold is the one checked. `undefined` when
 *  the scope is not minted. */
export function mintedMembership(
  scope: Scope,
  tool: string | undefined,
  also: readonly string[],
  resource: string | undefined,
  intent: string | undefined,
  now: number
): ScopeMembership | undefined {
  const rec = weakMapGet(MINTED, scope);
  if (rec === undefined) return undefined;
  if (tool !== undefined) {
    const held = setOf(rec.allowedTools);
    if (setHas(held, tool)) {
      for (let i = 0; i < also.length; i++) {
        if (!setHas(held, also[i])) { tool = also[i]; break; }
      }
    }
  }
  return scopeMembership(rec, tool, resource, intent, now);
}

/** @internal The actor chain recorded when `scope` was minted. */
export function mintedChain(scope: Scope): readonly string[] | undefined {
  return weakMapGet(MINTED, scope)?.actorChain;
}

/** A scope's public fields: read-only once it is made. */
const SCOPE_FIELDS = [
  "agent", "allowedTools", "allowedResources", "allowedIntents", "maxDepth", "timeBudgetSeconds",
  "depth", "nodeId", "parentId", "actorChain", "maxDelegationDepth", "issuedAt",
] as const;

/** @internal Make `names` on `obj` read-only: each keeps its value (an array is
 *  frozen) and a write calls `refuse`, which records and throws. */
export function sealFields(obj: object, names: readonly string[], refuse: (name: string) => never): void {
  for (const name of names) {
    const raw = (obj as Record<string, unknown>)[name];
    const value = Array.isArray(raw) ? Object.freeze(raw) : raw;
    Object.defineProperty(obj, name, {
      get: () => value,
      set: () => refuse(name),
      enumerable: true,
      configurable: false,
    });
  }
}

/** Constant reason on a refused attenuation, token or preview under an
 *  invalidated scope: the reason code itself. */
const INVALIDATED_REASON = "delegation_invalidated" as const;

/** Whether one resource `matcher` admits `resource`; `undefined` when the matcher
 *  has a form this lane cannot evaluate.
 *
 *  The forms are the engine's: a matcher is an opaque string, compared exactly
 *  and case-sensitively (`docs/a` does not admit `Docs/a`). One form widens
 *  that: a single `*` as the LAST character is a prefix
 *  (`docs/*` admits `docs/a` and `docs/a/b`). Matchers and resources are never
 *  decoded or canonicalised — a tool that reads a path canonicalises it itself
 *  — but a prefix refuses a remainder that could name a way out of it: one
 *  after NFKC normalisation, holding a `%` or a `\`, or a `/` segment that
 *  is `..` or starts `..;` (`docs/../x` is not under `docs/*`). Any other `*` (`a*b`,
 *  `docs/**`, `*\/x`), an empty matcher, a non-string or a matcher holding a
 *  lone surrogate cannot be evaluated. */
function matcherAdmits(matcher: unknown, resource: string): boolean | undefined {
  if (typeof matcher !== "string" || matcher.length === 0) return undefined;
  if (regexTest(LONE_SURROGATE, matcher)) return undefined;
  let stars = 0;
  for (let i = 0; i < matcher.length; i++) if (matcher[i] === WILDCARD) stars++;
  // Exact: the same string, and one that climbs nowhere (`%` and `\` stay
  // opaque characters of the name).
  if (stars === 0) return resource === matcher && resourceSafe(resource, true);
  if (stars > 1 || matcher[matcher.length - 1] !== WILDCARD || matcher.length === 1) return undefined;
  const prefix = strSlice(matcher, 0, -1);
  if (!strStartsWith(resource, prefix)) return false;
  // The whole resource first, then the part past the prefix.
  if (!resourceSafe(resource, false)) return false;
  return remainderAdmitted(strSlice(resource, prefix.length));
}

/** Whether a WHOLE resource names no way out of where it points. A control
 *  character (C0, DEL, C1, NUL) or a lone surrogate is refused; then, after
 *  NFKC normalisation, a control character, or a segment that is `..` or
 *  starts `..;` anywhere in it. Segments are split on `/` and `\`. `opaque`
 *  (an exact matcher's resource) leaves `%` and `\` as characters of the name;
 *  otherwise either one is refused too. */
function resourceSafe(resource: string, opaque: boolean): boolean {
  if (regexTest(CONTROL, resource) || regexTest(LONE_SURROGATE, resource)) return false;
  const r = strNormalize(resource, "NFKC");
  if (regexTest(CONTROL, r)) return false;
  if (!opaque && (strIncludes(r, "%") || strIncludes(r, "\\"))) return false;
  const parts = strSplit(r, "/");
  for (let i = 0; i < parts.length; i++) {
    const sub = strSplit(parts[i], "\\");
    for (let j = 0; j < sub.length; j++) {
      if (sub[j] === ".." || strStartsWith(sub[j], "..;")) return false;
    }
  }
  return true;
}

/** A UTF-16 code unit of a surrogate pair standing alone. */
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/** A control character (C0, DEL, C1 — NUL included). */
const CONTROL = /[\u0000-\u001F\u007F-\u009F]/;

/** Whether a prefix match's remainder names no way out of the prefix. A control
 *  character (C0, DEL, C1, NUL) or a lone surrogate is refused. The whole
 *  remainder is then NFKC-normalised (a fullwidth `／` or `＼` is a `/` or
 *  `\`); then any `%` (an encoding, at any depth), `\` or control character is
 *  refused, and so is a `..` segment or one starting `..;`. */
function remainderAdmitted(remainder: string): boolean {
  if (regexTest(CONTROL, remainder) || regexTest(LONE_SURROGATE, remainder)) return false;
  const r = strNormalize(remainder, "NFKC");
  if (strIncludes(r, "%") || strIncludes(r, "\\") || regexTest(CONTROL, r)) return false;
  const segments = strSplit(r, "/");
  for (let i = 0; i < segments.length; i++) {
    if (segments[i] === ".." || strStartsWith(segments[i], "..;")) return false;
  }
  return true;
}

/**
 * Whether one call is inside `scope` at the epoch second `now`. Pure: it reads
 * the scope's tools, resources, intents and `expiresAt` and changes nothing.
 *
 * - **tool**: must be in `allowedTools`. An empty list holds no tools.
 * - **resource**: an empty list, or one holding `*`, is unrestricted. Otherwise
 *   a matcher must admit it. One matcher this lane cannot evaluate makes the
 *   scope admit NO resource, even when another matcher in the list would. `resource` `null`/`undefined` leaves the
 *   dimension unchecked (the caller has not resolved it yet).
 * - **intent**: an empty list, or one holding `*`, is unrestricted. Otherwise
 *   the intent must be in the list; no intent at all is `intent_required`.
 * - **time**: `now >= scope.expiresAt` is spent.
 *
 * A tool, resource or intent outside the scope is `scope_violation` (with
 * `TimeBudget` too when the scope is also spent); a spent scope alone is
 * `time_budget_exceeded`; a missing intent alone is `intent_required`.
 * `violations` holds dimension names only.
 */
export function scopeMembership(
  scope: {
    readonly allowedTools: readonly string[];
    readonly allowedResources: readonly string[];
    readonly allowedIntents: readonly string[];
    readonly expiresAt: number;
  },
  tool: string | null | undefined,
  resource: string | null | undefined,
  intent: string | null | undefined,
  now: number
): ScopeMembership {
  // Built-ins are the ones captured at module load (see `uncurry`), and every
  // walk is an indexed loop: a patched prototype cannot change a verdict.
  const failed = new SetCtor<ScopeDimension>();
  const tools = setOf(scope.allowedTools);
  if (typeof tool !== "string" || !setHas(tools, tool)) setAdd(failed, "AllowedTools");
  if (resource !== null && resource !== undefined) {
    const matchers = scope.allowedResources ?? [];
    if (matchers.length > 0 && !setHas(setOf(matchers), WILDCARD)) {
      let admitted = false;
      let unevaluable = false;
      for (let i = 0; i < matchers.length; i++) {
        const verdict = matcherAdmits(matchers[i], resource);
        if (verdict === undefined) unevaluable = true;
        else if (verdict) admitted = true;
      }
      if (unevaluable || !admitted) setAdd(failed, "AllowedResources");
    }
  }
  let intentMissing = false;
  const intents = setOf(scope.allowedIntents);
  if (setSize(intents) > 0 && !setHas(intents, WILDCARD)) {
    if (typeof intent !== "string" || intent.length === 0) intentMissing = true;
    else if (!setHas(intents, intent)) setAdd(failed, "AllowedIntents");
  }
  const expired = now >= scope.expiresAt;
  if (setSize(failed) > 0) {
    if (expired) setAdd(failed, "TimeBudget");
    const violations: ScopeDimension[] = [];
    for (let i = 0; i < DIMENSIONS.length; i++) if (setHas(failed, DIMENSIONS[i])) violations[violations.length] = DIMENSIONS[i];
    return { allowed: false, reasonCode: "scope_violation", violations };
  }
  if (expired) return { allowed: false, reasonCode: "time_budget_exceeded", violations: ["TimeBudget"] };
  if (intentMissing) return { allowed: false, reasonCode: "intent_required", violations: ["AllowedIntents"] };
  return { allowed: true };
}

/** An attenuation record's `resource`: the sub-agent the scope is for, when one
 *  is named, else the depth. */
const scopeLabel = (depth: number, agent?: string): string =>
  agent ? `scope for ${agent}` : `sub-agent depth ${depth}`;

/** The dimensions an attenuation is checked against — a {@link Scope}'s or a
 *  {@link ScopePreview}'s. */
interface ScopeDims {
  readonly allowedTools: readonly string[];
  readonly allowedResources: readonly string[];
  readonly allowedIntents: readonly string[];
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly depth: number;
  readonly maxDelegationDepth: number;
}

type AttenuationOutcome =
  | { kind: "depth"; requestedTools: string[]; childDepth: number }
  | { kind: "deny"; requestedTools: string[]; childDepth: number; violations: string[]; reason: string }
  | {
      kind: "allow";
      childDepth: number;
      grant: {
        allowedTools: string[];
        allowedResources: string[];
        allowedIntents: string[];
        maxDepth: number;
        timeBudgetSeconds: number;
        depth: number;
      };
    };

/** Run the engine's strict-subset check for a child of `p`. Creates and records
 *  nothing: the one decision both {@link Scope.attenuate} and the previews act
 *  on, so the two cannot disagree.
 *
 *  `available` is the whole seconds the parent can still give (see
 *  {@link Scope.remainingSeconds}). A budget the child NAMES is granted exactly
 *  or refused, never shortened: one above `available` is refused with a
 *  `TimeBudget` violation. A budget the child omits inherits `available`. A
 *  parent with no whole second left grants nothing. */
/** Constant reason for a child resource matcher outside every parent matcher. */
const RESOURCES_NOT_WITHIN = "a requested resource is not within the parent scope's resources";
/** Constant reason for an engine grant that does not fit the parent's record. */
const GRANT_NOT_WITHIN = "the granted scope is not within the parent scope's record";

function attenuationOutcome(
  engine: Engine,
  p: ScopeDims,
  opts: AttenuateOptions,
  available: number
): AttenuationOutcome {
  const childDepth = p.depth + 1;
  const requestedTools = opts.tools !== undefined ? norm(opts.tools) : [...p.allowedTools];

  // maxDelegationDepth — a governance control, checked before the engine.
  if (childDepth > p.maxDelegationDepth) return { kind: "depth", requestedTools, childDepth };

  // `undefined` and `null` both mean "absent": the child inherits, as Python's
  // `None` does.
  const named: unknown = opts.timeBudgetSeconds ?? undefined;
  // A named budget must be a whole number of seconds in range. Anything else (0,
  // a negative, a boolean, a fraction, NaN, Infinity, a string, a BigInt, a
  // value past the engine's range) is refused here with a fixed reason — never
  // handed to the engine, and recorded like any other refused attenuation.
  if (named !== undefined && !isValidBudget(named)) {
    return { kind: "deny", requestedTools, childDepth, violations: ["TimeBudget"], reason: INVALID_BUDGET };
  }

  // A parent with no whole second left can give no time, named or inherited.
  if (available <= 0) {
    return { kind: "deny", requestedTools, childDepth, violations: ["TimeBudget"], reason: budgetRefusal(0) };
  }

  // A named budget larger than the parent can give — more than it has left, or
  // more than its own budget — is refused before the engine, with a reason that
  // states the seconds available.
  if (named !== undefined && named > available) {
    return { kind: "deny", requestedTools, childDepth, violations: ["TimeBudget"], reason: budgetRefusal(available) };
  }

  const parent: GrantedScope = {
    allowed_tools: [...p.allowedTools],
    allowed_resources: p.allowedResources.map((matcher) => ({ matcher })),
    allowed_intents: [...p.allowedIntents],
    max_depth: p.maxDepth,
    time_budget_seconds: p.timeBudgetSeconds,
    depth: p.depth,
  };
  // Resources are held against the parent's matchers here: each one the child
  // names must be within one of them (a narrower prefix is), or it is refused —
  // never dropped. The engine is asked for the parent matchers that cover the
  // child's, and the child is granted its own.
  const wanted = opts.resources !== undefined ? norm(opts.resources) : copyOf(p.allowedResources);
  const within = resourcesWithin(p.allowedResources, wanted);
  if (within.refused.length > 0) {
    return { kind: "deny", requestedTools, childDepth, violations: ["AllowedResources"], reason: RESOURCES_NOT_WITHIN };
  }
  const request: RequestedScope = {
    allowed_tools: requestedTools,
    allowed_resources: covering(p.allowedResources, within.granted).map((matcher) => ({ matcher })),
    allowed_intents: opts.intents !== undefined ? norm(opts.intents) : [...p.allowedIntents],
    max_depth: Math.max(0, p.maxDepth - 1),
    // An absent budget inherits what the parent has left; a named one is passed
    // as given (already checked), and the engine checks it again.
    time_budget_seconds: named !== undefined ? named : available,
  };

  const resp = engine.attenuateScope(parent, request);
  if (resp.decision !== "Allow") {
    const violations = "violations" in resp ? resp.violations : [];
    // The engine's own depth budget is spent — the same deny.
    if (violations.includes("MaxDepth") && p.maxDepth <= 0) return { kind: "depth", requestedTools, childDepth };
    const reason =
      ("reason" in resp && resp.reason) || "requested scope is not a strict subset of the parent";
    return { kind: "deny", requestedTools, childDepth, violations, reason };
  }

  // The engine returns the CLAMPED grant — never the child's raw request.
  const granted = resp.granted_scope;
  const grantedBudget = granted.time_budget_seconds ?? request.time_budget_seconds;
  // The engine compares a budget with the parent's GRANTED budget only. A named
  // budget must also fit in the time the parent has left: it is refused, never
  // shortened, so a child never starts work sized for time it does not have. A
  // named budget's grant must be exactly what was named, and no grant may
  // exceed what the parent has left.
  const namedChanged = named !== undefined && grantedBudget !== named;
  if (namedChanged || grantedBudget > available) {
    return { kind: "deny", requestedTools, childDepth, violations: ["TimeBudget"], reason: budgetRefusal(available) };
  }
  return {
    kind: "allow",
    childDepth,
    grant: {
      allowedTools: granted.allowed_tools ?? request.allowed_tools,
      // The engine checked the covering matchers; the child is granted the
      // ones it named, each within them.
      allowedResources: within.granted,
      allowedIntents: granted.allowed_intents ?? request.allowed_intents,
      maxDepth: granted.max_depth ?? request.max_depth,
      timeBudgetSeconds: grantedBudget,
      depth: granted.depth ?? childDepth,
    },
  };
}

export interface AttenuateOptions {
  tools?: readonly string[];
  resources?: readonly string[];
  intents?: readonly string[];
  /** Whole seconds from 1 to 2**32 - 1, granted exactly or refused. Omit it
   *  (or pass `null`) to inherit the parent's {@link Scope.remainingSeconds}. */
  timeBudgetSeconds?: number | null;
  /** The sub-agent this scope is spawned FOR. Appends that name to the child's
   *  {@link Scope.actorChain}, which is what a delegated governor
   *  ({@link Watchlight.delegate}) records and what a policy reads as
   *  `context.actor_chain`. Omit it to narrow authority without naming a new
   *  actor: the child then inherits the parent's chain unchanged. */
  agent?: string;
}

interface ScopeInit {
  engine: Engine;
  /** The governor's audit trail (file + optional sink) — shared by every scope
   *  in the tree, so attenuations report through the same `auditSink`.
   *  Preferred; when omitted a file-only trail is built from `auditPath`. */
  audit?: AuditTrail;
  /** File-only fallback for callers that construct a Scope directly. */
  auditPath?: string;
  agent: string;
  allowedTools: string[];
  allowedResources: string[];
  allowedIntents: string[];
  maxDepth: number;
  timeBudgetSeconds: number;
  depth: number;
  parentId?: string;
  /** The scope this one was attenuated from (undefined for a root). Lets
   *  {@link Scope.toToken} serialise the full chain for engine replay. */
  parent?: Scope;
  /** Signing secrets for {@link Scope.toToken}, newest first; inherited by
   *  children. The first entry signs, every entry verifies. Unset ⇒ minting
   *  fails closed. Never logged or written. */
  signingSecrets?: Uint8Array[];
  /** Epoch seconds this scope came into force (defaults to now). */
  issuedAt?: number;
  /** The ordered actor chain, root first, that a call made through this scope
   *  carries. Defaults to `[agent]` for a root. */
  actorChain?: readonly string[];
  /** The deepest any scope in this tree may be (the root is depth 0). Set on the
   *  root from the governor's `maxDelegationDepth`; children inherit it.
   *  Defaults to `depth + maxDepth`. */
  maxDelegationDepth?: number;
}

/** Options for {@link Scope.toToken}. */
export interface ScopeTokenOptions {
  /** Token lifetime in seconds. Defaults to — and is always capped at — the
   *  scope's remaining lifetime ({@link Scope.expiresAt}). */
  ttlSeconds?: number;
}

/** A capability scope that can spawn strictly-narrower child scopes. Create the
 *  root with {@link Watchlight.scope}; call {@link attenuate} to derive a
 *  sub-agent scope. `attenuate` is synchronous (the engine validator is sync). */
export class Scope {
  readonly agent: string;
  readonly allowedTools: string[];
  readonly allowedResources: string[];
  readonly allowedIntents: string[];
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly depth: number;
  readonly nodeId: string;
  readonly parentId?: string;
  /** The ordered delegation chain a call made through this scope acts under,
   *  root first — `["flight-booker", "seat-picker"]` for a seat-picker spawned
   *  by a flight-booker. The last entry is the acting (leaf) agent. A root
   *  scope's chain is just the governor's agent; each {@link attenuate} that
   *  names an `agent` appends one entry, so the chain is at most
   *  `maxDelegationDepth + 1` long. */
  readonly actorChain: readonly string[];
  /** The deepest any scope in this tree may be (the root is depth 0) — the
   *  governor's `maxDelegationDepth`, or lower when the root scope set one. */
  readonly maxDelegationDepth: number;
  /** Epoch seconds this scope came into force. */
  readonly issuedAt: number;
  private readonly _parent?: Scope;
  private readonly _signingSecrets?: Uint8Array[];
  private readonly _engine: Engine;
  private readonly _audit: AuditTrail;

  constructor(init: ScopeInit) {
    this._engine = init.engine;
    this._audit =
      init.audit ?? new AuditTrail(init.auditPath ?? path.join(".watchlight", "audit.jsonl"));
    this.agent = init.agent;
    this.allowedTools = norm(init.allowedTools);
    this.allowedResources = norm(init.allowedResources);
    this.allowedIntents = norm(init.allowedIntents);
    this.maxDepth = init.maxDepth;
    this.timeBudgetSeconds = init.timeBudgetSeconds;
    this.depth = init.depth;
    // Never past the structural bound, however the scope was constructed.
    this.maxDelegationDepth = Math.min(init.maxDelegationDepth ?? init.depth + init.maxDepth, MAX_CHAIN_LENGTH);
    this.nodeId = nodeId();
    this.parentId = init.parentId;
    this.actorChain = Object.freeze([...(init.actorChain ?? [init.agent])]);
    this._parent = init.parent;
    this._signingSecrets = init.signingSecrets;
    this.issuedAt = init.issuedAt ?? nowSeconds();
    // An invariant, not a clamp: attenuate() grants a child no more than the
    // whole seconds its parent has left, so a child's expiry is never past its
    // parent's. Kept so a scope can never outlive its parent however it was
    // constructed. Held off the object, so the object can be frozen.
    let expiresAt = this.issuedAt + this.timeBudgetSeconds;
    if (init.parent) expiresAt = Math.min(expiresAt, init.parent.expiresAt);
    weakMapSet(EXPIRY, this, expiresAt);
    // Sealed from here on: a scope is authority, and a public field set after
    // construction is refused and recorded. Frozen, so no field can be added or
    // redefined and its prototype cannot be swapped.
    sealFields(this, SCOPE_FIELDS, () => this._refuseChange());
    Object.freeze(this);
  }

  /** @internal Whether a call through a delegated governor acting under this
   *  scope fell outside it. Every later call under this scope, or under any
   *  scope attenuated from it, is refused, and it attenuates nothing further.
   *  Process-local: a scope rebuilt with `scopeFromToken` does not carry it.
   *  Read only: the state lives in the registry. */
  get _invalidated(): boolean {
    const rec = weakMapGet(MINTED, this);
    return rec !== undefined && weakSetHas(INVALIDATED, rec);
  }

  private get _expiresAt(): number {
    return weakMapGet(EXPIRY, this) as number;
  }

  /** A scope never changes once made: record a value-free `Deny` (reason
   *  `authority_refused`), then throw `TypeError`. */
  private _refuseChange(message = "a scope cannot be changed; attenuate() it to narrow it"): never {
    this._record({
      nodeId: nodeId(),
      parentId: this.nodeId,
      tools: this.allowedTools,
      resource: scopeLabel(this.depth, undefined),
      decision: "Deny",
      depth: this.depth,
      reason: AUTHORITY_REFUSED,
      actorChain: this.actorChain.length > 1 ? this.actorChain : undefined,
    });
    throw new TypeError(message);
  }

  /** Epoch seconds after which this scope is spent: `issuedAt + timeBudgetSeconds`,
   *  never past the parent's expiry (and, for a scope rebuilt from a token,
   *  never past the token's `exp`). */
  get expiresAt(): number {
    return this._expiresAt;
  }

  /** The whole seconds this scope can still give a child: the time left before
   *  {@link expiresAt} on the wall clock, rounded down, and never more than
   *  {@link timeBudgetSeconds}. `0` once less than one second is left. With 2.9
   *  seconds left, 2 are available.
   *
   *  This is what a child that names no `timeBudgetSeconds` inherits, and the
   *  most a child may name: a larger named budget is refused, never shortened. */
  remainingSeconds(): number {
    return this._availableAt(Date.now() / 1000);
  }

  private _availableAt(now: number): number {
    const left = Math.floor(this._expiresAt - now);
    return Math.max(0, Math.min(this.timeBudgetSeconds, left));
  }

  /** @internal Lower this scope's expiry (never raise it). Used when a scope is
   *  rebuilt from a token so it cannot outlive the token. */
  _bindExpiry(exp: number): void {
    const lowered = Math.min(this._expiresAt, exp);
    weakMapSet(EXPIRY, this, lowered);
    const rec = weakMapGet(MINTED, this);
    if (rec !== undefined && lowered < rec.expiresAt) {
      weakMapSet(MINTED, this, Object.freeze({ ...rec, expiresAt: lowered }));
    }
  }

  /** @internal Whether this scope's record, or any above it, is invalidated. */
  _lineageInvalidated(): boolean {
    return scopeLineageInvalidated(this);
  }

  /** True once this scope is past {@link expiresAt}. */
  get expired(): boolean {
    return nowSeconds() >= this._expiresAt;
  }

  /**
   * Fail closed on a spent scope: throws {@link ScopeTokenError} (`expired`) once
   * the scope is past {@link expiresAt}. Called by {@link attenuate} and
   * {@link toToken}; call it yourself before acting under a scope you hold
   * across time (e.g. a scope rebuilt from a token in a long-running worker).
   */
  assertActive(): void {
    if (this.expired) throw new ScopeTokenError("expired", EXPIRED_SCOPE);
  }

  /**
   * Serialise this scope for another process: an HMAC-signed token carrying the
   * root grant and the engine-granted scope at every level down to this one.
   * The receiving `Watchlight.scopeFromToken()` verifies the signature and time
   * window, then re-runs the engine's strict-subset attenuation level by level
   * — the token is integrity across processes sharing the secret, never
   * authority. Fails closed with {@link ScopeTokenError} when no `signingSecret`
   * was configured or the scope has no remaining lifetime. The token never
   * carries argument values, audit paths, or the secret.
   *
   * A scope that was invalidated by a call outside it, or one attenuated from
   * such a scope, mints no token: it throws {@link AttenuationDenied}
   * (`delegation_invalidated`) and records the refusal, exactly as
   * {@link attenuate} does. Invalidation is local to the process; keep
   * `ttlSeconds` short for scopes handed to other processes.
   */
  toToken(opts: ScopeTokenOptions = {}): string {
    // The FIRST configured secret signs; the rest exist so a token signed under
    // a previous one still verifies while it is listed.
    const secret = signingSecret(this._signingSecrets);
    this.assertActive();
    // A scope the SDK did not mint is not authority: it mints no token.
    const rec = weakMapGet(MINTED, this);
    if (rec === undefined) this._refuseChange("toToken: a scope the SDK did not mint mints no token");
    if (this._lineageInvalidated()) this._denyInvalidated(copyOf(rec.allowedTools), undefined);
    const now = nowSeconds();
    if (now >= rec.expiresAt) throw new ScopeTokenError("expired", EXPIRED_SCOPE);
    const remaining = rec.expiresAt - now;
    const ttl = opts.ttlSeconds === undefined ? remaining : opts.ttlSeconds;
    if (!Number.isSafeInteger(ttl) || ttl <= 0) {
      throw new ScopeTokenError("lifetime", "ttlSeconds must be a positive integer");
    }
    const exp = Math.min(now + ttl, rec.expiresAt);

    // Walk the minted records to the root, collecting each level's GRANTED
    // dimensions — never the scope objects' fields.
    const levels: ScopeRecord[] = [];
    for (let r: ScopeRecord | undefined = rec; r !== undefined; r = r.parent) levels.unshift(r);
    const root: ScopeRootClaim = { ...stepClaimOf(levels[0]), max_depth: levels[0].maxDepth };
    const chain: ScopeStepClaim[] = [];
    for (let i = 1; i < levels.length; i++) chain[chain.length] = stepClaimOf(levels[i]);
    if (chain.length !== rec.depth) {
      throw new ScopeTokenError("mismatch", "scope lineage does not match its depth");
    }
    const claims: ScopeTokenClaims = { agent: rec.agent, root, chain, depth: rec.depth, iat: now, exp };
    return signScopeToken(claims, secret);
  }

  /**
   * Derive a sub-agent scope — a strict subset of this one. Any dimension you
   * omit inherits the parent's (and the engine clamps it regardless). Throws
   * {@link AttenuationDenied} if the request exceeds the parent — or
   * {@link DelegationDepthExceeded}, a subclass, when the child would be deeper
   * than {@link maxDelegationDepth}. A scope that was invalidated by a call
   * outside it (see `Watchlight.delegate`), or one attenuated from such a scope,
   * throws {@link AttenuationDenied} too.
   *
   * `timeBudgetSeconds` is granted exactly or refused, never shortened. Omit it
   * to inherit this scope's {@link remainingSeconds}. A named budget larger
   * than {@link remainingSeconds} (or than this scope's own budget) throws
   * {@link AttenuationDenied} with a `TimeBudget` violation whose reason states
   * the seconds available. A spent scope throws {@link ScopeTokenError}
   * (`expired`), and one with less than a second left grants nothing either.
   */
  attenuate(opts: AttenuateOptions = {}): Scope {
    return this._attenuateAt(opts, undefined);
  }

  /** @internal {@link attenuate} at the wall-clock instant `now` (epoch
   *  seconds; `undefined`: the current time). Only a token replay pins it, so
   *  every level of the chain is checked at the one instant the replayed root
   *  was issued. */
  _attenuateAt(opts: AttenuateOptions, now: number | undefined): Scope {
    this.assertActive(); // a spent scope grants nothing further (fail-closed)
    const at = now ?? Date.now() / 1000;
    // The parent's limits: its minted record, never the object's fields.
    const rec = weakMapGet(MINTED, this);
    const lim: RecordLimits =
      rec !== undefined
        ? limitsOf(rec)
        : { ...this, agent: this.agent, expiresAt: this.expiresAt, actorChain: this.actorChain, maxDepth: this.maxDepth };
    if (rec !== undefined && Math.floor(at) >= lim.expiresAt) throw new ScopeTokenError("expired", EXPIRED_SCOPE);
    // Bounded before the engine and before any record: the requested tools, the
    // sub-agent's name and the chain it extends are all written down.
    opts = checkRequest(opts, lim.actorChain, "attenuate()");
    // A named sub-agent's records carry the chain it would act under.
    const named = opts.agent ? [...lim.actorChain, opts.agent] : undefined;
    // A scope invalidated by a call outside it, or one under an invalidated
    // ancestor, grants nothing further.
    if (this._lineageInvalidated()) {
      this._denyInvalidated(opts.tools ? [...opts.tools] : copyOf(lim.allowedTools), opts.agent);
    }
    const out = attenuationOutcome(this._engine, lim, opts, availableAt(lim, at));
    // A hop past maxDelegationDepth is a deny: the child is never created.
    if (out.kind === "depth") return this._denyDepth(out.requestedTools, out.childDepth, opts.agent);
    if (out.kind === "deny") {
      this._record({
        nodeId: nodeId(),
        parentId: this.nodeId,
        tools: out.requestedTools,
        resource: scopeLabel(out.childDepth, opts.agent),
        decision: "Deny",
        depth: out.childDepth,
        reason: out.reason,
        actorChain: named,
      });
      throw new AttenuationDenied(out.violations, out.reason);
    }

    const g = out.grant;
    const chain = named ?? copyOf(lim.actorChain);
    const child = new Scope({
      engine: this._engine,
      audit: this._audit,
      agent: lim.agent,
      allowedTools: g.allowedTools,
      allowedResources: g.allowedResources,
      allowedIntents: g.allowedIntents,
      maxDepth: g.maxDepth,
      timeBudgetSeconds: g.timeBudgetSeconds,
      depth: g.depth,
      maxDelegationDepth: lim.maxDelegationDepth,
      parentId: this.nodeId,
      parent: this,
      signingSecrets: this._signingSecrets,
      // Issued at the instant its budget was checked against the parent.
      issuedAt: Math.floor(at),
      // Naming the sub-agent this scope is spawned for extends the delegation
      // chain; narrowing without a name leaves the acting identity unchanged.
      actorChain: chain,
    });
    const limits: ChildLimits = {
      ...g,
      expiresAt: Math.min(Math.floor(at) + g.timeBudgetSeconds, lim.expiresAt),
      actorChain: chain,
    };
    if (rec !== undefined && !mintChild(child, this, limits)) {
      // The engine's grant does not fit the parent's record: refused and
      // recorded, never minted.
      this._record({
        nodeId: nodeId(),
        parentId: this.nodeId,
        tools: g.allowedTools,
        resource: scopeLabel(out.childDepth, opts.agent),
        decision: "Deny",
        depth: out.childDepth,
        reason: GRANT_NOT_WITHIN,
        actorChain: named,
      });
      throw new AttenuationDenied([], GRANT_NOT_WITHIN);
    }
    this._record({
      nodeId: child.nodeId,
      parentId: this.nodeId,
      tools: child.allowedTools,
      resource: scopeLabel(child.depth, opts.agent),
      decision: "Allow",
      depth: child.depth,
      actorChain: named,
    });
    return child;
  }

  /**
   * What {@link attenuate} would grant, without granting it or recording
   * anything — for showing a sub-agent's effective authority. Runs the same
   * engine check and returns a {@link ScopePreview}: the engine's grant, or the
   * violations and reason it would be refused with. A preview is data, never a
   * scope: it cannot authorize, delegate, or mint a token. Under an invalidated
   * lineage it reports the refusal {@link attenuate} would throw (`reasonCode`
   * `delegation_invalidated`), still recording nothing.
   */
  previewAttenuate(opts: AttenuateOptions = {}): ScopePreview {
    this.assertActive();
    opts = checkRequest(opts, this.actorChain, "previewAttenuate()");
    if (this._lineageInvalidated()) {
      return new ScopePreview({
        engine: this._engine,
        allowed: false,
        allowedTools: opts.tools ? [...opts.tools] : [...this.allowedTools],
        allowedResources: [],
        allowedIntents: [],
        maxDepth: 0,
        timeBudgetSeconds: 0,
        depth: this.depth + 1,
        maxDelegationDepth: this.maxDelegationDepth,
        actorChain: opts.agent ? [...this.actorChain, opts.agent] : this.actorChain,
        violations: [],
        reason: INVALIDATED_REASON,
        reasonCode: INVALIDATED_REASON,
      });
    }
    const rec = weakMapGet(MINTED, this);
    if (rec !== undefined) {
      const lim = limitsOf(rec);
      return previewChild(this._engine, lim, lim.actorChain, opts, availableAt(lim, Date.now() / 1000));
    }
    return previewChild(this._engine, this, this.actorChain, opts, this.remainingSeconds());
  }

  /** Refuse an attenuation or a token under an invalidated lineage: record the
   *  deny, then throw {@link AttenuationDenied} with no violations and the
   *  reason `delegation_invalidated`. @internal */
  _denyInvalidated(requestedTools: readonly string[], agent: string | undefined): never {
    this._record({
      nodeId: nodeId(),
      parentId: this.nodeId,
      tools: requestedTools,
      resource: scopeLabel(this.depth + 1, agent),
      decision: "Deny",
      depth: this.depth + 1,
      reason: INVALIDATED_REASON,
      actorChain: agent ? [...this.actorChain, agent] : undefined,
    });
    throw new AttenuationDenied([], INVALIDATED_REASON);
  }

  /** Refuse a hop past {@link maxDelegationDepth}: record the deny — the observed
   *  depth and the limit — then throw. The child is never created. */
  private _denyDepth(requestedTools: readonly string[], childDepth: number, agent?: string): never {
    const err = new DelegationDepthExceeded(childDepth, this.maxDelegationDepth);
    this._record({
      nodeId: nodeId(),
      parentId: this.nodeId,
      tools: requestedTools,
      resource: scopeLabel(childDepth, agent),
      decision: "Deny",
      depth: childDepth,
      reason: err.reason,
      reasonCode: DELEGATION_DEPTH_EXCEEDED,
      maxDelegationDepth: this.maxDelegationDepth,
      actorChain: agent ? [...this.actorChain, agent] : undefined,
    });
    throw err;
  }

  /** Record this scope as the root of an attenuation tree (parent-less). */
  emitRoot(): void {
    this._record({
      nodeId: this.nodeId,
      parentId: undefined,
      tools: this.allowedTools,
      resource: "root scope",
      decision: "Allow",
      depth: this.depth,
    });
  }

  private _record(r: {
    nodeId: string;
    parentId?: string;
    tools: readonly string[];
    resource: string;
    decision: AttenuationRecord["decision"];
    depth: number;
    reason?: string;
    reasonCode?: typeof DELEGATION_DEPTH_EXCEEDED;
    maxDelegationDepth?: number;
    actorChain?: readonly string[];
  }): void {
    // Value-free by construction — a scope's dimensions are capability NAMES,
    // never argument values. Shape matches Python's audit tree records.
    const record: WritableAuditRecord<AttenuationRecord> = {
      ts: new Date().toISOString(),
      agent: this.agent,
      intent: "attenuate",
      event: "attenuation",
      node_id: r.nodeId,
      resource: r.resource,
      decision: r.decision,
      depth: r.depth,
      tools: [...r.tools],
    };
    if (r.parentId) record.parent_id = r.parentId;
    if (r.reason) record.reason = r.reason;
    if (r.reasonCode) record.reason_code = r.reasonCode;
    if (r.maxDelegationDepth !== undefined) record.max_delegation_depth = r.maxDelegationDepth;
    // The named sub-agent the scope is for, and the chain it acts under.
    if (r.actorChain && r.actorChain.length) record.actor_chain = [...r.actorChain];
    // One funnel: the governor's file + optional sink (see ./audit.ts).
    this._audit.write(record);
  }
}

// The SDK never dispatches its own calls through a prototype a caller can
// patch: Scope's methods are frozen at load, and the ones the SDK calls on a
// scope it was handed are captured here.
Object.freeze(Scope.prototype);
const scopeAttenuateAt = uncurry(Scope.prototype._attenuateAt);
const scopeDenyInvalidated = uncurry(Scope.prototype._denyInvalidated);

/** @internal Attenuate `scope` for a named sub-agent through the captured
 *  method — never through the object. */
export function attenuateScope(scope: Scope, opts: AttenuateOptions): Scope {
  return scopeAttenuateAt(scope, opts, undefined);
}

/** @internal Refuse a grant from an invalidated lineage (recorded, throws). */
export function denyInvalidatedScope(scope: Scope, tools: string[], agent: string | undefined): never {
  return scopeDenyInvalidated(scope, tools, agent);
}

/** @internal `true` when `child` was minted directly under `parent`, for the
 *  sub-agent `agent`: its record's parent is `parent`'s record, and the last
 *  name in its recorded chain is `agent`. */
export function mintedChildOf(child: unknown, parent: Scope, agent: string): boolean {
  if (child === null || (typeof child !== "object" && typeof child !== "function")) return false;
  const c = weakMapGet(MINTED, child as Scope);
  const p = weakMapGet(MINTED, parent);
  if (c === undefined || p === undefined || c.parent !== p) return false;
  return c.actorChain.length > 0 && c.actorChain[c.actorChain.length - 1] === agent;
}

interface ScopePreviewInit {
  engine: Engine;
  allowed: boolean;
  allowedTools: readonly string[];
  allowedResources: readonly string[];
  allowedIntents: readonly string[];
  maxDepth: number;
  timeBudgetSeconds: number;
  depth: number;
  maxDelegationDepth: number;
  actorChain: readonly string[];
  violations?: readonly string[];
  reason?: string;
  reasonCode?: typeof DELEGATION_DEPTH_EXCEEDED | typeof INVALIDATED_REASON;
}

/**
 * What a scope would be granted — the engine's answer, as data, with nothing
 * recorded.
 *
 * Returned by {@link Watchlight.previewScope} and {@link Scope.previewAttenuate},
 * for showing an agent's effective authority without writing to the audit
 * trail. It runs the same engine strict-subset check as {@link Scope.attenuate},
 * but it is not a grant: it has no `attenuate`, cannot authorize, delegate or
 * mint a token, and nothing is recorded. {@link previewAttenuate} previews the
 * next level down.
 *
 * `allowed` says whether the scope would be granted. When it would not,
 * `violations` and `reason` say why (`reasonCode` is `DELEGATION_DEPTH_EXCEEDED`
 * for a hop past the depth limit) and `allowedTools` is the requested set.
 */
export class ScopePreview {
  readonly allowed: boolean;
  readonly allowedTools: readonly string[];
  readonly allowedResources: readonly string[];
  readonly allowedIntents: readonly string[];
  readonly maxDepth: number;
  readonly timeBudgetSeconds: number;
  readonly depth: number;
  readonly maxDelegationDepth: number;
  readonly actorChain: readonly string[];
  readonly violations: readonly string[];
  readonly reason: string;
  /** `DELEGATION_DEPTH_EXCEEDED` for a hop past the depth limit, and
   *  `delegation_invalidated` under an invalidated lineage. */
  readonly reasonCode?: typeof DELEGATION_DEPTH_EXCEEDED | typeof INVALIDATED_REASON;
  private readonly _engine: Engine;

  /** @internal Built by {@link Watchlight.previewScope} and the previews. */
  constructor(init: ScopePreviewInit) {
    this._engine = init.engine;
    this.allowed = init.allowed;
    this.allowedTools = Object.freeze(norm(init.allowedTools));
    this.allowedResources = Object.freeze(norm(init.allowedResources));
    this.allowedIntents = Object.freeze(norm(init.allowedIntents));
    this.maxDepth = init.maxDepth;
    this.timeBudgetSeconds = init.timeBudgetSeconds;
    this.depth = init.depth;
    this.maxDelegationDepth = Math.min(init.maxDelegationDepth, MAX_CHAIN_LENGTH);
    this.actorChain = Object.freeze([...init.actorChain]);
    this.violations = Object.freeze([...(init.violations ?? [])]);
    this.reason = init.reason ?? "";
    this.reasonCode = init.reasonCode;
  }

  /** Preview the next level down, exactly as {@link Scope.attenuate} would
   *  decide it. Below a preview that would be refused, nothing would be granted
   *  either. */
  previewAttenuate(opts: AttenuateOptions = {}): ScopePreview {
    opts = checkRequest(opts, this.actorChain, "previewAttenuate()");
    if (!this.allowed) {
      return new ScopePreview({
        engine: this._engine,
        allowed: false,
        allowedTools: opts.tools !== undefined ? norm(opts.tools) : this.allowedTools,
        allowedResources: [],
        allowedIntents: [],
        maxDepth: 0,
        timeBudgetSeconds: 0,
        depth: this.depth + 1,
        maxDelegationDepth: this.maxDelegationDepth,
        actorChain: opts.agent ? [...this.actorChain, opts.agent] : this.actorChain,
        violations: this.violations,
        reason: "its parent scope would not be granted",
        reasonCode: this.reasonCode,
      });
    }
    // A preview stands for a scope created now, at the same instant as its
    // parent. A real scope's issue time is rounded down to the second, so the
    // time it has left right after creation is its budget less a fraction of a
    // second: rounded down, one second less. The preview applies the same loss,
    // so it never grants what attenuate() would refuse.
    return previewChild(this._engine, this, this.actorChain, opts, Math.max(0, this.timeBudgetSeconds - 1));
  }

  /** The preview as plain data — what `JSON.stringify` writes. */
  toJSON(): Record<string, unknown> {
    const out: Record<string, unknown> = {
      allowed: this.allowed,
      tools: [...this.allowedTools],
      resources: [...this.allowedResources],
      intents: [...this.allowedIntents],
      depth: this.depth,
      max_depth: this.maxDepth,
      time_budget_seconds: this.timeBudgetSeconds,
      actor_chain: [...this.actorChain],
    };
    if (!this.allowed) {
      out.violations = [...this.violations];
      out.reason = this.reason;
      if (this.reasonCode) out.reason_code = this.reasonCode;
    }
    return out;
  }
}

/** The {@link ScopePreview} of a child of `p` — nothing recorded. */
function previewChild(
  engine: Engine,
  p: ScopeDims,
  chain: readonly string[],
  opts: AttenuateOptions,
  available: number
): ScopePreview {
  const out = attenuationOutcome(engine, p, opts, available);
  const actorChain = opts.agent ? [...chain, opts.agent] : chain;
  if (out.kind === "allow") {
    const g = out.grant;
    return new ScopePreview({
      engine,
      allowed: true,
      allowedTools: g.allowedTools,
      allowedResources: g.allowedResources,
      allowedIntents: g.allowedIntents,
      maxDepth: g.maxDepth,
      timeBudgetSeconds: g.timeBudgetSeconds,
      depth: g.depth,
      maxDelegationDepth: p.maxDelegationDepth,
      actorChain,
    });
  }
  const depthErr = out.kind === "depth" ? new DelegationDepthExceeded(out.childDepth, p.maxDelegationDepth) : undefined;
  return new ScopePreview({
    engine,
    allowed: false,
    allowedTools: out.requestedTools,
    allowedResources: [],
    allowedIntents: [],
    maxDepth: 0,
    timeBudgetSeconds: 0,
    depth: out.childDepth,
    maxDelegationDepth: p.maxDelegationDepth,
    actorChain,
    violations: depthErr ? depthErr.violations : out.kind === "deny" ? out.violations : [],
    reason: depthErr ? depthErr.reason : out.kind === "deny" ? out.reason : "",
    reasonCode: depthErr ? DELEGATION_DEPTH_EXCEEDED : undefined,
  });
}
