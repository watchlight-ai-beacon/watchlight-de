// The `watchlight.evidence/v1` model, shared with the Python lane
// (`watchlight.evidence`). One schema, `schemas/evidence-v1.json` (a copy ships
// in this package), describes the file `watchlight test --ci` writes. The
// producer validates its own output against it before it writes anything.
//
// Developer Edition evidence is hashed, not signed: `digest` is the SHA-256 of
// the canonical JSON of the document without `digest`. Both lanes produce the
// same canonical bytes for the same document. The digest detects accidental
// changes; anyone who edits the file can recompute it, so it is not
// tamper-evident.
//
// Nothing in an item is a value from a fixture, a policy, user code or the
// environment: `subject` and `detail_args` carry names and counts only, and
// `source` is a file path and line, or a fixture id such as `suite.json#3`.

import { createHash } from "node:crypto";
import schemaJson from "./evidence-v1.json";

export const SCHEMA_ID = "watchlight.evidence/v1";

/** Every `tested` item this lane writes carries this text, word for word.
 *  This lane does not scan source code, so, unlike the Python lane's caveat,
 *  it says nothing about wiring. */
export const CAVEAT = "decided by the Watchlight engine with this project's policies";

/** The closed set of detail codes, one template per code (same as Python). */
export const DETAIL_TEMPLATES: Readonly<Record<string, string>> = {
  case_passed: "fixture {fixture} returned {verdict}, as expected",
  case_failed: "fixture {fixture} expected {expected} and returned {actual}",
  obligations_mismatch: "fixture {fixture} returned {verdict} with obligations other than the ones expected",
  deny_case_passed: "tool {tool} was denied in {count} deny case(s)",
  suite_policy_not_project:
    "tool {tool} was denied in {count} deny case(s) by suite policies the scan could not tie to a policy file the project loads",
  deny_case_failed: "tool {tool} was not denied in {failed} of {count} deny case(s)",
  no_deny_case: "tool {tool} has no deny case in any suite",
  approval_required: "fixture {fixture}: {tool} needs approval, as expected",
  approval_not_required: "fixture {fixture}: {tool} expected NeedsApproval and returned {actual}",
  tool_governed: "tool {tool} is governed ({rule})",
  tool_ungoverned: "tool {tool} has no Watchlight governance wiring ({rule})",
  tool_dynamic: "tool {tool}: the static scan cannot resolve its name or wiring ({rule})",
  no_detector: "{framework} is imported, and this release has no detector for it",
  parse_error: "the static scan could not parse this file",
  no_tools: "the static scan found no tools in the scan paths",
  no_detector_ambiguous:
    "{framework} is imported, a project module has the same name, and this release has no detector for {framework}",
  file_too_large: "the static scan skipped this file: it is larger than {limit} bytes",
  excluded_dir: "the static scan skipped this path, which holds Python files ({rule})",
  exclude_unmatched: "this exclude entry matches nothing in this checkout ({rule})",
  agent_governed: "agent built with Watchlight governance ({rule})",
  agent_ungoverned: "agent built without the Watchlight middleware or handler ({rule})",
  agent_unresolved:
    "agent built with middleware or callbacks the scan cannot resolve to Watchlight governance ({rule})",
  pep_configured: "Watchlight MCP PEP started for {server} ({rule})",
  mcp_server_governed: "MCP server {server} is started through Watchlight",
  mcp_server_unlinked:
    "MCP server {server}: the scan cannot tell whether calls reach it through the Watchlight MCP PEP",
};

/** A plain name: no control characters, no trailing newline (`$` without the
 *  `m` flag matches only at the end), and nothing credential-shaped (`://`
 *  together with `@`). */
export const NAME_RE = /^(?!.*:\/\/.*@)(?!.*@.*:\/\/)[A-Za-z0-9_.:/#@ ()\-]{1,128}$/;

/** Own-property test that a `constructor` or `__proto__` key cannot fool. */
export function hasOwn(obj: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

export type Basis = "tested" | "configured" | "unverified";
export type Status = "pass" | "fail" | "not_run";

export interface EvidenceItem {
  id: string;
  category: string;
  subject: string;
  status: Status;
  basis: Basis;
  detail_code: string;
  detail_args: Record<string, string | number>;
  source: string;
  basis_refs: { test_ids: string[]; policy_ids: string[]; rule: string };
  caveat?: string;
}

export class SchemaError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SchemaError";
  }
}

