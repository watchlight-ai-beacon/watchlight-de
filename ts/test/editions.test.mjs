// @watchlight/sdk editions test — the capability table the package ships
// (dist/editions.json, built from ts/src/editions.json) is the same table the
// Python package ships (src/watchlight/_editions.json). Both are generated from
// docs/editions.yaml by scripts/gen_editions.py, whose --check proves they match
// the YAML; this proves the TypeScript build carries that same data.
import { createRequire } from "node:module";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import * as fs from "node:fs";
import * as os from "node:os";

const require = createRequire(import.meta.url);
const here = dirname(fileURLToPath(import.meta.url));
const { editions } = require("../dist/editions.js");
const shipped = JSON.parse(fs.readFileSync(join(here, "..", "dist", "editions.json"), "utf8"));
const python = JSON.parse(
  fs.readFileSync(join(here, "..", "..", "src", "watchlight", "_editions.json"), "utf8"),
);

let pass = 0, fail = 0;
const ok = (name, cond, detail = "") => {
  if (cond) { console.log(`  ✓ ${name}`); pass++; }
  else { console.log(`  ✗ ${name} ${detail}`); fail++; }
};

ok("dist/editions.json equals the Python package's copy",
  JSON.stringify(shipped) === JSON.stringify(python));
ok("the editions module exports the same table",
  JSON.stringify(editions) === JSON.stringify(python));
ok("schema is watchlight.editions/v1", editions.schema === "watchlight.editions/v1");
ok("the table has capabilities", Array.isArray(editions.capabilities) && editions.capabilities.length > 0);

const statuses = new Set(["included", "in_process", "not_included"]);
for (const cap of editions.capabilities) {
  ok(`${cap.id}: statuses are known`, statuses.has(cap.de.status) && statuses.has(cap.enterprise.status));
}

const rows = editions.capabilities.map((c) => c.report_row).filter((r) => r !== null);
ok("no report row is used twice", new Set(rows).size === rows.length);
for (const row of ["independent_enforcement", "runtime_containment", "fleet_wide_revocation", "signed_execution_evidence"]) {
  ok(`platform row ${row} is mapped`, rows.includes(row));
}

// The "Delegation attenuation" row says each of a sub-agent's calls is checked
// against its scope. Even under a policy that permits everything, a sub-agent
// scoped to "search" must be denied "book".
{
  const { Watchlight } = require("../dist/index.js");
  const auditDir = fs.mkdtempSync(join(os.tmpdir(), "wl-editions-"));
  try {
    const g = new Watchlight({ agent: "editions-probe", auditDir });
    g.allow("permit(principal, action, resource);", "permit-all");
    // The positive control first: a call outside the scope may invalidate it.
    const inside = g.delegate(await g.scope({ tools: ["search"] }), "child", { tools: ["search"] });
    const search = await inside.authorize({ action: "search", resource: "flight/1" });
    ok("delegation attenuation: a call inside the sub-agent's scope is allowed", search.decision === "Allow", `got ${search.decision}`);
    const child = g.delegate(await g.scope({ tools: ["search"] }), "child", { tools: ["search"] });
    const book = await child.authorize({ action: "book", resource: "flight/1" });
    ok("delegation attenuation: a call outside the sub-agent's scope is denied", book.decision === "Deny", `got ${book.decision}`);
  } finally {
    fs.rmSync(auditDir, { recursive: true, force: true });
  }
}

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
