// Claude Agent SDK integration — govern an SDK-managed agent's tool calls with
// the in-process engine. The TS counterpart of Python `watchlight.claude_agent`.
//
//   import { query } from "@anthropic-ai/claude-agent-sdk";
//   import { govern, governedHooks } from "@watchlight/sdk";
//
//   govern.load("watchlight.policy.json");
//   const { hooks } = governedHooks({ intentFor: (t) => TOOL_INTENTS[t] ?? t });
//
//   for await (const msg of query({ prompt, options: { hooks } })) { … }
//
// The returned `hooks` install a PreToolUse gate: before the SDK runs any tool,
// the in-process engine authorizes (principal, intent, resource). ALLOW lets the
// call proceed; anything else returns a `deny` permission decision and the tool
// never executes — denied before it runs. Fail-closed: a governance error also
// denies. Every decision lands in the value-free `.watchlight/audit.jsonl`.
//
// The gate takes the same terms a hand-written governed tool does: `principal`,
// `agent`, `resourceFor`, `context` and `onNeedsApproval` alongside `intentFor`,
// so a policy that reads Cedar `context.*` reaches the same verdict here as it
// does through `govern.tool()`. Each is a fixed value or a function of the call
// the SDK is about to make (`{ toolName, toolInput }`), because a subject is
// usually per-invocation. Supply none and nothing changes: the subject is the
// agent, the resource is `tool/<name>`, the context is empty.
//
// With `onResult`, a PostToolUse hook is installed as well: after the tool runs
// and before the model sees its output, the hook inspects the result (sanitize,
// screen, re-authorize on its classification) and may replace it. The `egress`
// audit record it writes is joined to the PreToolUse decision by `decision_id`.
// The hook is raced against an internal deadline set BELOW the SDK's own hook
// timeout: SDK hooks run in parallel on the original output, so a hook that
// merely outran the SDK timeout would let the raw output through. Ours withholds.

import {
  Watchlight,
  govern,
  DENY_REASON,
  type AuthorizeResult,
  type OnNeedsApproval,
  type OnResult,
  type EgressInfo,
} from "./index";
import { DEFAULT_ON_RESULT_TIMEOUT_MS } from "./egress";
import { assertName } from "./principals";
import type {
  HooksOption,
  HookCallback,
  HookOutput,
  PreToolUseHookInput,
  PostToolUseHookInput,
} from "./claude-agent-types";

export type {
  HookEventName,
  PermissionDecision,
  BaseHookInput,
  PreToolUseHookInput,
  PostToolUseHookInput,
  HookOutput,
  HookCallback,
  HookMatcherEntry,
  HooksOption,
} from "./claude-agent-types";

// The deadline and its default are shared with `tool()` and the LangChain
// adapters so every egress path bounds the hook identically; the SDK-side
// matcher timeout below is derived from it, so the deadline sits at 80% of the
// SDK's.
export { DEFAULT_ON_RESULT_TIMEOUT_MS } from "./egress";

/** What the SDK is about to run — the argument every per-call binding on
 *  {@link governedHooks} receives, so a subject, a resource or a context
 *  attribute can be derived from the tool and the arguments it was called
 *  with. */
export interface HookCall {
  /** The Claude tool the SDK is about to run (`"WebSearch"`, `"Bash"`, …). */
  toolName: string;
  /** The arguments the model supplied for it. */
  toolInput: Record<string, unknown>;
}

/** A per-call binding on the hooks adapter: a fixed value, or a function of the
 *  call the SDK is about to make. */
export type HookBinding<T> = T | ((call: HookCall) => T);

const resolveHookBinding = <T>(b: HookBinding<T> | undefined, call: HookCall): T | undefined =>
  typeof b === "function" ? (b as (c: HookCall) => T)(call) : b;

