// `watchlight test --ci` for the Node lane: the policy suites listed in
// `watchlight.toml`, run through the same code path as `watchlight policy
// test`, written as a `watchlight.evidence/v1` file, a JUnit XML file and a
// short summary. The Python lane (`pip install watchlight`) runs the same
// command and also runs the static coverage scan over Python source; this lane
// has no source detector, so its runs report that no detector ran.
//
// Exit codes: 0 when everything passed, 1 when an item failed or coverage is
// below --min-coverage, 2 on a usage, config or schema error. --strict also
// fails a run with not_run items, or one in which no detector found a tool.
//
// The evidence is hashed, not signed: its `digest` is a SHA-256 of its
// canonical JSON. Signed evidence is an Enterprise capability.

import * as fs from "node:fs";
import * as path from "node:path";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { Watchlight } from "./index";
import { policyEntries } from "./policy-file";
import { loadTestSuite, type PolicyTestSuite } from "./policytest";
import {
  type EvidenceItem,
  SCHEMA_ID,
  SchemaError,
  computeDigest,
  makeItem,
  renderDetail,
  safeName,
  sortedKeys,
  validate,
} from "./evidence";

export const EVIDENCE_FILE = "watchlight-evidence.json";
export const JUNIT_FILE = "watchlight-junit.xml";

export class ConfigError extends Error {}
export class SuiteError extends Error {}

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

// ── watchlight.toml (the same subset the Python lane reads) ─────────────────

const ESCAPES: Record<string, string> = { '"': '"', "\\": "\\", n: "\n", t: "\t", r: "\r", b: "\b", f: "\f" };

export function parseTomlSubset(text: string, where = "watchlight.toml"): Record<string, Record<string, unknown>> {
  let i = 0;
  let line = 1;
  const fail = (msg: string) => new ConfigError(`${where}:${line}: ${msg}`);
  const peek = () => (i < text.length ? text[i] : "");
  const skipSpace = (newlines = false) => {
    while (i < text.length) {
      const c = text[i];
      if (c === " " || c === "\t") i++;
      else if (c === "#") while (i < text.length && text[i] !== "\n") i++;
      else if (newlines && (c === "\n" || c === "\r")) {
        if (c === "\n") line++;
        i++;
      } else break;
    }
  };
  const str = (): string => {
    const quote = text[i++];
    let out = "";
    for (;;) {
      if (i >= text.length || text[i] === "\n") throw fail("unterminated string");
      const c = text[i];
      if (c === quote) {
        i++;
        return out;
      }
      if (quote === '"' && c === "\\") {
        const nxt = text.slice(i + 1, i + 2);
        if (nxt in ESCAPES) {
          out += ESCAPES[nxt];
          i += 2;
          continue;
        }
        const hex = text.slice(i + 2, i + 6);
        if (nxt === "u" && /^[0-9A-Fa-f]{4}$/.test(hex)) {
          out += String.fromCharCode(parseInt(hex, 16));
          i += 6;
          continue;
        }
        throw fail("unsupported escape in a string");
      }
      out += c;
      i++;
    }
  };
  const value = (): unknown => {
    const c = peek();
    if (c === '"' || c === "'") {
      if (text.startsWith('"""', i) || text.startsWith("'''", i)) {
        throw fail("multi-line strings are not supported in watchlight.toml");
      }
      return str();
    }
    if (c === "[") {
      i++;
      const items: unknown[] = [];
      for (;;) {
        skipSpace(true);
        if (peek() === "]") {
          i++;
          return items;
        }
        items.push(value());
        skipSpace(true);
        if (peek() === ",") i++;
        else if (peek() !== "]") throw fail("expected ',' or ']' in an array");
      }
    }
    const m = /^[^\s,\]#]+/.exec(text.slice(i));
    if (!m) throw fail("expected a value");
    const token = m[0];
    i += token.length;
    if (token === "true") return true;
    if (token === "false") return false;
    if (/^[+-]?(0|[1-9][0-9_]*)$/.test(token)) return parseInt(token.replace(/_/g, ""), 10);
    if (/^[+-]?(0|[1-9][0-9_]*)(\.[0-9_]+)?([eE][+-]?[0-9_]+)?$/.test(token)) {
      return parseFloat(token.replace(/_/g, ""));
    }
    throw fail("unsupported value (strings, numbers, booleans and arrays only)");
  };

  const tables: Record<string, Record<string, unknown>> = { "": {} };
  let current = "";
  for (;;) {
    skipSpace(true);
    if (i >= text.length) return tables;
    let end = text.indexOf("\n", i);
    if (end < 0) end = text.length;
    if (peek() === "[") {
      const raw = text.slice(i, end).split("#", 1)[0].trim();
      const m = /^\[\s*([A-Za-z0-9_\-]+(?:\s*\.\s*[A-Za-z0-9_\-]+)*)\s*\]$/.exec(raw);
      if (!m) throw fail("unsupported table header");
      current = m[1].replace(/\s+/g, "");
      if (current in tables) throw fail(`table [${current}] is defined twice`);
      tables[current] = {};
      i = end;
      continue;
    }
    const m = /^([A-Za-z0-9_\-]+)\s*=\s*/.exec(text.slice(i, end));
    if (!m) throw fail("expected 'key = value'");
    const key = m[1];
    i += m[0].length;
    if (key in tables[current]) throw fail(`key '${key}' is set twice`);
    tables[current][key] = value();
    skipSpace();
    if (!["", "\n", "\r"].includes(peek())) throw fail("unexpected text after a value");
  }
}

