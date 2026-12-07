// `watchlight test --ci` in the Node lane: the evidence schema and validator,
// the digest, deterministic ids, exit codes and the canary. Uses the same
// fixtures as the Python lane (tests/fixtures/ci and tests/fixtures/evidence).
import { createRequire } from "node:module";
import { join, dirname } from "node:path";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";

const require = createRequire(import.meta.url);
const ev = require("../dist/evidence.js");
const { parseTomlSubset, pyprojectHasWatchlightTable } = require("../dist/ci.js");
const HERE = dirname(new URL(import.meta.url).pathname);
const CLI = join(HERE, "..", "dist", "cli.js");
const REPO = join(HERE, "..", "..");
const PROJECT = join(REPO, "tests", "fixtures", "ci", "project");
const EVIDENCE = join(REPO, "tests", "fixtures", "evidence");
const CANARY = "WLCANARY9f3ee1d0";

let pass = 0, fail = 0;
const ok = (name, cond, detail = "") => {
  if (cond) { console.log(`  ✓ ${name}`); pass++; }
  else { console.log(`  ✗ ${name} ${detail}`); fail++; }
};

const made = [];
function project() {
  const dir = fs.mkdtempSync(join(os.tmpdir(), "wl-ci-"));
  made.push(dir);
  fs.cpSync(PROJECT, dir, { recursive: true });
  return dir;
}
function run(dir, args = [], env = {}) {
  const r = spawnSync(process.execPath, [CLI, "test", ...args], {
    cwd: dir, encoding: "utf8", env: { ...process.env, ...env },
  });
  return { code: r.status, out: r.stdout, err: r.stderr };
}
const evidenceOf = (dir) => JSON.parse(fs.readFileSync(join(dir, ".watchlight/ci/watchlight-evidence.json"), "utf8"));
const suiteOf = (dir) => JSON.parse(fs.readFileSync(join(dir, "policies/suite.json"), "utf8"));
const writeSuite = (dir, s) => fs.writeFileSync(join(dir, "policies/suite.json"), JSON.stringify(s));
const load = (name) => JSON.parse(fs.readFileSync(join(EVIDENCE, name), "utf8"));

console.log("schema");
ok("valid file passes", ev.schemaErrors(load("valid.json")).length === 0);
for (const [name, want] of [
  ["invalid-pass-with-configured-basis.json", "status"],
  ["invalid-unknown-detail-code.json", "detail_code"],
  ["invalid-missing-digest.json", "digest"],
]) {
  const errs = ev.schemaErrors(load(name));
  ok(`${name} fails`, errs.some((e) => e.includes(want)), JSON.stringify(errs));
}
{
  const schema = ev.loadSchema();
  const codes = schema.$defs.item.properties.detail_code.enum;
  ok("detail codes match the templates", JSON.stringify([...codes].sort()) === JSON.stringify(Object.keys(ev.DETAIL_TEMPLATES).sort()));
  ok("packaged schema equals the published one",
    fs.readFileSync(join(HERE, "..", "src", "evidence-v1.json"), "utf8") === fs.readFileSync(join(REPO, "schemas", "evidence-v1.json"), "utf8"));
}

console.log("digest");
{
  const raw = fs.readFileSync(join(EVIDENCE, "valid.json"));
  ok("digest recomputes (and matches the Python lane)", ev.verifyDigest(raw) && ev.computeDigest(load("valid.json")) === load("valid.json").digest);
  const at = raw.indexOf('"subject": "') + '"subject": "'.length;
  const edited = Buffer.from(raw);
  edited[at] = edited[at] === 0x5a ? 0x59 : 0x5a;
  ok("one-byte edit fails verification", !ev.verifyDigest(edited));
}