/** The packaged copy of `schemas/evidence-v1.json`. */
export function loadSchema(): Record<string, unknown> {
  return JSON.parse(JSON.stringify(schemaJson));
}

// ── canonical JSON, digest, ids ─────────────────────────────────────────────

/** `value` with every object's keys in sorted order (arrays keep their order). */
export function sortedKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortedKeys);
  if (value !== null && typeof value === "object") {
    const out: Record<string, unknown> = Object.create(null);
    for (const k of Object.keys(value as object).sort()) {
      out[k] = sortedKeys((value as Record<string, unknown>)[k]);
    }
    return out;
  }
  return value;
}

/** Keys sorted, no whitespace. The same bytes as the Python lane's
 *  `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`. */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(sortedKeys(value));
}

/** SHA-256 of the canonical JSON of `doc` without its `digest` key. */
export function computeDigest(doc: Record<string, unknown>): string {
  const body: Record<string, unknown> = Object.create(null);
  for (const [k, v] of Object.entries(doc)) if (k !== "digest") body[k] = v;
  return createHash("sha256").update(canonicalJson(body), "utf8").digest("hex");
}

/** True when the document's `digest` matches its content. Accepts the parsed
 *  document or the file's text or bytes; anything unreadable is false. */
export function verifyDigest(docOrText: unknown): boolean {
  let doc: unknown = docOrText;
  if (docOrText instanceof Uint8Array || typeof docOrText === "string") {
    const parsed = parseJsonText(docOrText);
    if (parsed === null || parsed.hasFloat) return false;
    doc = parsed.doc;
  }
  if (doc === null || typeof doc !== "object" || Array.isArray(doc)) return false;
  const d = (doc as Record<string, unknown>).digest;
  return typeof d === "string" && computeDigest(doc as Record<string, unknown>) === d;
}

/** Parse evidence text. `hasFloat` is true when any number is written with a
 *  fraction or exponent (`1.0` included), which the schema's integers refuse,
 *  as in the Python lane. Null when the text is not JSON. */
export function parseJsonText(text: string | Uint8Array): { doc: unknown; hasFloat: boolean } | null {
  let hasFloat = false;
  const reviver = function (this: unknown, _key: string, value: unknown, context?: { source?: string }) {
    if (typeof value === "number") {
      const src = context?.source;
      if (src === undefined ? !Number.isInteger(value) : /[.eE]/.test(src)) hasFloat = true;
    }
    return value;
  };
  try {
    const str = typeof text === "string" ? text : new TextDecoder("utf-8", { fatal: true }).decode(text);
    return { doc: JSON.parse(str, reviver as any), hasFloat };
  } catch {
    return null;
  }
}

/** Deterministic id: a hash of category, subject and source. */
export function itemId(category: string, subject: string, source: string): string {
  return createHash("sha256").update([category, subject, source].join("\u0000"), "utf8").digest("hex").slice(0, 32);
}

/** `value` when it is a plain name the evidence may carry, else `fallback`. */
export function safeName(value: unknown, fallback: string): string {
  return typeof value === "string" && NAME_RE.test(value) ? value : fallback;
}

export function renderDetail(item: Pick<EvidenceItem, "detail_code" | "detail_args">): string {
  const args = item.detail_args ?? {};
  if (!hasOwn(DETAIL_TEMPLATES, item.detail_code)) return item.detail_code;
  return DETAIL_TEMPLATES[item.detail_code].replace(/\{(\w+)\}/g, (_m, k: string) =>
    hasOwn(args, k) ? String(args[k]) : "?"
  );
}

export function makeItem(opts: {
  category: string;
  subject: string;
  basis: Basis;
  status: Status;
  detailCode: string;
  source: string;
  rule: string;
  detailArgs?: Record<string, string | number>;
  testIds?: string[];
  policyIds?: string[];
}): EvidenceItem {
  const item: EvidenceItem = {
    id: itemId(opts.category, opts.subject, opts.source),
    category: opts.category,
    subject: opts.subject,
    status: opts.status,
    basis: opts.basis,
    detail_code: opts.detailCode,
    detail_args: { ...(opts.detailArgs ?? {}) },
    source: opts.source,
    basis_refs: {
      test_ids: [...(opts.testIds ?? [])],
      policy_ids: [...new Set(opts.policyIds ?? [])].sort(),
      rule: opts.rule,
    },
  };
  if (opts.basis === "tested") item.caveat = CAVEAT;
  return item;
}

