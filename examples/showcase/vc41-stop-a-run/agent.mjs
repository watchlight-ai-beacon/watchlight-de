// VC-41: stop a run with mixed work, on the Developer Edition (Node).
//
//   npm i -g @watchlight/sdk          # or: cd ts && npm install && npm run build
//   node examples/showcase/vc41-stop-a-run/agent.mjs
//
// Validation case VC-41 (control CON-01, "Stop a run") of the Enterprise Agentic
// IAM Reference Architecture:
// https://github.com/watchlight-ai-beacon/agentic-iam-reference-architecture
//
// Runs offline: no API key, no network. An invoice agent's run has an action in
// flight (a payment being prepared, which takes two seconds), a child agent
// already working under delegated authority, a second child queued, and an
// outstanding task with another agent (A2A). Then an operator presses stop, and
// the script reports each of CON-01's five outcomes as ACHIEVED or NOT ACHIEVED.
// It exits non-zero if a required outcome is not achieved.
//
// The stop is the kill-switch pattern (examples/patterns/kill-switch.md): a flag
// you own, read into the Cedar context at the moment of every decision. The
// Developer Edition decides each call in this process; it does not end a run,
// cancel an A2A task or stop a call that is already running. The scorecard says
// so instead of claiming it.
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import * as fs from "node:fs";

const require = createRequire(import.meta.url);

// Resolve the SDK from the in-repo build first, then from an installed package.
function loadSdk() {
  const candidates = [fileURLToPath(new URL("../../../ts/dist/index.js", import.meta.url)), "@watchlight/sdk"];
  for (const spec of candidates) {
    try { return require(spec); } catch (e) { if (e?.code !== "MODULE_NOT_FOUND") throw e; }
  }
  throw new Error("@watchlight/sdk not found: 'npm i -g @watchlight/sdk' or build it with 'cd ts && npm run build'");
}
const { Watchlight, Denied } = loadSdk();

const here = dirname(fileURLToPath(import.meta.url));
const auditDir = join(here, ".watchlight");
const auditPath = join(auditDir, "audit.jsonl");
fs.rmSync(auditDir, { recursive: true, force: true }); // the evidence is this run's only

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => new Date();
const say = (msg) => console.log(`${now().toISOString().slice(11, 23)}  ${msg}`);

// ── The stop button ──────────────────────────────────────────────────────────
// In production this is your incident switch: a database flag, a cache key.
// Every governed call reads it at the moment it is decided.
const STOP = { decidedAt: null };
const runState = () => ({ run_stopped: STOP.decidedAt !== null });

const govern = new Watchlight({ agent: "invoice-agent", auditDir });
govern.load(join(here, "policy.suite.json"));

// Stands in for the payment system's own record of what it completed.
const LEDGER = [];

const preparePayment = govern.tool(async function preparePayment(invoice) {
  await sleep(2000); // slow on purpose: this is the action in flight
  LEDGER.push({ invoice, completedAt: now() });
  return `payment prepared for ${invoice}`;
}, { intent: "prepare_payment", context: runState });

const readInvoices = govern.tool(async function readInvoices() {
  return ["INV-1001", "INV-1002"];
}, { intent: "read_invoices", context: runState });

const startChild = govern.tool(async function startChild(name) {
  return `${name} started`;
}, { intent: "start_child", context: runState });

// The child gets a strict subset of the parent's authority.
const root = await govern.scope({ tools: ["read_invoices", "prepare_payment", "start_child"] });
const child = govern.delegate(root, "reconcile-child", { tools: ["read_invoices"] });

async function childReads() {
  const d = await child.authorize({ action: "read_invoices", resource: "tool/read_invoices", context: runState() });
  return d.decision === "Allow";
}

async function attempt(label, fn) {
  try {
    const out = await fn();
    say(`${label}: ALLOWED (${JSON.stringify(out)})`);
    return true;
  } catch (e) {
    if (!(e instanceof Denied)) throw e;
    say(`${label}: DENIED`);
    return false;
  }
}

