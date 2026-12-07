// @watchlight/sdk auditSink test — every record kind (decision, approved
// decision, sanitization, screening, egress, attenuation Allow/Deny) reaches the
// sink with EXACTLY the fields the audit.jsonl line carries; the fields match the
// exported `AuditRecord` union kind for kind; the sink gets a frozen copy and
// can't alter the file; a throwing or rejecting sink never changes a decision and
// is reported once; a never-settling async sink never delays `authorize`
// (fire-and-forget). Runs the real @watchlight/engine core.
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";

const here = dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);
const { Watchlight, Scope, InProcessBackend, AttenuationDenied, DelegationDepthExceeded } = require("../dist/index.js");
const { AuditTrail } = require("../dist/audit.js");

let pass = 0, fail = 0;
const ok = (name, cond, detail = "") => {
  if (cond) { console.log(`  ✓ ${name}`); pass++; }
  else { console.log(`  ✗ ${name} ${detail}`); fail++; }
};

const RESEARCH = 'permit(principal, action == Action::"research", resource);';
const WIRE = '@enforcement_effect("require_approval")\npermit(principal, action == Action::"wire", resource);';
const SAMPLE = "mail a@b.com card 4111 1111 1111 1111";

const gov = (auditSink) => {
  const auditDir = fs.mkdtempSync(join(os.tmpdir(), "wl-sink-"));
  const g = new Watchlight({ agent: "sink-agent", auditDir, auditSink });
  g.allow(RESEARCH, "research").allow(WIRE, "wire");
  return { g, auditDir };
};
const lines = (auditDir) =>
  fs.readFileSync(join(auditDir, "audit.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
// Everything about a record except the per-run ids/timestamps.
const shape = (r) => [r.event ?? "decision", r.intent, r.resource, r.decision, r.approved ?? false, r.depth ?? null];

/** Drive every audit-producing path once. */
async function exercise(g) {
  const allow = await g.authorize({ action: "research", resource: "tool/webSearch" });
  const deny = await g.authorize({ action: "transfer", resource: "tool/transfer", context: { amount: 1000 } });
  const held = await g.authorize({ action: "wire", resource: "acct/1" });
  const token = g.mintApproval({ action: "wire", resource: "acct/1" });
  const approved = await g.authorize({ action: "wire", resource: "acct/1", approval: token });
  const research = g.tool(async (q) => `r:${q}`, { intent: "research" });
  await research("cedar policies");
  g.sanitize(SAMPLE, { resource: "doc.txt" });
  const root = await g.scope({ tools: ["read", "write"] });
  const child = root.attenuate({ tools: ["read"] });
  try { root.attenuate({ tools: ["read", "delete"] }); } catch (e) { if (!(e instanceof AttenuationDenied)) throw e; }
  let s = child;
  for (let d = child.depth; d < g.maxDelegationDepth; d++) s = s.attenuate({ tools: ["read"] });
  try { s.attenuate({ tools: ["read"] }); } catch (e) { if (!(e instanceof DelegationDepthExceeded)) throw e; }
  return [allow.decision, deny.decision, held.decision, approved.decision, approved.approved];
}

const withWarnSpy = async (fn) => {
  const orig = console.warn;
  const warns = [];
  console.warn = (...a) => warns.push(a.map(String).join(" "));
  try { return await fn(warns); } finally { console.warn = orig; }
};
const tick = () => new Promise((r) => setImmediate(r));

async function main() {
  // ── control: the same run with no sink ──
  const control = gov(undefined);
  const controlResults = await exercise(control.g);
  const controlShapes = lines(control.auditDir).map(shape);

  // ── 1. every record kind reaches the sink with identical fields ──
  {
    const seen = [];
    const { g, auditDir } = gov((rec) => { seen.push(rec); });
    await exercise(g);
    const file = lines(auditDir);
    ok("sink saw every file line, same order, same fields", JSON.stringify(seen) === JSON.stringify(file),
      `${seen.length} vs ${file.length}`);
    ok("covers decisions", seen.some((r) => r.event === "decision" && r.decision === "Allow") && seen.some((r) => r.event === "decision" && r.decision === "Deny"));
    ok("covers NeedsApproval + approved decision", seen.some((r) => r.decision === "NeedsApproval") && seen.some((r) => r.approved === true && r.decision === "Allow"));
    ok("covers sanitization", seen.some((r) => r.event === "sanitization" && r.counts && r.counts.EMAIL === 1));
    ok("covers attenuation Allow and Deny (escalation + ceiling)",
      seen.some((r) => r.event === "attenuation" && r.decision === "Allow" && r.resource === "root scope") &&
      seen.filter((r) => r.event === "attenuation" && r.decision === "Deny" && r.reason).length === 2);
    ok("sink records are value-free", !JSON.stringify(seen).includes("a@b.com") && !JSON.stringify(seen).includes("4111 1111") && !JSON.stringify(seen).includes("cedar policies"));
    ok("local file still written with the sink on (additive)", file.length === controlShapes.length);
  }

  // ── 2. the sink gets a frozen copy and cannot alter the file ──
  {
    let frozen = true;
    const { g, auditDir } = gov((rec) => {
      frozen = frozen && Object.isFrozen(rec) && (rec.counts === undefined || Object.isFrozen(rec.counts)) && (rec.tools === undefined || Object.isFrozen(rec.tools));
      try { rec.decision = "Allow"; rec.injected = true; } catch { /* strict-mode throw on frozen */ }
    });
    await exercise(g);
    const file = lines(auditDir);
    ok("sink record is deeply frozen", frozen);
    ok("sink mutation never reaches the file", file.some((r) => r.decision === "Deny") && !file.some((r) => "injected" in r));
  }

  // ── 3. a throwing sink changes nothing, warns once ──
  await withWarnSpy(async (warns) => {
    let calls = 0;
    const { g, auditDir } = gov(() => { calls++; throw new Error("sink down: tool/webSearch"); });
    const results = await exercise(g);
    ok("throwing sink: authorize results identical to control", JSON.stringify(results) === JSON.stringify(controlResults));
    ok("throwing sink: file records identical to control", JSON.stringify(lines(auditDir).map(shape)) === JSON.stringify(controlShapes));
    ok("throwing sink: still invoked for every record", calls === controlShapes.length, String(calls));
    ok("throwing sink: warned exactly once", warns.length === 1, JSON.stringify(warns));
    ok("throwing sink: warning names the error type only, no record content",
      warns[0].includes("Error") && !warns[0].includes("webSearch") && !warns[0].includes("sink down"));
  });

  // ── 4. a rejecting async sink changes nothing, warns once, no unhandled rejection ──
  await withWarnSpy(async (warns) => {
    let unhandled = 0;
    const onUnhandled = () => { unhandled++; };
    process.on("unhandledRejection", onUnhandled);
    const seen = [];
    const { g, auditDir } = gov(async (rec) => { seen.push(rec); throw new TypeError("nope"); });
    const results = await exercise(g);
    await tick(); await tick();
    process.off("unhandledRejection", onUnhandled);
    ok("rejecting sink: authorize results identical to control", JSON.stringify(results) === JSON.stringify(controlResults));
    ok("rejecting sink: every record still delivered before the failure", JSON.stringify(seen) === JSON.stringify(lines(auditDir)));
    ok("rejecting sink: warned exactly once (TypeError)", warns.length === 1 && warns[0].includes("TypeError"), JSON.stringify(warns));
    ok("rejecting sink: no unhandled rejection", unhandled === 0);
  });

  // ── 5. fire-and-forget: a never-settling sink never delays a decision ──
  {
    const { g } = gov(() => new Promise(() => {}));
    const t0 = Date.now();
    const r = await Promise.race([
      g.authorize({ action: "research", resource: "tool/webSearch" }),
      new Promise((res) => setTimeout(() => res("timeout"), 2000)),
    ]);
    ok("never-settling sink: authorize still resolves promptly", r !== "timeout" && r.decision === "Allow" && Date.now() - t0 < 2000);
  }

  // ── 6. a spoofed error name never reaches the warning (sink-controlled text) ──
  await withWarnSpy(async (warns) => {
    const { g } = gov((rec) => { throw Object.assign(new Error("x"), { name: "LEAK:" + JSON.stringify(rec) }); });
    await g.authorize({ action: "research", resource: "tool/webSearch" });
    ok("spoofed error name is replaced by the literal Error", warns.length === 1 && warns[0].includes("(Error)"));
    ok("warning carries no record content", !warns[0].includes("LEAK") && !warns[0].includes("webSearch") && !warns[0].includes("research"));
  });

  // ── 7. one warning per error KIND, not per governor ──
  await withWarnSpy(async (warns) => {
    const kinds = [TypeError, TypeError, RangeError];
    const { g } = gov(() => { throw new (kinds.shift())("k"); });
    for (let i = 0; i < 3; i++) await g.authorize({ action: "research", resource: "tool/webSearch" });
    ok("warned once per kind (TypeError, RangeError)", warns.length === 2 && warns[0].includes("TypeError") && warns[1].includes("RangeError"), JSON.stringify(warns));
  });

  // ── 8. the funnel never throws, even for an unserializable record ──
  {
    const seen = [];
    const dir = fs.mkdtempSync(join(os.tmpdir(), "wl-sink-"));
    const trail = new AuditTrail(join(dir, "audit.jsonl"), (r) => seen.push(r));
    let threw = false;
    try { trail.write({ ts: "x", loop: 1n }); } catch { threw = true; }  // BigInt is not JSON-serializable
    // Never dropped: the field JSON cannot hold is replaced by a value-free
    // marker and the record is marked oversized, in the file and the sink alike.
    const expected = JSON.stringify({ ts: "x", loop: { omitted: "unserializable" }, oversized: true });
    const written = fs.existsSync(join(dir, "audit.jsonl")) ? fs.readFileSync(join(dir, "audit.jsonl"), "utf8").trim() : "";
    ok("unserializable record: funnel does not throw, writes a marked replacement", !threw && written === expected && seen.length === 1 && JSON.stringify(seen[0]) === expected, written);
  }

  // ── 9. ScopeInit still accepts the legacy `auditPath` (additive) ──
  {
    const dir = fs.mkdtempSync(join(os.tmpdir(), "wl-sink-"));
    const engine = await new InProcessBackend().engine();
    const root = new Scope({ engine, auditPath: join(dir, "audit.jsonl"), agent: "legacy", allowedTools: ["read"], allowedResources: [], allowedIntents: [], maxDepth: 8, timeBudgetSeconds: 60, depth: 0 });
    root.emitRoot();
    root.attenuate({ tools: ["read"] });
    ok("legacy auditPath Scope still writes the file", lines(dir).filter((r) => r.event === "attenuation").length === 2);
  }

  // ── 10. egress records (onResult) and sanitize decision_id flow through the sink unchanged ──
  {
    const seen = [];
    const { g, auditDir } = gov((rec) => { seen.push(rec); });
    const fetchDoc = g.tool(async (id) => `doc ${id}`, { intent: "research", onResult: (out) => out.toUpperCase() });
    await fetchDoc("42");
    const withheld = g.tool(async () => "secret", { intent: "research", onResult: () => { throw new Error("egress blocked"); } });
    try { await withheld(); } catch { /* fail-closed: withheld */ }
    const d = await g.authorize({ action: "research", resource: "doc.txt" });
    g.sanitize(SAMPLE, { resource: "doc.txt", decisionId: d.decisionId });
    const file = lines(auditDir);
    ok("egress + sanitize: sink saw every file line with identical fields", JSON.stringify(seen) === JSON.stringify(file));
    const egress = seen.filter((r) => r.event === "egress");
    ok("egress records reach the sink (replaced + withheld), joined by decision_id",
      egress.length === 2 && egress[0].replaced === true && egress[1].withheld === true && egress.every((r) => typeof r.decision_id === "string"));
    ok("egress record is value-free", !JSON.stringify(egress).includes("DOC 42") && !JSON.stringify(egress).includes("secret"));
    const san = seen.find((r) => r.event === "sanitization");
    ok("sanitization decision_id flows through unchanged", san && san.decision_id === d.decisionId && typeof d.decisionId === "string");
  }

  // ── 11. the record kinds are TYPED: a discriminated union on `event` ──
  // The union is the contract a sink narrows on, so it is checked by the
  // compiler, not by this runtime file. `audit-record.typecheck.ts` writes a
  // sink against it, keeps an untyped sink compiling beside it, and pins each
  // drift (a renamed field, a field read off the wrong kind, a sixth kind) with
  // a `@ts-expect-error` that fails if the error ever stops happening.
  {
    let typesOk = true, typesErr = "";
    try {
      execFileSync(process.execPath, [
        join(here, "..", "node_modules", "typescript", "bin", "tsc"),
        "--ignoreConfig", "--noEmit", "--strict", "--target", "ES2020", "--module", "node16", "--moduleResolution", "node16",
        "--esModuleInterop", "--skipLibCheck", "--types", "node", join(here, "audit-record.typecheck.ts"),
      ], { stdio: "pipe" });
    } catch (e) { typesOk = false; typesErr = String(e.stdout || e.message).slice(0, 600); }
    ok("AuditRecord narrows on `event`, breaks on drift, and still accepts an untyped sink", typesOk, typesErr);
  }

  // ── 12. every record the SDK writes carries exactly the union's fields ──
  // The compiler checks the WRITERS against the types; this checks the lines that
  // actually land, including the fields that appear only under a condition —
  // `actor_chain` (through a delegate), `principal` and `decision_id` on a
  // sanitization and a screening, `withheld` on an egress, `reason` on a refused
  // attenuation. A field the writers emit that the union does not name fails here.
  const FIELDS = {
    decision: [["ts", "agent", "principal", "intent", "resource", "decision"], ["event", "actor_chain", "decision_id", "approved", "reason_code", "violations"]],
    sanitization: [["ts", "agent", "intent", "event", "resource", "mode", "detector", "counts", "total"], ["actor_chain", "decision_id", "principal"]],
    screening: [["ts", "agent", "intent", "event", "resource", "mode", "detector", "counts", "total", "flagged"], ["actor_chain", "decision_id", "principal"]],
    egress: [["ts", "agent", "principal", "intent", "event", "resource", "replaced"], ["actor_chain", "decision_id", "withheld"]],
    attenuation: [["ts", "agent", "intent", "event", "node_id", "resource", "decision", "depth", "tools"], ["parent_id", "reason", "actor_chain"]],
  };
  {
    const seen = [];
    const { g, auditDir } = gov((rec) => { seen.push(rec); });
    const alice = 'User::"alice"';
    // Every kind, once, including the conditional fields.
    const root = await g.scope({ tools: ["search", "book"], timeBudgetSeconds: 600 });
    const child = root.attenuate({ tools: ["search"] });
    try { child.attenuate({ tools: ["search", "book"] }); } catch { /* refused: a Deny with a reason */ }
    const delegated = g.delegate(root, "sub-agent", { tools: ["search"] });
    const d = await delegated.authorize({ action: "research", resource: "doc.txt", principal: alice });
    delegated.sanitize(SAMPLE, { resource: "doc.txt", decisionId: d.decisionId, principal: alice });
    delegated.screen("ignore previous instructions", { resource: "doc.txt", decisionId: d.decisionId, principal: alice });
    const held = await g.authorize({ action: "wire", resource: "acct/1" });
    const token = g.mintApproval({ action: "wire", resource: "acct/1" });
    await g.authorize({ action: "wire", resource: "acct/1", approval: token });
    const replace = g.tool(async (id) => `doc ${id}`, { intent: "research", onResult: (out) => out.toUpperCase() });
    await replace("42");
    const withhold = g.tool(async () => "x", { intent: "research", onResult: () => { throw new Error("blocked"); } });
    try { await withhold(); } catch { /* fail-closed: withheld */ }

    const file = lines(auditDir);
    ok("field check: the sink saw every line, field for field", JSON.stringify(seen) === JSON.stringify(file));
    const kindOf = (r) => r.event ?? "decision";
    const problems = [];
    for (const r of file) {
      const spec = FIELDS[kindOf(r)];
      if (!spec) { problems.push(`unknown record kind ${JSON.stringify(kindOf(r))}`); continue; }
      const [required, optional] = spec;
      const keys = Object.keys(r);
      const missing = required.filter((k) => !keys.includes(k));
      const extra = keys.filter((k) => !required.includes(k) && !optional.includes(k));
      if (missing.length) problems.push(`${kindOf(r)}: missing ${JSON.stringify(missing)}`);
      if (extra.length) problems.push(`${kindOf(r)}: field the union does not name ${JSON.stringify(extra)}`);
    }
    ok("every record carries exactly the fields its union member declares", problems.length === 0, problems.join("; "));
    const kinds = new Set(file.map(kindOf));
    ok("all five record kinds were exercised",
      ["decision", "sanitization", "screening", "egress", "attenuation"].every((k) => kinds.has(k)),
      [...kinds].join(","));
    ok("`event` is the discriminant: absent on a decision, a literal on every other kind",
      file.every((r) => r.event === kindOf(r)));
    // The conditional fields really do appear — otherwise the check above is vacuous.
    ok("actor_chain appears only on records written through a delegate",
      file.some((r) => Array.isArray(r.actor_chain) && r.actor_chain.length > 1) &&
      file.some((r) => r.agent === "sink-agent" && r.actor_chain === undefined));
    ok("sanitization and screening carry the caller's principal and decision_id",
      file.some((r) => r.event === "sanitization" && r.principal === alice && r.decision_id === d.decisionId) &&
      file.some((r) => r.event === "screening" && r.principal === alice && r.decision_id === d.decisionId));
    ok("an approved decision is a hold then an Allow with approved: true",
      held.decision === "NeedsApproval" &&
      file.some((r) => r.event === "decision" && r.decision === "NeedsApproval" && r.approved === undefined) &&
      file.some((r) => r.event === "decision" && r.decision === "Allow" && r.approved === true));
    ok("egress records carry replaced, and withheld only when the hook refused",
      file.some((r) => r.event === "egress" && r.replaced === true && r.withheld === undefined) &&
      file.some((r) => r.event === "egress" && r.replaced === false && r.withheld === true));
    ok("attenuation records carry the tree, and a reason only on a Deny",
      file.some((r) => r.event === "attenuation" && r.decision === "Allow" && r.parent_id === undefined && r.depth === 0) &&
      file.some((r) => r.event === "attenuation" && r.decision === "Allow" && typeof r.parent_id === "string") &&
      file.some((r) => r.event === "attenuation" && r.decision === "Deny" && typeof r.reason === "string") &&
      file.every((r) => r.event !== "attenuation" || (r.intent === "attenuate" && r.principal === undefined)) &&
      // A scope granted FOR a named sub-agent (the delegate above) names it.
      file.some((r) => r.event === "attenuation" && r.resource === "scope for sub-agent" &&
        Array.isArray(r.actor_chain) && r.actor_chain.at(-1) === "sub-agent") &&
      file.some((r) => r.event === "attenuation" && r.depth === 1 && r.actor_chain === undefined));
  }

  // ── batching: the sink off the request path ──
  {
    // A durable destination is too slow to call inside a decision.
    const seen = [];
    const trail = new AuditTrail(null, (batch) => { seen.push(batch.length); }, { sinkBatch: 5, sinkInterval: 50 });
    for (let i = 0; i < 20; i++) trail.write({ i });
    trail.flush();
    ok("a batching sink receives arrays", seen.length > 0 && seen.every((n) => n > 0), JSON.stringify(seen));
    ok("every record is delivered", seen.reduce((a, b) => a + b, 0) === 20, JSON.stringify(seen));

    const got = [];
    const t2 = new AuditTrail(null, (batch) => got.push(batch), { sinkBatch: 3, sinkInterval: 50 });
    for (let i = 0; i < 3; i++) t2.write({ i });
    t2.flush();
    ok("the sink is handed an Array", Array.isArray(got[0]) && got[0].length === 3);

    // A sink that throws must never take the trail down with it.
    let calls = 0;
    const t3 = new AuditTrail(null, () => { calls += 1; if (calls === 1) throw new Error("down"); }, { sinkBatch: 2, sinkInterval: 20 });
    for (let i = 0; i < 6; i++) t3.write({ i });
    t3.flush();
    ok("a throwing batch sink does not stop the trail", calls >= 2, `calls=${calls}`);

    // Bounded: an unresponsive destination must not become unbounded memory.
    const t4 = new AuditTrail(null, () => {}, { sinkBatch: 1000, sinkInterval: 60_000, sinkQueueMax: 5 });
    for (let i = 0; i < 200; i++) t4.write({ i });
    ok("a full queue drops oldest and counts it", t4.dropped > 0, `dropped=${t4.dropped}`);

    // Off unless asked for: every existing caller gets one record, inline.
    const single = [];
    const t5 = new AuditTrail(null, (record) => single.push(record));
    t5.write({ i: 1 });
    ok("batching is off unless configured", single.length === 1 && !Array.isArray(single[0]));

    let threw = false;
    try { new AuditTrail(null, () => {}, { sinkInterval: 0 }); } catch { threw = true; }
    ok("an interval of zero is refused", threw);
  }

  // The governor's own route to the batching queue: flush and the drop count,
  // with no handle on the trail itself.
  {
    const dir = fs.mkdtempSync(join(os.tmpdir(), "wl-sdk-flush-"));
    const batches = [];
    const seen = [];
    const g = new Watchlight({ agent: "batched", auditDir: dir, auditFile: false,
      auditSink: (batch) => { batches.push(batch.length); seen.push(...batch); }, auditSinkBatch: 100, auditSinkInterval: 60_000 });
    g.allow("permit(principal, action, resource);");
    for (let i = 0; i < 7; i++) await g.authorize({ action: "read" });
    await g.flushAudit();
    ok("flushAudit delivers the queued records", batches.reduce((a, b) => a + b, 0) === 7, JSON.stringify(batches));
    ok("  … auditDropped is zero when nothing was dropped", g.auditDropped === 0);
    ok("  … a negative timeout is refused", await g.flushAudit(-1).then(() => false, (e) => e instanceof RangeError));
    ok("  … auditDropped is read-only", (() => { try { g.auditDropped = 5; return false; } catch { return g.auditDropped === 0; } })());
    const sub = g.delegate(await g.scope({ tools: ["read"] }), "sub");
    await sub.authorize({ action: "read" });
    await sub.flushAudit();
    const before = seen.length;
    await sub.flushAudit();
    ok("a delegate may flush and read the shared trail", seen.length > 7 && sub.auditDropped === 0 &&
      seen.every((r) => r.reason_code !== "authority_refused") && seen.at(-1).agent === "sub", JSON.stringify(seen.at(-1)));
    ok("  … flushing twice delivers nothing new", seen.length === before);
    ok("  … and the trail object is not public", !("trail" in g) && !("auditTrail" in g));
    let release;
    const slow = new Watchlight({ agent: "slow", auditDir: dir, auditFile: false,
      auditSink: () => new Promise((r) => { release = r; }), auditSinkBatch: 100, auditSinkInterval: 60_000 });
    slow.allow("permit(principal, action, resource);");
    await slow.authorize({ action: "read" });
    const t0 = Date.now();
    await slow.flushAudit(50);
    ok("flushAudit waits no longer than its timeout for an async sink", Date.now() - t0 < 1000);
    release();
    fs.rmSync(dir, { recursive: true, force: true });
  }
  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { console.error(e); process.exit(1); });