/** True when `pyproject.toml` configures `[tool.watchlight]`. */
export function pyprojectHasWatchlightTable(text: string): boolean {
  if (/^\s*\[\[?\s*tool\s*\.\s*watchlight\s*(\.|\])/m.test(text)) return true;
  const m = /^\s*\[\s*tool\s*\]/m.exec(text);
  if (!m) return false;
  const rest = text.slice(m.index + m[0].length);
  const nxt = /^\s*\[/m.exec(rest);
  const body = nxt ? rest.slice(0, nxt.index) : rest;
  return /^\s*watchlight\s*[.=]/m.test(body);
}

export interface CiConfig {
  root: string;
  configPath: string | null;
  suites: string[];
  out: string;
  minCoverage: number | null;
  strict: boolean;
}

// `scan` and `exclude` are accepted so one watchlight.toml serves both lanes;
// this lane has no source detector to apply them to.
const KNOWN = new Set(["suites", "scan", "exclude", "out", "min_coverage", "strict"]);

function strList(v: unknown, key: string, where: string): string[] {
  if (!Array.isArray(v) || v.some((s) => typeof s !== "string" || !s.trim())) {
    throw new ConfigError(`${where}: '${key}' must be an array of non-empty strings`);
  }
  return v as string[];
}

function insideRoot(rel: string, key: string, where: string): string {
  const p = rel.replace(/\\/g, "/");
  if (path.posix.isAbsolute(p) || p.split("/").includes("..")) {
    throw new ConfigError(`${where}: '${key}' entries must be paths inside the project root`);
  }
  return path.posix.normalize(p);
}

export function checkMinCoverage(v: unknown, where: string): number {
  if (typeof v !== "number" || !Number.isFinite(v) || v < 0 || v > 100) {
    throw new ConfigError(`${where}: min_coverage must be a number from 0 to 100`);
  }
  return v;
}

export function loadConfig(configPath: string | null, cwd: string): CiConfig {
  const explicit = configPath !== null;
  const file = explicit ? path.resolve(cwd, configPath!) : path.join(cwd, "watchlight.toml");
  let root: string;
  try {
    root = fs.realpathSync(path.dirname(file));
  } catch {
    throw new ConfigError(`config '${file}' does not exist`);
  }
  const pyproject = path.join(root, "pyproject.toml");
  if (fs.existsSync(pyproject)) {
    let text = "";
    try {
      text = fs.readFileSync(pyproject, "utf8");
    } catch {
      text = "";
    }
    if (pyprojectHasWatchlightTable(text)) {
      throw new ConfigError(
        "pyproject.toml has a [tool.watchlight] table, which this command does not read; move the settings to watchlight.toml"
      );
    }
  }
  const cfg: CiConfig = { root, configPath: null, suites: [], out: ".watchlight/ci", minCoverage: null, strict: false };
  if (!fs.existsSync(file)) {
    if (explicit) throw new ConfigError(`config '${file}' does not exist`);
    return cfg;
  }
  const where = path.basename(file);
  let text: string;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch {
    throw new ConfigError(`config '${file}' cannot be read`);
  }
  const tables = parseTomlSubset(text, where);
  const extra = Object.keys(tables).filter((t) => t !== "" && t !== "test").sort();
  if (extra.length || Object.keys(tables[""]).length) {
    const bad = extra.length ? extra[0] : Object.keys(tables[""]).sort()[0];
    throw new ConfigError(`${where}: unknown table or key '${bad}' (settings go under [test])`);
  }
  const section = tables.test ?? {};
  const unknown = Object.keys(section).filter((k) => !KNOWN.has(k)).sort();
  if (unknown.length) throw new ConfigError(`${where}: unknown key '${unknown[0]}' in [test]`);
  cfg.configPath = fs.realpathSync(file);
  if ("suites" in section) cfg.suites = strList(section.suites, "suites", where).map((s) => insideRoot(s, "suites", where));
  for (const k of ["scan", "exclude"]) {
    if (k in section) strList(section[k], k, where).forEach((s) => insideRoot(s, k, where));
  }
  if ("out" in section) {
    if (typeof section.out !== "string" || !section.out.trim()) throw new ConfigError(`${where}: 'out' must be a non-empty string`);
    cfg.out = section.out;
  }
  if ("min_coverage" in section) cfg.minCoverage = checkMinCoverage(section.min_coverage, where);
  if ("strict" in section) {
    if (typeof section.strict !== "boolean") throw new ConfigError(`${where}: 'strict' must be true or false`);
    cfg.strict = section.strict;
  }
  return cfg;
}

// ── policy suites: the `watchlight policy test` code path ───────────────────

/** A fresh, policy-free governor loaded with exactly what `suite` declares.
 *  Shared by `watchlight policy test` and `watchlight test --ci`. */
export async function suiteGovernor(file: string, suite: PolicyTestSuite): Promise<Watchlight> {
  const gov = new Watchlight({ agent: "policy-test" });
  if (!suite.policyFile && suite.policies == null) {
    // Zero policies would deny every fixture, and a suite of Deny fixtures
    // would pass green against nothing.
    throw new SuiteError(`suite '${file}' declares no policies: give it a policyFile or inline policies`);
  }
  try {
    if (suite.policyFile) gov.load(path.resolve(path.dirname(file), suite.policyFile));
    if (suite.policies != null) {
      const inline = policyEntries(suite.policies, `suite '${file}'`, {
        op: "policy test",
        allowEmpty: Boolean(suite.policyFile),
      });
      for (const p of inline) gov.allow(p.code, p.name);
    }
    // Compile now, so a Cedar error is reported as itself rather than as the
    // first fixture's failure.
    await gov.ready();
  } catch (e) {
    // A policy file that is missing, malformed or empty, a policy the engine
    // refused to compile, or a policy it could not honour as written.
    throw new SuiteError(errorText(e));
  }
  if (!suite.tests || suite.tests.length === 0) throw new SuiteError(`suite '${file}' has no tests`);
  return gov;
}

function policyNames(data: unknown): string[] {
  let list: unknown = data;
  if (list && typeof list === "object" && !Array.isArray(list)) {
    const o = list as Record<string, unknown>;
    list = Array.isArray(o.policies) ? o.policies : [o];
  }
  if (!Array.isArray(list)) return [];
  return list
    .map((e) => (e && typeof e === "object" ? safeName((e as Record<string, unknown>).name, "") : ""))
    .filter(Boolean);
}

const VERDICTS = new Set(["Allow", "Deny", "NeedsApproval"]);
const verdict = (v: unknown) => (typeof v === "string" && VERDICTS.has(v) ? v : "unrecognised");

interface Run {
  root: string;
  items: EvidenceItem[];
  inputs: Map<string, { role: string; sha256: string }>;
  policyBytes: Map<string, Buffer>;
}

function sha256(data: Buffer): string {
  return createHash("sha256").update(data).digest("hex");
}

function addInput(run: Run, rel: string, role: string, data: Buffer, policy = false): void {
  if (!run.inputs.has(rel)) run.inputs.set(rel, { role, sha256: sha256(data) });
  if (policy) run.policyBytes.set(rel, data);
}

function relInside(root: string, p: string, what: string): string {
  let real: string;
  try {
    real = fs.realpathSync(p);
  } catch {
    real = path.resolve(p);
  }
  const rel = path.relative(root, real);
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new SuiteError(`${what} '${p}' is outside the project root`);
  }
  return rel.split(path.sep).join("/");
}

async function runSuites(cfg: CiConfig, run: Run): Promise<void> {
  for (const suiteRel of cfg.suites) {
    const file = path.join(cfg.root, suiteRel);
    let raw: Buffer;
    let suite: PolicyTestSuite;
    try {
      raw = fs.readFileSync(file);
      suite = loadTestSuite(file);
    } catch (e) {
      throw new SuiteError(`could not read suite '${suiteRel}': ${e instanceof Error ? e.name : "Error"}`);
    }
    const rel = relInside(cfg.root, file, "suite");
    addInput(run, rel, "suite", raw, suite.policies != null);
    const policyIds = suite.policies != null ? policyNames(suite.policies) : [];
    if (suite.policyFile) {
      const pfile = path.resolve(path.dirname(file), suite.policyFile);
      const prel = relInside(cfg.root, pfile, "policy file");
      if (fs.existsSync(pfile)) {
        const pbytes = fs.readFileSync(pfile);
        addInput(run, prel, "policy", pbytes, true);
        try {
          policyIds.push(...policyNames(JSON.parse(pbytes.toString("utf8"))));
        } catch {
          // the governor below reports an unreadable policy file
        }
      }
    }
    const gov = await suiteGovernor(file, suite);
    let report;
    try {
      report = await gov.test(suite.tests);
    } catch (e) {
      throw new SuiteError(`suite '${suiteRel}': ${errorText(e)}`);
    }
    suite.tests.forEach((c, index) => {
      const r = report.results[index];
      const fixtureId = `${rel}#${index}`;
      const name = safeName(c.name, `fixture-${index}`);
      const action = safeName(c.action, "") || null;
      const expected = verdict(r.expected);
      const actual = verdict(r.actual);
      let code: string;
      let args: Record<string, string>;
      if (r.ok) [code, args] = ["case_passed", { fixture: name, verdict: actual }];
      else if (expected === actual) [code, args] = ["obligations_mismatch", { fixture: name, verdict: actual }];
      else [code, args] = ["case_failed", { fixture: name, expected, actual }];
      run.items.push(makeItem({
        category: "policy_regression", subject: name, basis: "tested",
        status: r.ok ? "pass" : "fail", detailCode: code, detailArgs: args,
        source: fixtureId, rule: "policy_test", testIds: [fixtureId], policyIds,
      }));
      if (expected === "NeedsApproval") {
        const tool = action ?? "unnamed";
        const ok = actual === "NeedsApproval";
        run.items.push(makeItem({
          category: "approval_requirement", subject: tool, basis: "tested",
          status: ok ? "pass" : "fail",
          detailCode: ok ? "approval_required" : "approval_not_required",
          detailArgs: ok ? { fixture: name, tool } : { fixture: name, tool, actual },
          source: fixtureId, rule: "policy_test", testIds: [fixtureId], policyIds,
        }));
      }
    });
  }
}

/** Extension point for `delegation_boundary` items. Delegation tests are not
 *  part of this release, so this returns no items. */
export function delegationBoundaryItems(_cfg: CiConfig): EvidenceItem[] {
  return [];
}

// ── the evidence document ───────────────────────────────────────────────────

function git(root: string): { commit: string; dirty: boolean } {
  const env = { ...process.env, GIT_OPTIONAL_LOCKS: "0", GIT_TERMINAL_PROMPT: "0" };
  const base = ["-C", root, "-c", "core.fsmonitor=false"];
  const head = spawnSync("git", [...base, "rev-parse", "--verify", "HEAD"], { encoding: "utf8", env, timeout: 15000 });
  const sha = (head.stdout ?? "").trim();
  if (head.status !== 0 || !/^([0-9a-f]{40}|[0-9a-f]{64})$/.test(sha)) return { commit: "unknown", dirty: false };
  const st = spawnSync("git", [...base, "status", "--porcelain", "--untracked-files=no"], {
    encoding: "utf8", env, timeout: 30000,
  });
  return { commit: sha, dirty: st.status === 0 && Boolean((st.stdout ?? "").trim()) };
}

function readVersion(pkgJson: string): string {
  try {
    return JSON.parse(fs.readFileSync(pkgJson, "utf8")).version ?? "unknown";
  } catch {
    return "unknown";
  }
}

/** SHA-256 over the sorted policy paths and their bytes (path, NUL, byte
 *  length, NUL, bytes per entry), as the Python lane computes it. */
export function policySetSha256(policyBytes: Map<string, Buffer>): string {
  const h = createHash("sha256");
  for (const p of [...policyBytes.keys()].sort()) {
    const data = policyBytes.get(p)!;
    h.update(Buffer.from(`${p}\u0000${data.length}\u0000`, "utf8"));
    h.update(data);
  }
  return h.digest("hex");
}

function buildDocument(run: Run): Record<string, unknown> {
  const { commit, dirty } = git(run.root);
  const unique = new Map<string, EvidenceItem>();
  for (const it of run.items) if (!unique.has(it.id)) unique.set(it.id, it);
  const cmp = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);
  const items = [...unique.values()].sort(
    (a, b) => cmp(a.category, b.category) || cmp(a.source, b.source) || cmp(a.subject, b.subject) || cmp(a.id, b.id)
  );
  const doc: Record<string, unknown> = {
    schema: SCHEMA_ID,
    generated_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    edition: "de",
    tool: {
      name: "@watchlight/sdk",
      version: readVersion(path.join(__dirname, "..", "package.json")),
      engine_version: readVersion(require.resolve("@watchlight/engine/package.json")),
    },
    source: { git_commit: commit, git_dirty: dirty },
    policy_set_sha256: policySetSha256(run.policyBytes),
    inputs: [...run.inputs.entries()]
      .sort(([a], [b]) => cmp(a, b))
      .map(([p, v]) => ({ path: p, role: v.role, sha256: v.sha256 })),
    items,
  };
  doc.digest = computeDigest(doc);
  return doc;
}

