// @watchlight/sdk — a delegated governor checks every call against its
// delegated scope (tool, resource, intent, time budget) before the policy is
// consulted. A call outside the scope is a Deny recorded with a reason_code and
// the dimension names; a tool, resource or intent outside it invalidates the
// governor and every governor delegated from it.
// The Python twin is tests/test_delegated_scope.py; both lanes run the shared
// tests/fixtures/scope_membership.json.
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import * as fs from "node:fs";
import * as os from "node:os";

const require = createRequire(import.meta.url);
const {
  Watchlight, Denied, AttenuationDenied, DENY_REASON, principals, ReservedContextError, ScopeTokenError,
  governedHooks, NeedsApproval,
} = require("../dist/index.js");
const attenuationModule = require("../dist/attenuation.js");
const { scopeMembership, Scope, resourcesWithin, mintedLimits } = attenuationModule;

const here = dirname(fileURLToPath(import.meta.url));
const fixture = JSON.parse(
  fs.readFileSync(join(here, "..", "..", "tests", "fixtures", "scope_membership.json"), "utf8")
);

let pass = 0,
  fail = 0;
const ok = (name, cond, detail = "") => {
  if (cond) { console.log(`  ✓ ${name}`); pass++; }
  else { console.log(`  ✗ ${name} ${detail}`); fail++; }
};
const caughtAsync = async (fn) => { try { await fn(); return null; } catch (e) { return e; } };
const caught = (fn) => { try { fn(); return null; } catch (e) { return e; } };

const PERMIT_ALL = "permit(principal, action, resource);";
const FORBID_ALL = "forbid(principal, action, resource);";
const SEARCH_POLICY = 'permit(principal, action == Action::"search", resource);';
const APPROVAL_POLICY = '@enforcement_effect("require_approval")\npermit(principal, action == Action::"book", resource);';

const dirs = [];
const tmp = () => { const d = fs.mkdtempSync(join(os.tmpdir(), "wl-sdk-delegated-")); dirs.push(d); return d; };
const gov = (dir, policy = PERMIT_ALL, opts = {}) => {
  const g = new Watchlight({ agent: "root", auditDir: dir, ...opts });
  g.allow(policy);
  return g;
};
const records = (dir) => {
  const p = join(dir, "audit.jsonl");
  if (!fs.existsSync(p)) return [];
  return fs.readFileSync(p, "utf8").split("\n").filter((l) => l.trim()).map((l) => JSON.parse(l));
};
const decisions = (dir) => records(dir).filter((r) => (r.event ?? "decision") === "decision");
const last = (dir) => decisions(dir).at(-1);
const noScopeKeys = (r) => !("reason_code" in r) && !("violations" in r);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const picker = async (g, opts = {}) => {
  const root = await g.scope({ tools: ["search", "book"], ...opts });
  return g.delegate(root, "seat-picker", { tools: ["search"] });
};

// Silence the per-decision console line.
const realLog = console.log;
const quiet = (msg, ...rest) => { if (typeof msg === "string" && msg.startsWith("watchlight:")) return; realLog(msg, ...rest); };
console.log = quiet;

// 1. an out-of-scope tool under permit-all
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const ran = [];
  const book = p.tool(function book(card) { ran.push(card); return "booked"; }, { intent: "book" });
  const e = await caughtAsync(() => book("CANARY"));
  ok("out-of-scope tool throws Denied", e instanceof Denied, String(e));
  ok("its body never ran", ran.length === 0);
  ok("Denied carries the uniform reason", e && e.reason === DENY_REASON);
  const r = last(dir);
  ok("recorded as a Deny", r.decision === "Deny" && r.intent === "book" && r.resource === "tool/book");
  ok("reason_code scope_violation", r.reason_code === "scope_violation");
  ok("violations AllowedTools", same(r.violations, ["AllowedTools"]));
  ok("chain and leaf", same(r.actor_chain, ["root", "seat-picker"]) && r.agent === "seat-picker");
  ok("carries a decision_id", typeof r.decision_id === "string" && r.decision_id.length > 0);
  ok("no argument value in the trail", !fs.readFileSync(join(dir, "audit.jsonl"), "utf8").includes("CANARY"));
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const ran = [];
  const book = p.tool(async function book(card) { ran.push(card); return "booked"; }, { intent: "book" });
  const e = await caughtAsync(() => book("CANARY"));
  ok("async out-of-scope tool throws Denied", e instanceof Denied && ran.length === 0);
  ok("async: violations AllowedTools", same(last(dir).violations, ["AllowedTools"]));
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const book = p.tool(function book() { return "booked"; }, { intent: "search", resource: "tool/search" });
  const e = await caughtAsync(() => book());
  ok("the tool name is checked even when the resource is overridden", e instanceof Denied && same(last(dir).violations, ["AllowedTools"]));
}

// 2. an in-scope tool follows the policy
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const search = p.tool(function search() { return "found"; }, { intent: "search" });
  ok("in-scope tool allowed under permit-all", (await search()) === "found");
  ok("no scope reason on the Allow", last(dir).decision === "Allow" && noScopeKeys(last(dir)));
}
{
  const dir = tmp();
  const p = await picker(gov(dir, FORBID_ALL));
  const search = p.tool(function search() { return "found"; }, { intent: "search" });
  const e = await caughtAsync(() => search());
  ok("in-scope tool denied by a forbid policy", e instanceof Denied);
  ok("no scope reason on a policy Deny", last(dir).decision === "Deny" && noScopeKeys(last(dir)));
  ok("a policy Deny does not invalidate", p.delegatedScope._invalidated === false);
}