export interface GovernedHooksOptions {
  /** The governor to authorize against. Defaults to the shared `govern`. */
  governor?: Watchlight;
  /** Map a Claude tool name to a governance intent. Defaults to identity
   *  (the intent is the tool name). Provide this to bind semantic intents,
   *  e.g. `(t) => ({ WebSearch: "research", Bash: "execute" }[t] ?? t)`. */
  intentFor?: (toolName: string) => string;
  /** Acting principal — a value, or `(call) => value` so the subject can come
   *  from the call the SDK is about to make. Build it with `principals`
   *  (`principals.user(sub)`). With none, the subject is the governor's agent,
   *  recorded as `Agent::"<name>"` — the adapter's default derivation. */
  principal?: HookBinding<string>;
  /** Agent name for these hooks, overriding the governor's — the same rename
   *  `as()` returns. */
  agent?: string;
  /** Map a call to its Cedar resource — return `undefined` to keep the default,
   *  `tool/<name>`. A mapping rather than a single value: one resource for
   *  every tool the agent has would collapse them onto one anchor and silently
   *  re-point every policy written against them. */
  resourceFor?: (call: HookCall) => string | undefined;
  /** Attributes for Cedar `context.*` — an object, or `(call) => object`. A
   *  policy whose verdict depends on `context` needs this; without it the
   *  context is empty and such a policy denies. */
  context?: HookBinding<Record<string, unknown>>;
  /** Human-in-the-loop hook. Called when the decision is `NeedsApproval`;
   *  return `true` to confirm — the call is re-authorized with a single-use
   *  approval and, on ALLOW, permitted. Return `false`, or leave the hook out,
   *  and the call is denied — the default for a `NeedsApproval` here.
   *  Fail-closed: a throwing hook denies. */
  onNeedsApproval?: OnNeedsApproval;
  /** Egress hook (PostToolUse). Awaited over the tool's raw response AFTER the
   *  tool ran and BEFORE the model sees it, with `{ intent, resource, principal,
   *  decisionId }` — the same `decisionId` the PreToolUse gate recorded for this
   *  call (joined by the SDK's `tool_use_id`; without one, no join and no
   *  `decision_id` on the egress record). Return a value to replace the output
   *  the model receives (`updatedToolOutput`); `undefined`/`null` passes it
   *  through. Fail-closed: if the hook throws or outruns
   *  {@link onResultTimeoutMs}, the model receives the opaque `"not authorized"`
   *  string instead of the raw output. Writes a value-free `egress` record. */
  onResult?: OnResult<unknown>;
  /** Internal deadline for `onResult`, in ms (default
   *  {@link DEFAULT_ON_RESULT_TIMEOUT_MS}). The PostToolUse matcher's SDK
   *  `timeout` (seconds) is set to `ceil(onResultTimeoutMs / 0.8 / 1000)` so this
   *  deadline always fires first and withholds the output. */
  onResultTimeoutMs?: number;
}

export interface GovernedHooksResult {
  /** Pass directly to the Claude Agent SDK: `query({ options: { hooks } })`. */
  hooks: HooksOption;
}

// Upper bound on PreToolUse decisions awaiting their PostToolUse event — a tool
// call that never reports back (SDK abort) must not grow this without bound.
const PENDING_CAP = 1024;

// Only a standard error NAME ever reaches stderr — never the message or stack,
// which a hook may have built from the payload it was inspecting.
const STD_ERROR_NAMES = new Set([
  "Error",
  "TypeError",
  "RangeError",
  "SyntaxError",
  "ReferenceError",
  "EvalError",
  "URIError",
  "AggregateError",
  "AbortError",
  "TimeoutError",
  "EgressTimeout",
]);
const safeErrorName = (e: unknown): string => {
  const n = (e as { name?: unknown } | null | undefined)?.name;
  return typeof n === "string" && STD_ERROR_NAMES.has(n) ? n : "Error";
};

/**
 * Build Claude Agent SDK hooks that gate every tool call through the in-process
 * Watchlight engine. Fail-closed. The hook never throws back to the SDK — a
 * governance error becomes a `deny`.
 */