// ── reports ─────────────────────────────────────────────────────────────────

function xmlAttr(s: string): string {
  let out = "";
  for (const ch of s) {
    if (ch === "&") out += "&amp;";
    else if (ch === "<") out += "&lt;";
    else if (ch === ">") out += "&gt;";
    else if (ch === '"') out += "&quot;";
    else if (ch === "\t" || ch === "\n" || ch === "\r") out += "&#" + ch.charCodeAt(0) + ";";
    else if (ch.charCodeAt(0) >= 0x20) out += ch;
  }
  return out;
}

function element(name: string, attrs: [string, string][], body?: string): string {
  const open = "<" + name + attrs.map(([k, v]) => " " + k + '="' + xmlAttr(v) + '"').join("");
  return body === undefined ? open + " />" : open + ">" + body + "</" + name + ">";
}

export function junitXml(items: EvidenceItem[]): string {
  const counts = (g: EvidenceItem[]): [string, string][] => [
    ["tests", String(g.length)],
    ["failures", String(g.filter((i) => i.status === "fail").length)],
    ["skipped", String(g.filter((i) => i.status === "not_run").length)],
  ];
  const byCat = new Map<string, EvidenceItem[]>();
  for (const it of items) byCat.set(it.category, [...(byCat.get(it.category) ?? []), it]);
  const suites: string[] = [];
  for (const cat of [...byCat.keys()].sort()) {
    const g = byCat.get(cat)!;
    const cases = g.map((it) => {
      const attrs: [string, string][] = [["classname", "watchlight." + cat], ["name", it.subject + " [" + it.source + "]"]];
      const detail = renderDetail(it);
      let body: string | undefined;
      if (it.status === "fail") body = element("failure", [["message", detail], ["type", it.detail_code]]);
      else if (it.status === "not_run") body = element("skipped", [["message", it.basis + ": " + detail]]);
      return element("testcase", attrs, body);
    });
    suites.push(element("testsuite", [["name", "watchlight." + cat], ...counts(g)], cases.join("")));
  }
  const root = element("testsuites", [["name", "watchlight"], ...counts(items)], suites.join(""));
  return '<?xml version="1.0" encoding="UTF-8"?>\n' + root + "\n";
}

