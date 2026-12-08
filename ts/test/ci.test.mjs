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
const { parseTomlSubset, pyprojectHasWatchlightTable, junitXml } = require("../dist/ci.js");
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
  const tested = doc.items.filter((i) => i.basis === "tested");
  ok("tested caveat names no static scan in this lane",
    tested.length > 0 && tested.every((i) => i.caveat === "decided by the Watchlight engine with this project's policies"));
  ok("a Node run writes only suite items", doc.items.every((i) => ["policy_regression", "approval_requirement"].includes(i.category)),
    JSON.stringify([...new Set(doc.items.map((i) => i.category))]));
  ok("summary says hashed, not signed", r.out.includes("hashed, not signed"));
  ok("junit written", fs.readFileSync(join(dir, ".watchlight/ci/watchlight-junit.xml"), "utf8").includes('<testsuites name="watchlight"'));
  const again = (run(dir, ["--ci"]), evidenceOf(dir));
  ok("ids identical across runs", JSON.stringify(doc.items.map((i) => i.id)) === JSON.stringify(again.items.map((i) => i.id)));
  const st = run(dir, ["--ci", "--strict"]);
  ok("--strict is refused: this lane has no scanner → 2",
    st.code === 2 && st.err.includes("no scanner") && st.err.includes("Python CLI"), st.err);
  ok("--no-strict is accepted", run(dir, ["--ci", "--no-strict"]).code === 0);
  const mc = run(dir, ["--ci", "--min-coverage", "90"]);
  ok("--min-coverage is refused: this lane cannot measure coverage → 2",
    mc.code === 2 && mc.err.includes("cannot measure coverage"), mc.err);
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