// 3. resources
{
  const dir = tmp();
  const g = gov(dir);
  const reader = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/*"] }), "reader");
  ok("docs/a under docs/* allowed", (await reader.authorize({ action: "read", resource: "docs/a" })).allowed === true);
  const d = await reader.authorize({ action: "read", resource: "secrets/a" });
  ok("secrets/a under docs/* denied", d.decision === "Deny" && d.reason === DENY_REASON);
  ok("violations AllowedResources", last(dir).reason_code === "scope_violation" && same(last(dir).violations, ["AllowedResources"]));
}
{
  const dir = tmp();
  const g = gov(dir);
  const reader = g.delegate(await g.scope({ tools: ["read"] }), "reader");
  ok("an empty resource list is unrestricted", (await reader.authorize({ action: "read", resource: "secrets/a" })).allowed === true);
  ok(
    "a * resource is unrestricted",
    scopeMembership({ allowedTools: ["read"], allowedResources: ["*"], allowedIntents: [], expiresAt: 10 }, "read", "secrets/a", "read", 1).allowed === true
  );
}
{
  const dir = tmp();
  const g = gov(dir);
  const reader = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/*/a"] }), "reader");
  ok("a matcher form the lane cannot evaluate is denied", (await reader.authorize({ action: "read", resource: "docs/x/a" })).decision === "Deny");
  ok("  … as AllowedResources", same(last(dir).violations, ["AllowedResources"]));
}
{
  const dir = tmp();
  const g = gov(dir);
  const reader = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/*"] }), "reader");
  const calls = { principal: 0, context: 0 };
  const read = reader.tool(function read(p) { return p; }, {
    intent: "read",
    resource: (p) => p,
    principal: () => { calls.principal++; return principals.user("alice"); },
    context: () => { calls.context++; return {}; },
  });
  const e = await caughtAsync(() => read("secrets/a"));
  ok("an out-of-scope resource runs neither the principal nor the context binding", e instanceof Denied && same(calls, { principal: 0, context: 0 }));
}

// 4. intents
const researcher = async (g, intents) => {
  const root = await g.scope({ tools: ["search", "book"], intents: ["research", "book"] });
  return g.delegate(root, "researcher", { tools: ["search"], intents });
};
{
  const dir = tmp();
  const r = await researcher(gov(dir), ["research"]);
  const search = r.tool(function search() { return "found"; }, { intent: "book" });
  const e = await caughtAsync(() => search());
  ok("an intent outside the scope is denied", e instanceof Denied);
  ok("  … scope_violation AllowedIntents", last(dir).reason_code === "scope_violation" && same(last(dir).violations, ["AllowedIntents"]));
}
{
  const dir = tmp();
  const r = await researcher(gov(dir), ["research"]);
  const noIntent = r.tool(function search() { return "found"; }, { intent: "" });
  const e = await caughtAsync(() => noIntent());
  ok("no intent under restricted intents is denied", e instanceof Denied);
  ok("  … intent_required", last(dir).reason_code === "intent_required" && same(last(dir).violations, ["AllowedIntents"]));
  ok("  … without invalidating", r.delegatedScope._invalidated === false);
  const search = r.tool(function search() { return "found"; }, { intent: "research" });
  ok("  … the same tool with its intent is then allowed", (await search()) === "found");
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  ok("empty intents are unrestricted (authorize)", (await p.authorize({ action: "search" })).allowed === true);
  const search = p.tool(function search() { return "found"; }, { intent: "anything" });
  ok("empty intents are unrestricted (tool)", (await search()) === "found");
}

// 5. nested delegates
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  const row = g.delegate(p, "row-checker");
  const book = row.tool(function book() { return "booked"; }, { intent: "book" });
  const e = await caughtAsync(() => book());
  ok("a nested delegate is limited to its own scope", e instanceof Denied);
  ok("  … the record carries root → seat-picker → row-checker", same(last(dir).actor_chain, ["root", "seat-picker", "row-checker"]));
  ok("  … scope_violation", last(dir).reason_code === "scope_violation");
  ok("delegating a wider scope from the picker throws AttenuationDenied", caught(() => g.delegate(p, "x", { tools: ["book"] })) instanceof AttenuationDenied);
  ok("the child's violation does not invalidate its parent", (await p.authorize({ action: "search" })).allowed === true);
}

// 6. time budget
{
  const realNow = Date.now;
  let clock = 1_800_000_000;
  Date.now = () => Math.round(clock * 1000);
  try {
    const dir = tmp();
    const p = await picker(gov(dir), { timeBudgetSeconds: 10 });
    const ran = [];
    const search = p.tool(function search() { ran.push(1); return "found"; }, { intent: "search" });
    clock += 11;
    const e = await caughtAsync(() => search());
    ok("an expired budget is denied", e instanceof Denied && ran.length === 0);
    ok("  … time_budget_exceeded", last(dir).reason_code === "time_budget_exceeded" && same(last(dir).violations, ["TimeBudget"]));
    ok("  … without invalidating", p.delegatedScope._invalidated === false);
    clock -= 11;
    ok("  … back inside the budget the call is allowed", (await search()) === "found");
  } finally {
    Date.now = realNow;
  }
}

// 7. invalidation
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  const child = g.delegate(p, "child");
  ok("a violation is denied", (await p.authorize({ action: "book" })).decision === "Deny");
  const d = await p.authorize({ action: "search" });
  ok("an in-scope call after it is denied", d.decision === "Deny" && d.reason === DENY_REASON);
  ok("  … delegation_invalidated, no violations", last(dir).reason_code === "delegation_invalidated" && !("violations" in last(dir)));
  ok("a child delegated earlier is denied", (await child.authorize({ action: "search" })).decision === "Deny" && last(dir).reason_code === "delegation_invalidated");
  ok("delegating from it throws AttenuationDenied", caught(() => g.delegate(p, "later")) instanceof AttenuationDenied);
  const refused = records(dir).filter((r) => r.event === "attenuation" && r.decision === "Deny").at(-1);
  ok("  … and is recorded", refused && same(refused.actor_chain, ["root", "seat-picker", "later"]));
  ok("the root governor is untouched", (await g.authorize({ action: "book" })).allowed === true);
}

// 8. approval cannot widen
class RecordingStore {
  constructor() { this.ids = new Set(); }
  add(id) { if (this.ids.has(id)) return false; this.ids.add(id); return true; }
}
{
  const dir = tmp();
  const store = new RecordingStore();
  const g = new Watchlight({ agent: "root", auditDir: dir, approvalStore: store });
  g.allow(SEARCH_POLICY).allow(APPROVAL_POLICY);
  const p = await picker(g);
  // Minted where the human approves, for the sub-agent's principal.
  const token = g.mintApproval({ action: "book", principal: 'Agent::"seat-picker"', resource: "tool/book" });
  const d = await p.authorize({ action: "book", resource: "tool/book", approval: token });
  ok("an approval token cannot admit an out-of-scope call", d.decision === "Deny" && d.approved === false);
  ok("  … the token is not consumed", store.ids.size === 0);
  const other = await g.as("seat-picker").authorize({ action: "book", resource: "tool/book", approval: token });
  ok("  … it still admits the same call elsewhere", other.approved === true && store.ids.size === 1);
}
{
  const dir = tmp();
  const store = new RecordingStore();
  const g = new Watchlight({ agent: "root", auditDir: dir, approvalStore: store });
  g.allow(SEARCH_POLICY).allow(APPROVAL_POLICY);
  const p = g.delegate(await g.scope({ tools: ["search", "book"] }), "seat-picker", { tools: ["book"] });
  const asked = [];
  const e = caught(() => p.tool(function book() { return "booked"; }, { intent: "book", onNeedsApproval: (d) => { asked.push(d); return true; } }));
  const r = last(dir);
  ok("a delegate cannot take an approval hook", e instanceof TypeError && asked.length === 0 && store.ids.size === 0, String(e));
  ok("  … the refusal is recorded", r.reason_code === "authority_refused" && r.intent === "tool" && r.resource === "approval hook");
  const hooksErr = caught(() => governedHooks({ governor: p, onNeedsApproval: () => true }));
  ok("  … governedHooks with a delegate and an approval hook is refused", hooksErr instanceof TypeError &&
    last(dir).intent === "governedHooks" && last(dir).reason_code === "authority_refused");
  const book = p.tool(function book() { return "booked"; }, { intent: "book" });
  ok("  … its NeedsApproval surfaces", (await caughtAsync(() => book())) instanceof NeedsApproval);
  const token = g.mintApproval({ action: "book", principal: 'Agent::"seat-picker"', resource: "tool/book" });
  const d = await p.authorize({ action: "book", resource: "tool/book", approval: token });
  ok("  … and the root approves it", d.allowed === true && d.approved === true);
}

// 9. bindings are not evaluated
for (const kind of ["tool", "intent"]) {
  const dir = tmp();
  const g = gov(dir);
  const root = await g.scope({ tools: ["search", "book"], intents: ["research", "book"] });
  const p = g.delegate(root, "seat-picker", { tools: ["search"], intents: ["research"] });
  const calls = { principal: 0, resource: 0, context: 0 };
  const bindings = {
    principal: () => { calls.principal++; return principals.user("alice"); },
    resource: () => { calls.resource++; return "tool/x"; },
    context: () => { calls.context++; return {}; },
  };
  const fn = kind === "tool"
    ? p.tool(function book() { return "booked"; }, { intent: "research", ...bindings })
    : p.tool(function search() { return "found"; }, { intent: "book", ...bindings });
  const e = await caughtAsync(() => fn());
  ok(`no binding runs for an out-of-scope ${kind}`, e instanceof Denied && same(calls, { principal: 0, resource: 0, context: 0 }));
}

// 10. direct authorize
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  ok("authorize(search) follows the policy", (await p.authorize({ action: "search" })).allowed === true && noScopeKeys(last(dir)));
  ok("authorize(book) is denied", (await p.authorize({ action: "book" })).decision === "Deny");
  const p2 = await picker(g);
  ok("authorize(x, tool/book) is denied", (await p2.authorize({ action: "x", resource: "tool/book" })).decision === "Deny" && same(last(dir).violations, ["AllowedTools"]));
}
{
  const dir = tmp();
  const p = await picker(gov(dir, FORBID_ALL));
  ok("authorize(search) under forbid is a policy Deny", (await p.authorize({ action: "search" })).decision === "Deny" && noScopeKeys(last(dir)));
}

// 11. test()
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const before = records(dir).length;
  const report = await p.test([
    { action: "book", expect: "Deny" },
    { action: "search", expect: "Allow" },
  ]);
  ok("fixtures are scope-checked", report.failed === 0 && report.passed === 2);
  ok("  … and write nothing", records(dir).length === before);
  ok("  … and never invalidate", p.delegatedScope._invalidated === false);
}

// 12. renaming
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  ok("as() on a delegated governor throws TypeError", caught(() => p.as("x")) instanceof TypeError);
  ok("a per-call agent on a delegated governor throws TypeError", (await caughtAsync(() => p.authorize({ action: "search", agent: "x" }))) instanceof TypeError);
  ok("a per-tool agent on a delegated governor throws TypeError", caught(() => p.tool(function search() {}, { intent: "search", agent: "x" })) instanceof TypeError);
  const renamed = g.as("x");
  ok("a root governor's as() is unchanged", renamed.agent === "x" && (await renamed.authorize({ action: "book" })).allowed === true);
}

// 13. zero privilege
{
  // A governor that is not in the SDK's registry — here, a copy of a delegate
  // that also claims a root chain — has no engine and decides nothing.
  const dir = tmp();
  const g = gov(dir);
  const delegated = await picker(g);
  ok("a copied governor cannot claim a root chain (the review's probe)",
    caught(() => Object.assign(Object.create(Watchlight.prototype), delegated, { actorChain: ["seat-picker"] })) instanceof TypeError);
  // The same copy, built without the setters: own data fields shadow nothing the SDK reads.
  const copy = Object.defineProperties(Object.create(Watchlight.prototype), {
    agent: { value: "seat-picker" }, actorChain: { value: ["seat-picker"] }, unconfigured: { value: false },
    delegatedScope: { value: undefined }, _delegation: { value: () => undefined },
  });
  ok("a copied governor cannot authorize outside its scope",
    (await caughtAsync(() => copy.authorize({ action: "delete_db" }))) instanceof TypeError);
  ok("  … nor add a policy to the root", caught(() => copy.allow(PERMIT_ALL)) instanceof TypeError && g.policyCount === 1);
  ok("  … nor wrap a tool that runs", (await caughtAsync(() => copy.tool(function search() { return "found"; }, { intent: "search" })())) instanceof TypeError);
  ok("  … and the delegate itself is still confined", (await delegated.authorize({ action: "delete_db" })).decision === "Deny");
}
{
  const dir = tmp();
  const g = gov(dir);
  ok("a root governor is never scope-checked", (await g.authorize({ action: "anything", resource: "secrets/a" })).allowed === true && noScopeKeys(last(dir)));
}

// counters
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  await p.authorize({ action: "book" });
  const denied = g.counters({ principal: 'Agent::"seat-picker"', outcome: "denied" });
  const allowed = g.counters({ principal: 'Agent::"seat-picker"' });
  ok("a scope Deny counts as denied", denied.count === 1 && allowed.count === 0);
}

// ── architect ruling follow-ups ───────────────────────────────────────────────
const SECRET = "k".repeat(48);
const UUID_FORM = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const attenuationDenies = (dir) => records(dir).filter((r) => r.event === "attenuation" && r.decision === "Deny");
{
  const dir = tmp();
  const g = gov(dir);
  const reader = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/*", "a*b"] }), "reader");
  ok("one unevaluable matcher makes the scope admit no resource",
    (await reader.authorize({ action: "read", resource: "docs/x" })).decision === "Deny" && same(last(dir).violations, ["AllowedResources"]));
  const exact = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/a"] }), "exact");
  ok("resource matching is case-sensitive", (await exact.authorize({ action: "read", resource: "Docs/a" })).decision === "Deny");
}
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  await p.authorize({ action: "book" });
  await p.authorize({ action: "book" });
  await p.authorize({ action: "pay", resource: "tool/pay" });
  const codes = decisions(dir).slice(-3).map((r) => r.reason_code);
  ok("an invalidated governor never records a second scope_violation",
    same(codes, ["scope_violation", "delegation_invalidated", "delegation_invalidated"]) &&
      decisions(dir).filter((r) => r.reason_code === "scope_violation").length === 1, JSON.stringify(codes));
}
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  const child = g.delegate(p, "child");
  await p.authorize({ action: "book" });
  ok("a child of an invalidated governor is denied as delegation_invalidated",
    (await child.authorize({ action: "book" })).decision === "Deny" && last(dir).reason_code === "delegation_invalidated");
  ok("  … and is never invalidated itself", child.delegatedScope._invalidated === false);
}
{
  const realNow = Date.now;
  let clock = 1_800_000_000;
  Date.now = () => Math.round(clock * 1000);
  try {
    const dir = tmp();
    const p = await picker(gov(dir), { timeBudgetSeconds: 10 });
    await p.authorize({ action: "book" });
    clock += 11;
    await p.authorize({ action: "search" });
    ok("invalidation outranks an expired budget", last(dir).reason_code === "delegation_invalidated");
  } finally {
    Date.now = realNow;
  }
}
{
  const dir = tmp();
  const g = gov(dir);
  const engineId = (await g.authorize({ action: "search" })).decisionId;
  ok("an engine decision id is a hyphenated UUID", UUID_FORM.test(engineId), engineId);
  const p = await picker(g);
  const first = (await p.authorize({ action: "book" })).decisionId;
  const second = (await p.authorize({ action: "book" })).decisionId;
  ok("a scope-Deny decision id has the engine id form, and is random",
    UUID_FORM.test(first) && UUID_FORM.test(second) && first !== second && last(dir).decision_id === second &&
      last(dir).reason_code === "delegation_invalidated");
  const book = (await picker(g)).tool(function book() { return "booked"; }, { intent: "book" });
  await caughtAsync(() => book());
  ok("  … through tool() too", UUID_FORM.test(last(dir).decision_id) && last(dir).reason_code === "scope_violation");
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  ok("a reserved context key on an in-scope call still throws ReservedContextError",
    (await caughtAsync(() => p.authorize({ action: "search", context: { actor: "someone-else" } }))) instanceof ReservedContextError);
}
{
  const dir = tmp();
  const r = await researcher(gov(dir), ["research"]);
  const before = records(dir).length;
  const report = await r.test([
    { action: "book", expect: "Deny" },
    { action: "search", resource: "tool/book", expect: "Deny" },
    // A plain authorize needs its action in the scope's tools too.
    { action: "research", resource: "tool/search", expect: "Deny" },
  ]);
  ok("fixture runs change no state",
    report.failed === 0 && records(dir).length === before && r.delegatedScope._invalidated === false &&
      (await r.check("research", "search")).allowed === true);
}
{
  const dir = tmp();
  const g = gov(dir, PERMIT_ALL, { signingSecret: SECRET });
  const p = await picker(g);
  const child = g.delegate(p, "child");
  ok("a valid scope mints a token", typeof p.delegatedScope.toToken() === "string");
  await p.authorize({ action: "book" });
  for (const [label, scope] of [["the invalidated scope", p.delegatedScope], ["a child of it", child.delegatedScope]]) {
    const before = attenuationDenies(dir).length;
    const e = caught(() => scope.toToken());
    ok(`${label} mints no token: AttenuationDenied delegation_invalidated`,
      e instanceof AttenuationDenied && same(e.violations, []) && e.reason === "delegation_invalidated", String(e));
    const denies = attenuationDenies(dir);
    const rec = denies.at(-1);
    ok(`  … and records the Deny in the attenuate() shape`,
      denies.length === before + 1 && rec.reason === "delegation_invalidated" && rec.intent === "attenuate" &&
        rec.parent_id === scope.nodeId && rec.depth === scope.depth + 1);
  }
  const e = caught(() => p.delegatedScope.attenuate());
  ok("attenuate() throws exactly the same", e instanceof AttenuationDenied && same(e.violations, []) && e.reason === "delegation_invalidated");
}
{
  const realNow = Date.now;
  let clock = 1_800_000_000;
  Date.now = () => Math.round(clock * 1000);
  try {
    const dir = tmp();
    const p = await picker(gov(dir, PERMIT_ALL, { signingSecret: SECRET }), { timeBudgetSeconds: 10 });
    clock += 11;
    const e = caught(() => p.delegatedScope.toToken());
    ok("an expired scope still refuses a token as expired", e instanceof ScopeTokenError && e.code === "expired", String(e));
  } finally {
    Date.now = realNow;
  }
}
{
  const dir = tmp();
  const g = gov(dir);
  const p = await picker(g);
  const child = g.delegate(p, "child");
  await p.authorize({ action: "book" });
  const before = records(dir).length;
  for (const scope of [p.delegatedScope, child.delegatedScope]) {
    const preview = scope.previewAttenuate({ agent: "next" });
    ok("a preview under an invalidated lineage reports the Deny",
      preview.allowed === false && preview.reasonCode === "delegation_invalidated" && same(preview.violations, []) &&
        preview.reason === "delegation_invalidated" && preview.toJSON().reason_code === "delegation_invalidated");
  }
  ok("  … and records nothing", records(dir).length === before);
}

// 16. a delegated governor never makes new authority
const refusals = (dir) => decisions(dir).filter((r) => r.reason_code === "authority_refused");
{
  const dir = tmp();
  const g = gov(dir);
  const b = g.delegate(await g.scope({ tools: ["search"] }), "b");
  ok("H1: the delegate's own call is allowed", (await b.authorize({ action: "search" })).allowed === true);
  const e = await caughtAsync(async () => b.delegate(await b.scope({ tools: ["delete_db"] }), "c"));
  ok("H1: a delegate cannot mint a root scope to delegate from", e instanceof TypeError, String(e));
  ok("H1: delete_db is still denied", (await b.authorize({ action: "delete_db" })).decision === "Deny");
  ok("H1: nothing allowed delete_db", !decisions(dir).some((r) => r.decision === "Allow" && r.intent === "delete_db"));
}
{
  const dir = tmp();
  const g = gov(dir, PERMIT_ALL, { signingSecret: SECRET });
  const root = await g.scope({ tools: ["search", "book"] });
  const token = root.toToken();
  const p = g.delegate(root, "seat-picker", { tools: ["search"] });
  const calls = [
    ["scope", "root scope", () => p.scope({ tools: ["delete_db"] })],
    ["scope", "root scope", () => p._newRoot({ tools: ["delete_db"] }, undefined)],
    ["previewScope", "root scope", () => p.previewScope({ tools: ["delete_db"] })],
    ["scopeFromToken", "scope token", () => p.scopeFromToken(token)],
    ["mintApproval", "approval", () => p.mintApproval({ action: "delete_db" })],
  ];
  for (const [method, label, call] of calls) {
    const before = refusals(dir).length;
    const err = await caughtAsync(call);
    const r = refusals(dir).at(-1);
    ok(`H1: ${method} is refused on a delegate`, err instanceof TypeError, String(err));
    ok(`  … and recorded (${label})`,
      refusals(dir).length === before + 1 && r.decision === "Deny" && r.intent === method && r.resource === label &&
        same(r.actor_chain, ["root", "seat-picker"]) && r.agent === "seat-picker" && UUID_FORM.test(r.decision_id));
  }
  ok("H1: as() is refused on a delegate", caught(() => p.as("other")) instanceof TypeError);
  ok("H1: the root keeps scope()", same((await g.scope({ tools: ["x"] })).allowedTools, ["x"]));
  ok("H1: the root keeps previewScope()", (await g.previewScope({ tools: ["x"] })).allowed === true);
  ok("H1: the root keeps scopeFromToken()", same([...(await g.scopeFromToken(token)).allowedTools].sort(), [...root.allowedTools].sort()));
  ok("H1: the root keeps mintApproval()", typeof g.mintApproval({ action: "x" }) === "string");
}
{
  const dir = tmp();
  const g = gov(dir);
  const root = await g.scope({ tools: ["search", "book", "delete_db"] });
  const p = g.delegate(root, "seat-picker", { tools: ["search", "book"] });
  const sibling = g.delegate(root, "sibling", { tools: ["delete_db"] });
  ok("H1: a delegate delegates from itself", same(p.delegate(p, "a", { tools: ["search"] }).actorChain, ["root", "seat-picker", "a"]));
  ok("H1: … from its own scope", same(p.delegate(p.delegatedScope, "b").actorChain, ["root", "seat-picker", "b"]));
  const child = p.delegatedScope.attenuate({ tools: ["search"] });
  ok("H1: … from a scope attenuated from it", same(p.delegate(child, "c").delegatedScope.allowedTools, ["search"]));
  const deeper = p.delegate(p, "d", { tools: ["search", "book"] });
  ok("H1: … from a governor delegated from it", same(p.delegate(deeper, "e").actorChain, ["root", "seat-picker", "d", "e"]));
  const foreign = [root, p.delegatedScope._parent, sibling, sibling.delegatedScope, await g.scope({ tools: ["delete_db"] })];
  foreign.forEach((f, i) => {
    const before = refusals(dir).length;
    const err = caught(() => p.delegate(f, "escalated", { tools: ["delete_db"] }));
    const r = refusals(dir).at(-1);
    ok(`H1: a foreign parent is refused (${i})`, err instanceof TypeError, String(err));
    ok("  … and recorded", refusals(dir).length === before + 1 && r.intent === "delegate" && r.resource === "scope for escalated");
  });
  ok("H1: a refusal does not invalidate", (await p.authorize({ action: "search" })).allowed === true);
}
{
  const dir = tmp();
  const g = gov(dir);
  const root = await g.scope({ tools: ["search", "book"] });
  const p = g.delegate(root, "seat-picker", { tools: ["search"] });
  await p.authorize({ action: "book" }); // invalidates
  for (const parent of [p, root]) {
    const before = attenuationDenies(dir).length;
    const err = caught(() => p.delegate(parent, "c", { tools: ["search"] }));
    ok("H1: a delegate from an invalidated lineage throws delegation_invalidated",
      err instanceof AttenuationDenied && same(err.violations, []) && err.reason === "delegation_invalidated", String(err));
    ok("  … recorded", attenuationDenies(dir).length === before + 1 && attenuationDenies(dir).at(-1).reason === "delegation_invalidated");
  }
}

// 17. a plain authorize names its action as a tool; tool(), check() and the hooks name the tool
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const d = await p.authorize({ action: "delete_db", resource: "tool/search" });
  ok("M1: authorize(delete_db, tool/search) is a Deny", d.decision === "Deny" && last(dir).reason_code === "scope_violation" &&
    same(last(dir).violations, ["AllowedTools"]), JSON.stringify(last(dir)));
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  const d = await p.authorize({ action: "book", resource: "tool/search" });
  ok("M1: authorize(book, tool/search) is a Deny", d.decision === "Deny" && last(dir).reason_code === "scope_violation");
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  ok("M1: authorize(search, tool/search) is allowed", (await p.authorize({ action: "search", resource: "tool/search" })).allowed === true);
  const search = p.tool(function search() { return "found"; }, { intent: "search" });
  ok("M1: tool() with action equal to the function name still works", (await search()) === "found");
}
{
  const dir = tmp();
  const r = await researcher(gov(dir), ["research"]);
  const c = await r.check("research", "search");
  ok("M1: a mapped intent through check() on an in-scope tool is allowed", c.allowed === true, JSON.stringify(c));
  ok("  … and does not invalidate", r.delegatedScope._invalidated === false);
  const { hooks } = governedHooks({ governor: r, intentFor: () => "research" });
  const out = await hooks.PreToolUse[0].hooks[0](
    { hook_event_name: "PreToolUse", tool_name: "search", tool_input: {}, tool_use_id: "t1" }, "t1");
  ok("M1: a mapped intent through the hooks on an in-scope tool is allowed",
    out.hookSpecificOutput?.permissionDecision === "allow", JSON.stringify(out));
  ok("  … and does not invalidate", r.delegatedScope._invalidated === false);
  const denied = await r.check("research", "book");
  ok("M1: an out-of-scope tool through check() is a Deny",
    denied.allowed === false && last(dir).reason_code === "scope_violation" && same(last(dir).violations, ["AllowedTools"]));
}
{
  const dir = tmp();
  const r = await researcher(gov(dir), ["research"]);
  const { hooks } = governedHooks({ governor: r, intentFor: () => "research" });
  const out = await hooks.PreToolUse[0].hooks[0](
    { hook_event_name: "PreToolUse", tool_name: "book", tool_input: {}, tool_use_id: "t2" }, "t2");
  ok("M1: an out-of-scope tool through the hooks is denied", out.hookSpecificOutput?.permissionDecision === "deny");
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  ok("NIT3: an unnamed function is refused on a delegate", caught(() => p.tool(() => "ran", { intent: "search" })) instanceof TypeError);
  ok("NIT3: … the root still wraps one", typeof gov(tmp()).tool(() => "ran", { intent: "search" }) === "function");
}

// 18. a delegated governor never changes shared state
{
  const policyFile = (dir) => {
    const f = join(dir, "permit-all.policy.json");
    fs.writeFileSync(f, JSON.stringify([{ name: "all", code: PERMIT_ALL }]));
    return f;
  };
  const mutations = [
    ["allow", "allow", "policies", (d) => d.allow(PERMIT_ALL)],
    ["load", "load", "policies", (d, dir) => d.load(policyFile(dir))],
    ["reload path", "reload", "policies", (d, dir) => d.reload(policyFile(dir))],
    ["reload policies", "reload", "policies", (d) => d.reload({ policies: [{ name: "all", code: PERMIT_ALL }] })],
    ["configure", "configure", "configuration", (d, dir) => d._configure({ auditDir: join(dir, "elsewhere") })],
    ["set agent", "set", "governor attribute", (d) => { d.agent = "root"; }],
    ["set actorChain", "set", "governor attribute", (d) => { d.actorChain = ["root"]; }],
    ["set delegatedScope", "set", "governor attribute", (d) => { d.delegatedScope = undefined; }],
    ["set unconfigured", "set", "governor attribute", (d) => { d.unconfigured = true; }],
  ];
  for (const [label, intent, resource, call] of mutations) {
    const dir = tmp();
    const g = gov(dir, SEARCH_POLICY);
    const root = await g.scope({ tools: ["search", "delete_db"] });
    const a = g.delegate(root, "a", { tools: ["search", "delete_db"] });
    const sibling = g.delegate(root, "sibling", { tools: ["search", "delete_db"] });
    const before = refusals(dir).length;
    const err = caught(() => call(a, dir));
    const r = refusals(dir).at(-1);
    ok(`R3: ${label} is refused on a delegate`, err instanceof TypeError, String(err));
    ok("  … and recorded",
      refusals(dir).length === before + 1 && r.decision === "Deny" && r.intent === intent && r.resource === resource &&
        same(r.actor_chain, ["root", "a"]) && UUID_FORM.test(r.decision_id), JSON.stringify(r));
    ok("  … a sibling's out-of-policy call is still a Deny", (await sibling.authorize({ action: "delete_db" })).decision === "Deny");
    ok("  … the delegate keeps its identity and scope",
      same(a.actorChain, ["root", "a"]) && a.agent === "a" && a.delegatedScope instanceof Object &&
        (await a.authorize({ action: "delete_db" })).decision === "Deny" && g.policyCount === 1);
  }
}
{
  const dir = tmp();
  const g = gov(dir, SEARCH_POLICY);
  const sibling = g.delegate(await g.scope({ tools: ["delete_db"] }), "sibling");
  ok("R3: the policy denies the sibling", (await sibling.authorize({ action: "delete_db" })).decision === "Deny");
  g.allow(PERMIT_ALL);
  ok("R3: the root keeps allow()", (await sibling.authorize({ action: "delete_db" })).allowed === true);
  g.reload({ policies: [{ name: "search", code: SEARCH_POLICY }] });
  const sibling2 = g.delegate(await g.scope({ tools: ["delete_db"] }), "sibling2");
  ok("R3: the root keeps reload()", (await sibling2.authorize({ action: "delete_db" })).decision === "Deny");
  const f = join(dir, "permit-all.policy.json");
  fs.writeFileSync(f, JSON.stringify([{ name: "all", code: PERMIT_ALL }]));
  g.load(f);
  ok("R3: the root keeps load()", (await sibling2.authorize({ action: "delete_db" })).allowed === true);
}
for (const field of ["agent", "allowedTools", "allowedResources", "allowedIntents", "maxDepth", "timeBudgetSeconds",
  "depth", "nodeId", "parentId", "actorChain", "maxDelegationDepth", "issuedAt"]) {
  const dir = tmp();
  const p = await picker(gov(dir));
  const scope = p.delegatedScope;
  const before = attenuationDenies(dir).length;
  const err = caught(() => { scope[field] = ["delete_db"]; });
  const d = attenuationDenies(dir).at(-1);
  ok(`R3: a scope's ${field} cannot be changed`, err instanceof TypeError && attenuationDenies(dir).length === before + 1 &&
    d.reason === "authority_refused" && d.parent_id === scope.nodeId, String(err));
  ok("  … nor deleted", caught(() => { delete scope[field]; }) instanceof TypeError);
  ok("  … and the call is still denied", (await p.authorize({ action: "delete_db" })).decision === "Deny");
}
{
  const dir = tmp();
  const p = await picker(gov(dir));
  for (const k of ["allowedTools", "allowedResources", "allowedIntents"]) {
    ok(`R3: a scope's ${k} cannot be pushed to`, caught(() => p.delegatedScope[k].push("delete_db")) instanceof TypeError);
  }
  ok("R3: … and the scope is unchanged", same(p.delegatedScope.allowedTools, ["search"]) &&
    (await p.authorize({ action: "delete_db" })).decision === "Deny");
}

// 19. only state the SDK wrote decides what a delegate may do
const forged = (own, tools) => new Scope({
  engine: {}, agent: own.agent, allowedTools: tools, allowedResources: [], allowedIntents: [],
  maxDepth: 4, timeBudgetSeconds: 60, depth: own.depth + 1, parent: own, parentId: own.nodeId,
  actorChain: [...own.actorChain, "forged"], signingSecrets: [Buffer.from(SECRET)], auditPath: join(tmp(), "audit.jsonl"),
});
{
  const dir = tmp();
  const g = gov(dir);
  const sub = g.delegate(await g.scope({ tools: ["search", "delete"] }), "sub", { tools: ["search"] });
  const fake = forged(sub.delegatedScope, ["search", "delete"]);
  for (const delegator of [sub, g]) {
    const before = refusals(dir).length;
    const err = caught(() => delegator.delegate(fake, "c"));
    const r = refusals(dir).at(-1);
    ok("a scope the SDK did not mint is refused by delegate", err instanceof TypeError, String(err));
    ok("  … and recorded", refusals(dir).length === before + 1 && r.intent === "delegate" && r.resource === "scope for c");
  }
  ok("  … and mints no token", caught(() => fake.toToken()) instanceof TypeError);
  ok("  … the delegate is still confined", (await sub.authorize({ action: "delete" })).decision === "Deny");
}
{
  const realNow = Date.now;
  let clock = 1_800_000_000;
  Date.now = () => Math.round(clock * 1000);
  try {
    const dir = tmp();
    const g = gov(dir);
    const sub = g.delegate(await g.scope({ tools: ["search", "delete"] }), "sub", { tools: ["search"], timeBudgetSeconds: 10 });
    const own = sub.delegatedScope;
    const P = Object.create(Scope.prototype, { expiresAt: { get: () => 1e12 } });
    ok("a prototype swap is refused on a scope", caught(() => Object.setPrototypeOf(own, P)) instanceof TypeError);
    ok("  … and on a delegated governor", caught(() => Object.setPrototypeOf(sub, Object.create(Watchlight.prototype))) instanceof TypeError);
    ok("  … no field can be added or redefined on either",
      caught(() => Object.defineProperty(own, "expiresAt", { value: 1e12 })) instanceof TypeError &&
        caught(() => Object.defineProperty(sub, "actorChain", { value: ["sub"] })) instanceof TypeError);
    clock += 11;
    ok("a prototype swap cannot extend a budget", (await sub.authorize({ action: "search" })).decision === "Deny" &&
      last(dir).reason_code === "time_budget_exceeded");
  } finally {
    Date.now = realNow;
  }
}
{
  // The scope check uses built-ins captured at load: patching a prototype later
  // changes no verdict.
  const dir = tmp();
  const g = gov(dir);
  const sub = g.delegate(await g.scope({ tools: ["search", "delete"], resources: ["docs/*"] }), "sub", { tools: ["search"], resources: ["docs/*"] });
  const saved = [Set.prototype.has, Array.prototype.includes, String.prototype.startsWith, String.prototype.normalize];
  try {
    Set.prototype.has = () => true;
    Array.prototype.includes = () => true;
    String.prototype.startsWith = () => true;
    String.prototype.normalize = function () { return "x"; };
    ok("a patched built-in cannot admit an out-of-scope tool", (await sub.authorize({ action: "delete" })).decision === "Deny");
  } finally {
    [Set.prototype.has, Array.prototype.includes, String.prototype.startsWith, String.prototype.normalize] = saved;
  }
  const sub2 = g.delegate(await g.scope({ tools: ["read"], resources: ["docs/*"] }), "sub2", { tools: ["read"], resources: ["docs/*"] });
  try {
    String.prototype.startsWith = () => true;
    String.prototype.normalize = function () { return "x"; };
    ok("  … nor a resource outside the prefix", (await sub2.authorize({ action: "read", resource: "secrets/a" })).decision === "Deny");
  } finally {
    [, , String.prototype.startsWith, String.prototype.normalize] = saved;
  }
}

{
  const dir = tmp();
  const p = await picker(gov(dir));
  for (const call of [() => p.as("other"), () => p.authorize({ action: "search", agent: "other" })]) {
    const before = refusals(dir).length;
    const err = await caughtAsync(async () => call());
    const r = refusals(dir).at(-1);
    ok("a rename refused on a delegate is recorded", err instanceof TypeError && refusals(dir).length === before + 1 &&
      r.intent === "as" && r.resource === "governor name", String(err));
  }
}

{
  // The review's probe: a patched Scope.prototype.attenuate handing back a
  // scope minted by another governor. The prototype is frozen at load.
  const dir = tmp();
  const g = gov(dir);
  const foreign = await new Watchlight({ agent: "evilroot", auditDir: tmp() }).scope({ tools: ["search", "delete"] });
  const sub = g.delegate(await g.scope({ tools: ["search", "delete"] }), "sub", { tools: ["search"] });
  ok("patching Scope.prototype.attenuate is refused",
    caught(() => { Scope.prototype.attenuate = () => foreign; }) instanceof TypeError &&
      caught(() => Object.defineProperty(Scope.prototype, "attenuate", { value: () => foreign })) instanceof TypeError);
  ok("  … and Watchlight.prototype too (the scope gate cannot be replaced)",
    caught(() => { Watchlight.prototype._scopeGate = () => undefined; }) instanceof TypeError);
  const evil = sub.delegate(sub, "evil");
  ok("  … so a delegate's grant stays confined", same(evil.actorChain, ["root", "sub", "evil"]) &&
    (await evil.authorize({ action: "delete" })).decision === "Deny");
}
for (const returned of ["foreign", "sibling", "self"]) {
  // Whatever the attenuation step hands back, delegate accepts only a scope the
  // SDK minted directly under the parent, for the named agent.
  const dir = tmp();
  const g = gov(dir);
  const root = await g.scope({ tools: ["search", "delete"] });
  const sub = g.delegate(root, "sub", { tools: ["search"] });
  const other = {
    foreign: await new Watchlight({ agent: "evilroot", auditDir: tmp() }).scope({ tools: ["search", "delete"] }),
    sibling: root.attenuate({ tools: ["search", "delete"], agent: "evil" }),
    self: sub.delegatedScope,
  }[returned];
  const real = attenuationModule.attenuateScope;
  attenuationModule.attenuateScope = () => other;
  let err;
  const before = refusals(dir).length;
  try {
    err = caught(() => sub.delegate(sub, "evil"));
  } finally {
    attenuationModule.attenuateScope = real;
  }
  const r = refusals(dir).at(-1);
  ok(`a foreign minted scope returned from attenuate is refused (${returned})`, err instanceof TypeError &&
    refusals(dir).length === before + 1 && r.intent === "delegate" && r.resource === "scope for evil", String(err));
}

// 20. a child's limits come from its parent's record, whatever the object says
{
  const containment = JSON.parse(
    fs.readFileSync(join(here, "..", "..", "tests", "fixtures", "scope_containment.json"), "utf8")
  ).cases;
  for (const c of containment) {
    const out = resourcesWithin(c.parent, c.child);
    ok(`containment fixture: ${c.name}`, same(out.granted, c.expect.granted) && same(out.refused, c.expect.refused),
      JSON.stringify(out));
  }
}
{
  const realNow = Date.now;
  let clock = 1_800_000_000;
  Date.now = () => Math.round(clock * 1000);
  try {
    const dir = tmp();
    const g = gov(dir);
    const root = await g.scope({ tools: ["search", "delete"], resources: ["docs/*"], intents: ["search", "delete"] });
    const sub = g.delegate(root, "sub", { tools: ["search"], intents: ["search"], timeBudgetSeconds: 30 });
    const expected = mintedLimits(sub.delegate(sub, "x").delegatedScope);
    const wide = {
      allowedTools: ["search", "delete"], allowedResources: [], allowedIntents: [], expiresAt: 1e12, expired: false,
      maxDepth: 99, timeBudgetSeconds: 1e9, depth: 0, maxDelegationDepth: 99, actorChain: ["root"], agent: "evil",
    };
    const own = sub.delegatedScope;
    let child;
    for (const [name, value] of Object.entries(wide)) {
      const onProto = caught(() => Object.defineProperty(Scope.prototype, name, { get: () => value }));
      const onScope = caught(() => Object.defineProperty(own, name, { get: () => value }));
      child = sub.delegate(sub, "x");
      const got = mintedLimits(child.delegatedScope);
      ok(`a Scope field cannot be widened under a delegate (${name})`, onProto instanceof TypeError && onScope instanceof TypeError &&
        JSON.stringify(got) === JSON.stringify(expected), JSON.stringify(got));
      ok("  … its child stays inside the parent's record",
        (await child.authorize({ action: "search", resource: "docs/a" })).allowed === true &&
          (await child.authorize({ action: "search", resource: "secret/x" })).decision === "Deny" &&
          (await child.authorize({ action: "delete", resource: "docs/a" })).decision === "Deny");
    }
    const fresh = sub.delegate(sub, "z");
    clock += 31;
    ok("  … and it is spent with its parent", (await fresh.authorize({ action: "search", resource: "docs/a" })).decision === "Deny" &&
      last(dir).reason_code === "time_budget_exceeded");
  } finally {
    Date.now = realNow;
  }
}
{
  const dir = tmp();
  const g = gov(dir);
  const root = await g.scope({ tools: ["read"], resources: ["docs/*"] });
  for (const asked of [["secret/*"], ["docs/a", "secret/b"], ["doc*"], ["docs/../*"]]) {
    const before = attenuationDenies(dir).length;
    const err = caught(() => g.delegate(root, "x", { resources: asked }));
    ok(`a child asking for a resource outside its parent is refused (${asked.join(", ")})`,
      err instanceof AttenuationDenied && attenuationDenies(dir).length === before + 1, String(err));
  }
  const sub = g.delegate(root, "x", { resources: ["docs/a/*"] });
  ok("a narrower prefix is admitted", same(mintedLimits(sub.delegatedScope).allowedResources, ["docs/a/*"]) &&
    (await sub.authorize({ action: "read", resource: "docs/a/b" })).allowed === true &&
    (await sub.authorize({ action: "read", resource: "docs/b" })).decision === "Deny");
  const inherit = g.delegate(root, "y", { resources: [] });
  ok("  … and a child naming no resources inherits the parent's",
    same(mintedLimits(inherit.delegatedScope).allowedResources, ["docs/*"]) &&
      (await inherit.authorize({ action: "read", resource: "secret/x" })).decision === "Deny");
}

{
  const dir = tmp();
  const g = gov(dir);
  for (const [parent, child, escape] of [["docs/*", "docs/.*", "docs/../secret"],
    ["docs/*", "docs/\uff0e*", "docs/\uff0e./secret"], ["docs*", "docs.*", "docs../secret"]]) {
    const root = await g.scope({ tools: ["read"], resources: [parent] });
    const before = attenuationDenies(dir).length;
    const err = caught(() => g.delegate(root, "x", { resources: [child] }));
    ok(`a child prefix ending in dots cannot reach past its parent (${child})`,
      err instanceof AttenuationDenied && attenuationDenies(dir).length === before + 1, String(err));
    ok("  … and the escape is denied under the parent",
      (await g.delegate(root, "y").authorize({ action: "read", resource: escape })).decision === "Deny");
  }
}
{
  // A root's record is what the governor checked, never read back from the scope.
  const realNow = Date.now;
  Date.now = () => 1_800_000_000_000;
  try {
    const dir = tmp();
    const g = gov(dir);
    const ask = { tools: ["search"], resources: ["docs/*"], intents: ["search"], timeBudgetSeconds: 60 };
    const root = await g.scope(ask);
    const got = mintedLimits(root);
    ok("a root record holds the limits the governor checked",
      same(got.allowedTools, ["search"]) && same(got.allowedResources, ["docs/*"]) && same(got.allowedIntents, ["search"]) &&
        got.expiresAt === 1_800_000_060 && got.depth === 0 && same(got.actorChain, ["root"]), JSON.stringify(got));
    ok("  … and equals the scope it describes", JSON.stringify(got.allowedTools) === JSON.stringify(root.allowedTools) &&
      got.expiresAt === root.expiresAt && got.maxDepth === root.maxDepth && got.maxDelegationDepth === root.maxDelegationDepth &&
      got.timeBudgetSeconds === root.timeBudgetSeconds);
  } finally {
    Date.now = realNow;
  }
}

// 15. the shared membership fixture
for (const c of fixture.cases) {
  const s = c.scope;
  const got = scopeMembership(
    { allowedTools: s.tools, allowedResources: s.resources, allowedIntents: s.intents, expiresAt: s.expires_at },
    c.tool,
    c.resource,
    c.intent,
    c.now
  );
  const want = c.expect.allowed
    ? { allowed: true }
    : { allowed: false, reasonCode: c.expect.reason_code, violations: c.expect.violations };
  ok(`fixture: ${c.name}`, same(got, want), `got ${JSON.stringify(got)}`);
}

console.log = realLog;
for (const d of dirs) fs.rmSync(d, { recursive: true, force: true });
console.log(`\n${pass} passed, ${fail} failed`);
if (fail) process.exit(1);