function evaluate(items: EvidenceItem[], minCoverage: number | null, strict: boolean): { code: number; lines: string[] } {
  const failed = items.filter((i) => i.status === "fail");
  const notRun = items.filter((i) => i.status === "not_run");
  const lines = ["watchlight test --ci"];
  for (const cat of [...new Set(items.map((i) => i.category))].sort()) {
    const g = items.filter((i) => i.category === cat);
    const n = (s: string) => g.filter((i) => i.status === s).length;
    lines.push(`  ${cat.padEnd(22)} ${n("pass")} pass, ${n("fail")} fail, ${n("not_run")} not run`);
  }
  if (!items.length) lines.push("  no items: no suites are configured");
  for (const it of failed.slice(0, 20)) lines.push(`  FAIL ${it.category}: ${renderDetail(it)} [${it.source}]`);
  if (failed.length > 20) lines.push(`  ... and ${failed.length - 20} more failures (see the JUnit report)`);
  const reasons: string[] = [];
  if (failed.length) reasons.push(`${failed.length} failed item(s)`);
  // This lane has no source detector: the static scan runs in the Python lane.
  let note = "  coverage: no detector found a tool (the static scan runs in the Python package)";
  if (minCoverage !== null) note += ", so --min-coverage was not applied";
  lines.push(note);
  if (strict) reasons.push("no detector found a tool (--strict)");
  if (notRun.length) {
    lines.push(`  not run: ${notRun.length} item(s) are configured or unverified, not tested${strict ? "" : " (--strict fails them)"}`);
    if (strict) reasons.push(`${notRun.length} not-run item(s) (--strict)`);
  }
  lines.push(reasons.length ? `FAIL: ${reasons.join("; ")}` : "PASS");
  return { code: reasons.length ? 1 : 0, lines };
}