console.log("review regressions");
{
  // min_coverage in the config is refused too (exit 2), never silently ignored.
  const dir = project();
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nmin_coverage = 100\n');
  const r = run(dir, ["--ci"]);
  ok("min_coverage in watchlight.toml → 2", r.code === 2 && r.err.includes("cannot measure coverage"), r.err);
  ok("nothing written when min_coverage is refused", !fs.existsSync(join(dir, ".watchlight/ci/watchlight-evidence.json")));
}
{
  // A mistyped scan path is a config error.
  const dir = project();
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nscan = ["scr"]\n');
  const r = run(dir, ["--ci"]);
  ok("missing scan path → 2", r.code === 2 && r.err.includes("scan path 'scr' does not exist"), r.err);
  fs.symlinkSync(join(dir, "src"), join(dir, "linked"));
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nscan = ["linked"]\n');
  const r2 = run(dir, ["--ci"]);
  ok("symlinked scan path → 2", r2.code === 2 && r2.err.includes("symlink"), r2.err);
}
{
  // Exclude entries: the same rule as the Python lane. One that matches
  // nothing is a configured item and one summary line, not an error.
  const dir = project();
  fs.mkdirSync(join(dir, "src/agent/scripts"), { recursive: true });
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nscan = ["src"]\nexclude = ["scripts", "nope/x", "scripts"]\n');
  const r = run(dir, ["--ci"]);
  ok("bare exclude below the top → 0", r.code === 0, r.err);
  ok("unmatched excludes named in one summary line",
    r.out.includes("  exclude: 'scripts', 'nope/x' match(es) nothing in this checkout"), r.out);
  const unmatched = JSON.parse(fs.readFileSync(join(dir, ".watchlight/ci/watchlight-evidence.json"), "utf8"))
    .items.filter((i) => i.detail_code === "exclude_unmatched")
    .map((i) => [i.source, i.basis, i.status, i.basis_refs.rule].join(" "));
  ok("unmatched excludes are configured exclude_unmatched items", JSON.stringify(unmatched) === JSON.stringify([
    "nope/x configured not_run scan.config_exclude_unmatched",
    "scripts configured not_run scan.config_exclude_unmatched",
  ]), JSON.stringify(unmatched));
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nscan = ["src"]\nexclude = ["src"]\n');
  const r2 = run(dir, ["--ci"]);
  ok("exclude removing a scan path → 2", r2.code === 2 && r2.err.includes("removes the scan path 'src'"), r2.err);
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nscan = ["src"]\nexclude = ["src/agent/scripts"]\n');
  ok("path exclude that matches → 0", run(dir, ["--ci"]).code === 0);
}
{
  // strict = true in the config is refused too, and nothing is written.
  const dir = project();
  fs.writeFileSync(join(dir, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nstrict = true\n');
  const r = run(dir, ["--ci"]);
  ok("strict = true in watchlight.toml → 2", r.code === 2 && r.err.includes("no scanner"), r.err);
  ok("nothing written when strict is refused", !fs.existsSync(join(dir, ".watchlight/ci/watchlight-evidence.json")));
  ok("--no-strict overrides strict = true", run(dir, ["--ci", "--no-strict"]).code === 0);
}
{
  // Report writes never follow a committed symlink.
  const dir = project();
  const victim = join(fs.mkdtempSync(join(os.tmpdir(), "wl-victim-")), "victim.txt");
  made.push(dirname(victim));
  fs.writeFileSync(victim, "untouched\n");
  fs.mkdirSync(join(dir, ".watchlight/ci"), { recursive: true });
  fs.symlinkSync(victim, join(dir, ".watchlight/ci/watchlight-junit.xml"));
  const r = run(dir, ["--ci"]);
  ok("symlinked report file → 2", r.code === 2 && r.err.includes("symlink"), r.err);
  ok("symlink target untouched", fs.readFileSync(victim, "utf8") === "untouched\n");
  ok("evidence not written beside a symlinked junit", !fs.existsSync(join(dir, ".watchlight/ci/watchlight-evidence.json")));
  const dir2 = project();
  const elsewhere = fs.mkdtempSync(join(os.tmpdir(), "wl-out-"));
  made.push(elsewhere);
  fs.symlinkSync(elsewhere, join(dir2, ".watchlight"));
  ok("symlinked out directory component → 2", run(dir2, ["--ci"]).code === 2);
  ok("nothing written through the symlinked directory", fs.readdirSync(elsewhere).length === 0);
  const dir3 = project();
  fs.writeFileSync(join(dir3, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\nout = "../escape"\n');
  ok("config out outside the root → 2", run(dir3, ["--ci"]).code === 2);
  const abs = fs.mkdtempSync(join(os.tmpdir(), "wl-abs-"));
  made.push(abs);
  fs.writeFileSync(join(dir3, "watchlight.toml"), '[test]\nsuites = ["policies/suite.json"]\n');
  ok("--out may point outside the root", run(dir3, ["--ci", "--out", abs]).code === 0
    && fs.existsSync(join(abs, "watchlight-evidence.json")));
}
{
  // Keys such as `constructor` and `toString` are not schema properties.
  const errs = ev.schemaErrors(load("invalid-prototype-keys.json"));
  ok("prototype-named keys are refused", errs.some((e) => e.includes(".constructor")) && errs.some((e) => e.includes("$.toString")), JSON.stringify(errs));
  let threw = false;
  try { parseTomlSubset('[test]\nconstructor = 1\nconstructor = 2\n'); } catch { threw = true; }
  ok("toml duplicate prototype-named key refused", threw);
  ok("toml prototype-named key is an own key only", JSON.stringify(Object.keys(parseTomlSubset("[test]\n").test)) === "[]");
}
{
  // A trailing newline or a credential-shaped string is never a name.
  ok("name with a trailing newline refused", ev.safeName("ok\n", "fb") === "fb");
  ok("credential-shaped name refused", ev.safeName("https://user:pw@host", "fb") === "fb" && ev.safeName("user@host://x", "fb") === "fb");
  ok("plain name kept", ev.safeName("refund (large)", "fb") === "refund (large)");
  const dir = project();
  const s = suiteOf(dir);
  s.tests[0].name = "small refund allows\n";
  writeSuite(dir, s);
  ok("fixture named with a newline still runs", run(dir, ["--ci"]).code === 0);
  ok("its name falls back to the fixture id", evidenceOf(dir).items.some((i) => i.subject === "fixture-0"));
}
{
  // An engine error on a fixture is one line and exit 2, never a stack trace.
  const dir = project();
  const s = suiteOf(dir);
  s.tests[0].principal = "PRINCIPAL\u0000bad";
  s.tests[0].context = { token: { __entity: "CTXVALUE" } };
  writeSuite(dir, s);
  const r = run(dir, ["--ci"]);
  ok("engine refusal → 2", r.code === 2, r.err);
  ok("no stack trace", !/\n\s+at /.test(r.err) && r.err.trim().split("\n").length === 1, r.err);
  ok("no fixture value in the message", !r.err.includes("PRINCIPAL") && !r.err.includes("CTXVALUE"), r.err);
}
{
  // pyproject.toml forms, and bytes that are not UTF-8.
  for (const t of ['[tool."watchlight"]\nx=1', 'tool = {watchlight = {x = 1}}', '[tool]\n"watchlight" = {x=1}',
    "[tool . watchlight]", "[tool.'watchlight']", "[tool]\nwatchlight.x = 1", "tool.watchlight.x = 1"]) {
    ok(`pyproject form ${JSON.stringify(t)} detected`, pyprojectHasWatchlightTable(t));
  }
  for (const t of ['[tool."watch\\u006cight"]\nx = 1\n', '[tool]\n"watch\\u006cight" = {x = 1}\n',
    'tool."watch\\u006cight".x = 1\n', '[ tool.  "watchlight" ]\n', 'tool = { other = 1, watchlight = { x = 1 } }\n',
    'tool = {"watch\\U0000006cight" = 1}\n']) {
    ok(`pyproject escaped or spaced form ${JSON.stringify(t)} detected`, pyprojectHasWatchlightTable(t));
  }
  ok("an invalid escape in a key is not read as watchlight", !pyprojectHasWatchlightTable('[tool."watch\\qlight"]\n'));
  ok("pyproject look-alikes ignored", !pyprojectHasWatchlightTable('[project]\nname = "watchlight"\n')
    && !pyprojectHasWatchlightTable("[tool.ruff]\nwatchlight = 1\n"));
  const dir = project();
  fs.writeFileSync(join(dir, "pyproject.toml"), Buffer.from([0x5b, 0x74, 0xff, 0xfe, 0x5d, 0x0a]));
  ok("pyproject.toml that is not UTF-8 → 2", run(dir, ["--ci"]).code === 2);
}
{
  // Integers written as 1.0 are refused, as in the Python lane.
  const text = fs.readFileSync(join(EVIDENCE, "valid.json"), "utf8");
  const floaty = text.replace(/"count": (\d+)/, '"count": $1.0');
  ok("fixture has a count to rewrite", floaty !== text);
  ok("1.0 refused where the schema wants an integer", ev.schemaErrors(floaty).length > 0);
  ok("digest of a document with 1.0 does not verify", !ev.verifyDigest(floaty));
}
{
  // Characters XML 1.0 cannot carry are dropped from the JUnit report.
  const item = ev.makeItem({ category: "policy_regression", subject: "a\ud800b\ufffec\uffff", basis: "tested",
    status: "pass", detailCode: "case_passed", detailArgs: { fixture: "x", verdict: "Allow" }, source: "s#0", rule: "policy_test" });
  const xml = junitXml([item]);
  ok("lone surrogate and U+FFFE/U+FFFF dropped", xml.includes('name="abc [s#0]"') && !/[\ud800-\udfff\ufffe\uffff]/u.test(xml), xml);
}
{
  const help = spawnSync(process.execPath, [CLI, "test", "--help"], { encoding: "utf8" }).stdout;
  ok("help has a strict mode section that says the lane refuses it",
    help.includes("strict mode (--strict)") && help.includes("refuses --strict"));
}

for (const dir of made) fs.rmSync(dir, { recursive: true, force: true });
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