export function governedHooks(options: GovernedHooksOptions = {}): GovernedHooksResult {
  const base = options.governor ?? govern;
  // A per-adapter `agent` is exactly a rename of the governor (same engine,
  // same policies, same trail) with a different name on it.
  const governor = options.agent ? base.as(options.agent) : base;
  // A sub-agent never approves its own call: a delegate's NeedsApproval is
  // approved through the root governor.
  if (options.onNeedsApproval) governor._refuseApprovalHook("governedHooks");
  const intentFor = options.intentFor ?? ((t: string) => t);
  const onResult = options.onResult;
  const timeoutMs = options.onResultTimeoutMs ?? DEFAULT_ON_RESULT_TIMEOUT_MS;
  if (!(Number.isFinite(timeoutMs) && timeoutMs > 0)) {
    throw new RangeError("onResultTimeoutMs must be a positive number of milliseconds");
  }

  // PreToolUse decision → PostToolUse egress correlation, keyed by the SDK's
  // tool_use_id. No id → no correlation (a name-based fallback would mis-join
  // concurrent calls of the same tool).
  const pending = new Map<string, EgressInfo>();
  const pendingKey = (ev: { tool_use_id?: string }, toolUseID?: string): string | undefined =>
    ev.tool_use_id ?? toolUseID;

  /** Everything the engine needs for one call, resolved from the bindings.
   *  Defaults: the governor's agent as the subject, `tool/<name>` as the
   *  resource, an empty context. */
  const callTerms = (toolName: string, toolInput: unknown) => {
    const call: HookCall = {
      toolName,
      toolInput: (toolInput ?? {}) as Record<string, unknown>,
    };
    return {
      intent: intentFor(toolName),
      principal: governor._principal(resolveHookBinding(options.principal, call)),
      resource: options.resourceFor?.(call) ?? `tool/${toolName}`,
      context: resolveHookBinding(options.context, call) ?? {},
    };
  };

  const preToolUse: HookCallback = async (input, toolUseID): Promise<HookOutput> => {
    const ev = input as PreToolUseHookInput;
    const toolName = ev.tool_name ?? "unknown";
    try {
      const { intent, principal, resource, context } = callTerms(toolName, ev.tool_input);
      // On a delegated governor the scope checks the named tool, as tool() does:
      // the action is the intent, not a tool.
      let d: AuthorizeResult = await governor._authorize(
        { principal, action: intent, resource, context },
        toolName
      );
      // A `NeedsApproval` is a hold, not a verdict: with a hook, a human can
      // confirm it and the call is re-authorized under a single-use approval.
      // Without a hook it is a denial.
      if (d.needsApproval && options.onNeedsApproval) {
        const confirmed = await options.onNeedsApproval({
          intent,
          resource,
          principal,
          decisionId: d.decisionId,
          reason: d.reason,
        });
        if (confirmed) {
          const approval = governor._mintApproval({ principal, action: intent, resource });
          const retry = await governor._authorize(
            { principal, action: intent, resource, context, approval },
            toolName
          );
          if (retry.allowed) d = retry;
        }
      }
      const { allowed, reason, decisionId, obligations } = d;
      const key = pendingKey(ev, toolUseID);
      if (allowed && onResult && key !== undefined) {
        if (pending.size >= PENDING_CAP) {
          const oldest = pending.keys().next().value;
          if (oldest !== undefined) pending.delete(oldest);
        }
        // The PostToolUse hook receives the decision's id AND its obligations.
        // `principal` is the subject the decision was recorded against, so the
        // egress record joins the decision record on both id and subject.
        const info: EgressInfo = { intent, resource, principal, decisionId };
        if (obligations) info.obligations = obligations;
        pending.set(key, info);
      }
      return {
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: allowed ? "allow" : "deny",
          ...(allowed ? {} : { permissionDecisionReason: reason || DENY_REASON }),
        },
      };
    } catch (e) {
      // Hooks must never throw back to the SDK; a governance error is
      // fail-closed — deny the tool call rather than let it through. The
      // model-facing reason stays OPAQUE (the same uniform string as any other
      // denial), so an internal error can't disclose anything to the caller and
      // can't be told apart from a policy deny. Only the error's standard NAME
      // goes to stderr for the developer — never its message or stack.
      // eslint-disable-next-line no-console
      console.error(`watchlight governance error (fail-closed): ${safeErrorName(e)}`);
      return {
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: "deny",
          permissionDecisionReason: DENY_REASON,
        },
      };
    }
  };

  if (!onResult) return { hooks: { PreToolUse: [{ hooks: [preToolUse] }] } };

  const postToolUse: HookCallback = async (input, toolUseID): Promise<HookOutput> => {
    const ev = input as PostToolUseHookInput;
    const toolName = ev.tool_name ?? "unknown";
    try {
      const key = pendingKey(ev, toolUseID);
      const info = key !== undefined ? pending.get(key) : undefined;
      if (key !== undefined) pending.delete(key);
      let egress = info;
      if (!egress) {
        // No PreToolUse decision on record for this call: the hook still runs,
        // and the egress record is written honestly without a decision_id. The
        // terms are resolved the way the gate resolves them, so the record
        // names the subject and resource that decision would have carried.
        // No decision checked these names, so they are checked here, exactly
        // as `authorize` would. A name that breaks a rule still leaves a trace:
        // a value-free egress record with placeholder names, marked withheld.
        // Then the error reaches the catch below, which withholds the output.
        // The raw value is never recorded.
        try {
          const { intent, principal, resource } = callTerms(toolName, ev.tool_input);
          egress = { intent: assertName(intent, "intent"), principal, resource: assertName(resource, "resource") };
        } catch (e) {
          governor._auditEgressRefused();
          throw e;
        }
      }
      const { value, replaced } = await governor._applyOnResult(ev.tool_response, onResult, egress, {
        timeoutMs,
      });
      return {
        hookSpecificOutput: {
          hookEventName: "PostToolUse",
          ...(replaced ? { updatedToolOutput: value } : {}),
        },
      };
    } catch (e) {
      // Fail-closed: the tool already ran, so the only thing left to protect is
      // what the model sees — replace the raw output with the opaque reason.
      // Nothing about the result or the error reaches the model; only the
      // error's standard name reaches stderr.
      // eslint-disable-next-line no-console
      console.error(`watchlight egress error (fail-closed): ${safeErrorName(e)}`);
      return {
        hookSpecificOutput: {
          hookEventName: "PostToolUse",
          updatedToolOutput: DENY_REASON,
        },
      };
    }
  };

  return {
    hooks: {
      PreToolUse: [{ hooks: [preToolUse] }],
      // SDK timeout (seconds) sits ABOVE our internal deadline so a slow hook is
      // withheld by us, never released by the SDK's timeout.
      PostToolUse: [{ hooks: [postToolUse], timeout: Math.ceil(timeoutMs / 0.8 / 1000) }],
    },
  };
}
