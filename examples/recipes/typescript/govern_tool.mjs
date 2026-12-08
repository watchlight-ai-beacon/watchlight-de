// Fail-closed authorization, delegation limits and a value-free audit trail
// for a Node or TypeScript agent, with @watchlight/sdk.
//
//     npm install @watchlight/sdk
//     node examples/recipes/typescript/govern_tool.mjs
//
// In your code, import from the package:
//
//     import { Watchlight, Denied, AttenuationDenied } from "@watchlight/sdk";
//
// This file loads the installed package, or this repository's build
// (cd ts && npm ci && npm run build), so it runs from a clone.
//
// What it shows:
//
// 1. Policies that permit two tools; everything else is denied.
// 2. An allowed tool runs; a denied tool throws Denied and its body never runs.
// 3. A sub-agent created with delegate: it may call only the tools its scope
//    grants, its calls carry the delegation chain for policies to read, and a
//    child scope can never be wider than its parent's (AttenuationDenied).
// 4. The value-free audit trail.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

// The installed package, or this repository's build when the package itself
// is not installed. Any other error, such as a missing dependency of an
// installed package, is raised as it is.
let sdk;
try {
  sdk = await import("@watchlight/sdk");
} catch (e) {
  const missing = e?.code === "ERR_MODULE_NOT_FOUND" && String(e.message).startsWith("Cannot find package '@watchlight/sdk'");
  if (!missing) throw e;
  sdk = await import(new URL("../../../ts/dist/index.js", import.meta.url).href);
}
const { Watchlight, Denied, AttenuationDenied } = sdk;

/** The tool bodies that actually ran, to prove a denied body never runs. */
const RAN = [];

const auditDir = mkdtempSync(join(tmpdir(), "wl-recipe-"));

// [start:governor]
// One governor per policy set. `agent` names the agent on every record.
// A governor with no policies denies every call.
const govern = new Watchlight({ agent: "research-agent", auditDir });
// [end:governor]

// [start:policy]
// govern.tool asks for Action::"<intent>" on Resource::"tool/<function name>".
// The SDK sets context.actor (the agent making the call) and
// context.actor_chain (the delegation chain, root first); a caller cannot
// set or change either.
govern.allow(
  'permit(principal, action == Action::"search", resource == Resource::"tool/search_docs") ' +
    'when { context.actor_chain.contains("research-agent") };',
  "search-docs",
);
govern.allow(
  'permit(principal, action == Action::"report", resource == Resource::"tool/send_report") ' +
    'when { context.actor == "research-agent" };',
  "send-report-root-only",
);
await govern.ready(); // compile now: a policy that does not compile throws here
assert.ok(govern.hasPolicies);
// [end:policy]

// [start:tools]
// govern.tool wraps a function and returns an async function. Name the
// function: its name is the tool in the resource (tool/<name>).
const searchDocs = govern.tool(function search_docs(query) {
  RAN.push("search_docs");
  return "3 matching documents";
}, { intent: "search" });

const sendReport = govern.tool(function send_report(recipient) {
  RAN.push("send_report");
  return "report sent";
}, { intent: "report" });

// Governed, but no policy permits it.
const deleteRecords = govern.tool(function delete_records(table) {
  RAN.push("delete_records");
  return "deleted";
}, { intent: "delete" });
// [end:tools]

// [start:run]
console.log("ALLOW", await searchDocs("quarterly revenue"));
console.log("ALLOW", await sendReport("finance"));
try {
  await deleteRecords("customers");
  throw new Error("delete_records must be denied");
} catch (denied) {
  if (!(denied instanceof Denied)) throw denied;
  // denied.message: watchlight denied intent 'delete' on tool/delete_records: not authorized
  console.log("DENY ", denied.message);
}
assert.ok(!RAN.includes("delete_records"), "a denied tool body must never run");
// [end:run]

// [start:delegate]
// A sub-agent under a root scope. Its records carry
// actor_chain = ["research-agent", "summarizer"].
const root = await govern.scope({ tools: ["search_docs", "send_report"] });
const summarizer = govern.delegate(root, "summarizer", { tools: ["search_docs"] });

// A delegated governor checks each tool's function name against its scope
// before the policy, so the sub-agent's tools keep the names it grants.
const summarizerSearch = summarizer.tool(function search_docs(query) {
  RAN.push("summarizer_search");
  return "2 matching documents";
}, { intent: "search" });
const summarizerReport = summarizer.tool(function send_report(recipient) {
  RAN.push("summarizer_report");
  return "report sent";
}, { intent: "report" });

console.log("ALLOW summarizer", await summarizerSearch("revenue summary"));

// A child can never hold more than its parent: widening is refused.
try {
  govern.delegate(summarizer, "mailer", { tools: ["send_report"] });
  throw new Error("a wider child scope must be refused");
} catch (refused) {
  if (!(refused instanceof AttenuationDenied)) throw refused;
  console.log("DENY  mailer scope", refused.violations);
}

// Outside the sub-agent's scope: denied before the policy is asked, and the
// sub-agent is invalidated, so every later call through it is denied too.
try {
  await summarizerReport("finance");
  throw new Error("send_report must be denied for the sub-agent");
} catch (denied) {
  if (!(denied instanceof Denied)) throw denied;
  console.log("DENY  summarizer", denied.message);
}
assert.ok(!RAN.includes("summarizer_report"), "the sub-agent's denied call must never run");
// [end:delegate]

// [start:audit]
// One JSON object per decision and per scope, never an argument value.
// Pass auditSink to also send every record to your own store.
const auditFile = join(auditDir, "audit.jsonl");
for (const line of readFileSync(auditFile, "utf8").split("\n").filter(Boolean)) {
  const record = JSON.parse(line);
  console.log("AUDIT", record.event, record.agent, record.resource, record.decision);
}
assert.ok(!readFileSync(auditFile, "utf8").includes("quarterly revenue"), "no argument value is recorded");
// [end:audit]

assert.deepEqual(RAN, ["search_docs", "send_report", "summarizer_search"]);