console.log("exit codes");
{
  const dir = project();
  const r = run(dir, ["--ci"]);
  ok("exit 0 on a passing project", r.code === 0, r.err);
  const doc = evidenceOf(dir);
  ok("evidence validates", ev.schemaErrors(doc).length === 0);
  ok("summary says hashed, not signed", r.out.includes("hashed, not signed"));
  ok("junit written", fs.readFileSync(join(dir, ".watchlight/ci/watchlight-junit.xml"), "utf8").includes('<testsuites name="watchlight"'));
  const again = (run(dir, ["--ci"]), evidenceOf(dir));
  ok("ids identical across runs", JSON.stringify(doc.items.map((i) => i.id)) === JSON.stringify(again.items.map((i) => i.id)));
  ok("--strict with no detector → 1", run(dir, ["--ci", "--strict"]).code === 1);
  const mc = run(dir, ["--ci", "--min-coverage", "90"]);
  ok("--min-coverage with no detector: exit 0 and a note", mc.code === 0 && mc.out.includes("--min-coverage was not applied"));
  ok("bad --min-coverage → 2", run(dir, ["--ci", "--min-coverage", "120"]).code === 2);
  ok("no --ci → 2", run(dir, []).code === 2);
  ok("missing --config → 2", run(dir, ["--ci", "--config", "missing.toml"]).code === 2);
}
{
  const dir = project();
  const s = suiteOf(dir);
  s.tests[1].expect = "Allow";
  writeSuite(dir, s);
  ok("exit 1 on a failed case", run(dir, ["--ci"]).code === 1);
}
{
  const dir = project();
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuitez = ["policies/suite.json"]\n');
  const r = run(dir, ["--ci"]);
  ok("exit 2 on a config error", r.code === 2 && r.err.includes("unknown key 'suitez'"));
  ok("nothing written on exit 2", !fs.existsSync(join(dir, ".watchlight/ci/watchlight-evidence.json")));
}
{
  const dir = project();
  fs.writeFileSync(join(dir, "pyproject.toml"), "[tool.watchlight]\nstrict = true\n");
  ok("exit 2 on [tool.watchlight] in pyproject.toml", run(dir, ["--ci"]).code === 2);
}

console.log("canary");
{
  const dir = project();
  const s = suiteOf(dir);
  s.tests[0].context = { amount: 100, note: CANARY };
  s.tests[2].principal = `User::"${CANARY}"`;
  s.tests[2].expect = "Deny";
  s.tests.push({ action: "refund", principal: `User::"${CANARY}"`, context: { amount: 900, memo: CANARY }, expect: "Deny" });
  writeSuite(dir, s);
  const pf = join(dir, "policies/policy.json");
  fs.writeFileSync(pf, fs.readFileSync(pf, "utf8").replace("refunds up to the limit", `refunds ${CANARY}`));
  fs.writeFileSync(join(dir, "watchlight.toml"), `# ${CANARY}\n[test]\nsuites = ["policies/suite.json"]\n`);
  const r = run(dir, ["--ci"], { WL_TEST_SECRET: CANARY, [CANARY]: "1" });
  ok("canary run fails on the failing case", r.code === 1, r.err);
  const evText = fs.readFileSync(join(dir, ".watchlight/ci/watchlight-evidence.json"), "utf8");
  const junit = fs.readFileSync(join(dir, ".watchlight/ci/watchlight-junit.xml"), "utf8");
  ok("canary absent from evidence", !evText.includes(CANARY));
  ok("canary absent from junit", !junit.includes(CANARY));
}

console.log("config");
{
  const t = parseTomlSubset('[test]\nsuites = [\n "a.json", # c\n \'b.json\',\n]\nmin_coverage = 80.5\nstrict = true\n');
  ok("toml subset parses", JSON.stringify(t.test) === JSON.stringify({ suites: ["a.json", "b.json"], min_coverage: 80.5, strict: true }));
  let threw = 0;
  for (const bad of ['[test]\nx = 1\nx = 2\n', '[test]\nx = """a"""\n', '[test]\nx = {a = 1}\n', '[test]\n[test]\n']) {
    try { parseTomlSubset(bad); } catch { threw++; }
  }
  ok("toml subset refuses what it does not support", threw === 4);
  ok("pyproject detection", pyprojectHasWatchlightTable("[tool.watchlight]\n") && !pyprojectHasWatchlightTable("[tool.watchlightish]\n"));
}

for (const dir of made) fs.rmSync(dir, { recursive: true, force: true });
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