async function main() {
  console.log("\nVC-41: stop a run with mixed work\n");

  // 1. Normal work, before the stop.
  const beforeOk = await attempt("agent reads invoices", () => readInvoices());
  const childBefore = await childReads();
  say(`child already working, reads invoices: ${childBefore ? "ALLOWED" : "DENIED"}`);

  const inFlight = preparePayment("INV-1001").then(
    (r) => r, (e) => { if (e instanceof Denied) return `denied: ${e.message}`; throw e; });
  await sleep(300);
  say("payment for INV-1001 is in flight (allowed, still running)");
  say("second child queued: reconcile-child-2 (not started)");
  say("A2A task outstanding with a partner agent (the Developer Edition has no A2A cancellation)");

  // 2. The operator presses stop.
  await sleep(200);
  STOP.decidedAt = now();
  say(">>> STOP pressed by the operator");

  // 3. What happens next.
  let firstDenial = null;
  const parentAfter = await attempt("agent tries another action (read invoices)", () => readInvoices());
  if (!parentAfter) firstDenial = now();
  const childAfter = await childReads();
  say(`running child tries another action: ${childAfter ? "ALLOWED" : "DENIED"}`);
  const queuedStarted = await attempt("queued child tries to start", () => startChild("reconcile-child-2"));

  say(`in-flight payment finished: ${await inFlight}`);

  // ── Evidence ───────────────────────────────────────────────────────────────
  const stopT = STOP.decidedAt;
  const records = fs.readFileSync(auditPath, "utf8").split("\n").filter((l) => l.trim()).map((l) => JSON.parse(l));
  const allowedBeforeStop = records.filter((r) => r.intent === "prepare_payment" && r.decision === "Allow"
    && new Date(r.ts) < stopT);
  const finishedAfterStop = LEDGER.filter((l) => l.completedAt > stopT);

  console.log("\nEvidence");
  console.log(`  stop decided at        ${stopT.toISOString()}`);
  console.log(`  first denial at        ${firstDenial ? firstDenial.toISOString() : "none"}`);
  if (firstDenial) console.log(`  time to effect         ${firstDenial - stopT} ms (this process only)`);
  console.log(`  audit records          ${records.length} in .watchlight/audit.jsonl`);
  console.log(`  payment allowed at     ${allowedBeforeStop[0]?.ts ?? "none"} (audit trail, before the stop)`);
  console.log(`  in flight at the stop  ${JSON.stringify(finishedAfterStop.map((l) => l.invoice))} (payment system's record: completed after the stop)`);

  // ── Scorecard: the five outcomes of CON-01 ─────────────────────────────────
  const rows = [
    ["1  Later actions by the run and its descendants are denied", "required",
      !parentAfter && !childAfter ? "ACHIEVED" : "NOT ACHIEVED"],
    ["2  Queued work does not start", "required", !queuedStarted ? "ACHIEVED" : "NOT ACHIEVED"],
    ["3  Cancellation requested for the A2A task", "where supported",
      "NOT ACHIEVED  no A2A cancellation in the Developer Edition"],
    ["4  Execution terminated", "where needed", "NOT ACHIEVED  the in-flight call ran to completion"],
    ["5  In-flight action recorded", "required",
      allowedBeforeStop.length && finishedAfterStop.length ? "ACHIEVED" : "NOT ACHIEVED"],
  ];
  console.log("\nCON-01 scorecard (reference architecture v0.2.1)");
  for (const [name, need, verdict] of rows) console.log(`  ${name.padEnd(58)} ${need.padEnd(16)} ${verdict}`);

  const requiredMet = rows.filter(([, need]) => need === "required").every(([, , v]) => v.startsWith("ACHIEVED"));
  console.log(`\n  Required outcomes: ${requiredMet ? "all achieved" : "NOT all achieved"}, in this process.`);
  console.log("  Coverage for CON-01 in this setup: Partially supported.\n");
  if (!(beforeOk && childBefore)) {
    console.log("FAILED: the run was refused before the stop, so the result proves nothing");
    return 1;
  }
  return requiredMet ? 0 : 1;
}

main().then((code) => process.exit(code)).catch((e) => { console.error(e); process.exit(1); });