// ── the command ─────────────────────────────────────────────────────────────

function writeAtomic(file: string, data: string): void {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.tmp`;
  fs.writeFileSync(tmp, data);
  fs.renameSync(tmp, file);
}

interface Flags {
  ci: boolean;
  out: string | null;
  minCoverage: number | null;
  strict: boolean | null;
  config: string | null;
}

function parseFlags(args: string[]): Flags {
  const f: Flags = { ci: false, out: null, minCoverage: null, strict: null, config: null };
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    const [name, inline] = a.startsWith("--") && a.includes("=") ? [a.slice(0, a.indexOf("=")), a.slice(a.indexOf("=") + 1)] : [a, undefined];
    const takeValue = (): string => {
      if (inline !== undefined) return inline;
      if (i + 1 >= args.length) throw new ConfigError(`${name} needs a value`);
      return args[++i];
    };
    if (name === "--ci" && inline === undefined) f.ci = true;
    else if (name === "--strict" && inline === undefined) f.strict = true;
    else if (name === "--no-strict" && inline === undefined) f.strict = false;
    else if (name === "--out") f.out = takeValue();
    else if (name === "--config") f.config = takeValue();
    else if (name === "--min-coverage") {
      const v = takeValue();
      if (!/^[0-9]+(\.[0-9]+)?$/.test(v)) throw new ConfigError("--min-coverage takes a number from 0 to 100");
      f.minCoverage = checkMinCoverage(Number(v), "--min-coverage");
    } else throw new ConfigError(`unknown option '${a}'`);
  }
  return f;
}

export async function testCommand(args: string[]): Promise<number> {
  let cfg: CiConfig;
  try {
    const flags = parseFlags(args);
    if (!flags.ci) {
      console.error("watchlight test: pass --ci (the only mode in this release)");
      return 2;
    }
    cfg = loadConfig(flags.config, process.cwd());
    if (flags.out !== null) {
      if (!flags.out.trim()) throw new ConfigError("--out must not be empty");
      cfg.out = flags.out;
    }
    if (flags.minCoverage !== null) cfg.minCoverage = flags.minCoverage;
    if (flags.strict !== null) cfg.strict = flags.strict;
  } catch (e) {
    console.error(`watchlight: ${errorText(e)}`);
    return 2;
  }
  const outDir = path.isAbsolute(cfg.out) ? cfg.out : path.join(cfg.root, cfg.out);
  const run: Run = { root: cfg.root, items: [], inputs: new Map(), policyBytes: new Map() };
  if (cfg.configPath) {
    addInput(run, path.relative(cfg.root, cfg.configPath).split(path.sep).join("/"), "config", fs.readFileSync(cfg.configPath));
  }
  try {
    await runSuites(cfg, run);
  } catch (e) {
    console.error(`watchlight: ${errorText(e)}`);
    return 2;
  }
  run.items.push(...delegationBoundaryItems(cfg));
  const doc = buildDocument(run);
  try {
    validate(doc);
  } catch (e) {
    if (e instanceof SchemaError) {
      console.error(`watchlight: ${e.message}; nothing was written`);
      return 2;
    }
    throw e;
  }
  const evidencePath = path.join(outDir, EVIDENCE_FILE);
  const junitPath = path.join(outDir, JUNIT_FILE);
  const items = doc.items as EvidenceItem[];
  try {
    writeAtomic(evidencePath, JSON.stringify(sortedKeys(doc), null, 2) + "\n");
    writeAtomic(junitPath, junitXml(items));
  } catch {
    console.error(`watchlight: cannot write reports to '${outDir}'`);
    return 2;
  }
  const outcome = evaluate(items, cfg.minCoverage, cfg.strict);
  for (const l of outcome.lines.slice(0, -1)) console.log(l);
  console.log(`  evidence: ${evidencePath} (hashed, not signed; digest ${String(doc.digest).slice(0, 12)})`);
  console.log(`  junit:    ${junitPath}`);
  console.log(outcome.lines[outcome.lines.length - 1]);
  return outcome.code;
}