// ── a validator for the JSON Schema keywords evidence-v1.json uses ──────────
//
// No JSON Schema dependency: this interprets the schema file itself, knows a
// closed list of keywords and refuses any other, exactly as the Python lane does.

const ANNOTATIONS = new Set(["$schema", "$id", "title", "description", "$defs"]);
const KEYWORDS = new Set([
  ...ANNOTATIONS,
  "type", "properties", "required", "additionalProperties", "const", "enum", "pattern",
  "$ref", "items", "maxItems", "maxProperties", "propertyNames", "anyOf", "allOf", "not",
  "if", "then", "else", "minimum",
]);

type Schema = boolean | Record<string, any>;

// Every pattern the schema uses, as a literal. A pattern missing here is refused,
// like an unknown keyword, so the schema cannot gain a rule this lane skips.
const PATTERNS: Readonly<Record<string, RegExp>> = {
  "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$": /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/,
  "^(unknown|[0-9a-f]{40}|[0-9a-f]{64})$": /^(unknown|[0-9a-f]{40}|[0-9a-f]{64})$/,
  "^[0-9a-f]{64}$": /^[0-9a-f]{64}$/,
  "^[0-9A-Za-z.+\\-]{1,64}$": /^[0-9A-Za-z.+\-]{1,64}$/,
  "^[^\\x00-\\x1f\\x7f\\ud800-\\udfff\\ufffe\\uffff]{1,512}$":
    /^[^\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]{1,512}$/u,
  "^(?!.*://.*@)(?!.*@.*://)[A-Za-z0-9_.:/#@ ()\\-]{1,128}$":
    /^(?!.*:\/\/.*@)(?!.*@.*:\/\/)[A-Za-z0-9_.:/#@ ()\-]{1,128}$/,
  "^[0-9a-f]{32}$": /^[0-9a-f]{32}$/,
  "^[a-z_]{1,32}$": /^[a-z_]{1,32}$/,
  "^(?!.*://.*@)(?!.*@.*://)[A-Za-z0-9_.:/#@ ()\\-]{0,128}$":
    /^(?!.*:\/\/.*@)(?!.*@.*:\/\/)[A-Za-z0-9_.:/#@ ()\-]{0,128}$/,
  "^[a-z0-9_.]{1,64}$": /^[a-z0-9_.]{1,64}$/,
};

function patternFor(source: string): RegExp {
  const re = hasOwn(PATTERNS, source) ? PATTERNS[source] : undefined;
  if (!re) throw new SchemaError(`schema: unsupported pattern '${source}'`);
  return re;
}

function typeOk(value: unknown, name: string): boolean {
  switch (name) {
    case "object": return value !== null && typeof value === "object" && !Array.isArray(value);
    case "array": return Array.isArray(value);
    case "string": return typeof value === "string";
    case "boolean": return typeof value === "boolean";
    case "integer": return typeof value === "number" && Number.isSafeInteger(value);
    case "number": return typeof value === "number" && Number.isFinite(value);
    case "null": return value === null;
    default: throw new SchemaError(`schema: unsupported type '${name}'`);
  }
}

function same(a: unknown, b: unknown): boolean {
  return typeof a === typeof b && a === b;
}

function errorsOf(value: unknown, schema: Schema, root: Record<string, any>, where: string): string[] {
  if (schema === true) return [];
  if (schema === false) return [`${where}: not allowed`];
  for (const k of Object.keys(schema)) {
    if (!KEYWORDS.has(k)) throw new SchemaError(`schema: unsupported keyword '${k}'`);
  }
  const errs: string[] = [];
  if ("$ref" in schema) {
    const ref: string = schema.$ref;
    if (!ref.startsWith("#/$defs/")) throw new SchemaError(`schema: unsupported $ref '${ref}'`);
    const name = ref.slice("#/$defs/".length);
    if (!hasOwn(root.$defs, name)) throw new SchemaError(`schema: unknown $ref '${ref}'`);
    errs.push(...errorsOf(value, root.$defs[name], root, where));
  }
  if ("type" in schema && !typeOk(value, schema.type)) return [...errs, `${where}: expected ${schema.type}`];
  if ("const" in schema && !same(value, schema.const)) errs.push(`${where}: must be ${JSON.stringify(schema.const)}`);
  if ("enum" in schema && !schema.enum.some((e: unknown) => same(value, e))) {
    errs.push(`${where}: not one of the allowed values`);
  }
  if ("pattern" in schema && typeof value === "string" && !patternFor(schema.pattern).test(value)) {
    errs.push(`${where}: does not match the required pattern`);
  }
  if ("minimum" in schema && typeof value === "number" && value < schema.minimum) {
    errs.push(`${where}: below ${schema.minimum}`);
  }
  if (typeOk(value, "object")) {
    const obj = value as Record<string, unknown>;
    const props = schema.properties ?? {};
    for (const key of schema.required ?? []) if (!hasOwn(obj, key)) errs.push(`${where}: missing '${key}'`);
    if ("maxProperties" in schema && Object.keys(obj).length > schema.maxProperties) {
      errs.push(`${where}: too many properties`);
    }
    for (const [key, sub] of Object.entries(obj)) {
      const p = `${where}.${key}`;
      if ("propertyNames" in schema) errs.push(...errorsOf(key, schema.propertyNames, root, `${p} (name)`));
      if (hasOwn(props, key)) errs.push(...errorsOf(sub, props[key], root, p));
      else if ("additionalProperties" in schema) errs.push(...errorsOf(sub, schema.additionalProperties, root, p));
    }
  }
  if (Array.isArray(value)) {
    if ("maxItems" in schema && value.length > schema.maxItems) errs.push(`${where}: too many items`);
    if ("items" in schema) value.forEach((sub, i) => errs.push(...errorsOf(sub, schema.items, root, `${where}[${i}]`)));
  }
  for (const sub of schema.allOf ?? []) errs.push(...errorsOf(value, sub, root, where));
  if ("anyOf" in schema && !schema.anyOf.some((sub: Schema) => errorsOf(value, sub, root, where).length === 0)) {
    errs.push(`${where}: matches none of the allowed forms`);
  }
  if ("not" in schema && errorsOf(value, schema.not, root, where).length === 0) {
    errs.push(`${where}: matches a form that is not allowed`);
  }
  if ("if" in schema) {
    const branch = errorsOf(value, schema.if, root, where).length === 0 ? "then" : "else";
    if (hasOwn(schema, branch)) errs.push(...errorsOf(value, schema[branch], root, where));
  }
  return errs;
}

/** Every way `doc` fails `watchlight.evidence/v1` (empty when valid), plus the
 *  checks JSON Schema cannot state: the digest and unique item ids. */
export function schemaErrors(doc: unknown, schema?: Record<string, any>): string[] {
  if (typeof doc === "string" || doc instanceof Uint8Array) {
    const parsed = parseJsonText(doc);
    if (parsed === null) return ["$: not JSON"];
    if (parsed.hasFloat) return ["$: numbers must be integers"];
    doc = parsed.doc;
  }
  const s = schema ?? loadSchema();
  const errs = errorsOf(doc, s, s, "$");
  if (errs.length === 0) {
    const d = doc as Record<string, any>;
    if (d.digest !== computeDigest(d)) errs.push("$.digest: does not match the document");
    const ids = (d.items as EvidenceItem[]).map((i) => i.id);
    if (new Set(ids).size !== ids.length) errs.push("$.items: item ids are not unique");
    (d.items as EvidenceItem[]).forEach((it, i) => {
      if (!hasOwn(DETAIL_TEMPLATES, it.detail_code)) errs.push(`$.items[${i}].detail_code: no template`);
    });
  }
  return errs;
}

/** Throw `SchemaError` when `doc` is not a valid `watchlight.evidence/v1` document. */
export function validate(doc: unknown, schema?: Record<string, any>): void {
  const errs = schemaErrors(doc, schema);
  if (errs.length) {
    const more = errs.length > 5 ? ` (and ${errs.length - 5} more)` : "";
    throw new SchemaError(`evidence does not match ${SCHEMA_ID}: ${errs.slice(0, 5).join("; ")}${more}`);
  }
}
