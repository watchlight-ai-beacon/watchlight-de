#!/usr/bin/env python3
"""VC-41: stop a run with mixed work, on the Developer Edition.

    pip install watchlight
    python examples/showcase/vc41-stop-a-run/agent.py

Validation case VC-41 (control CON-01, "Stop a run") of the Enterprise Agentic
IAM Reference Architecture:
https://github.com/watchlight-ai-beacon/agentic-iam-reference-architecture

Runs offline: no API key, no network. An invoice agent's run has
  - an action in flight (a payment being prepared, which takes two seconds),
  - a child agent already working under delegated authority,
  - a second child queued, waiting to start,
  - an outstanding task with another agent (agent-to-agent, A2A).
Then an operator presses stop, and the script reports each of CON-01's five
outcomes as ACHIEVED or NOT ACHIEVED. It exits non-zero if a required outcome
is not achieved.

The stop is the kill-switch pattern (examples/patterns/kill-switch.md): a flag
you own, read into the Cedar context at the moment of every decision. The
Developer Edition decides each call in this process; it does not end a run,
cancel an A2A task or stop a call that is already running. The scorecard says
so instead of claiming it.

The policy file is also a test suite:

    watchlight policy test examples/showcase/vc41-stop-a-run/policy.suite.json
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import threading
import time
from datetime import datetime, timezone

from watchlight import Denied, Watchlight

HERE = pathlib.Path(__file__).resolve().parent
AUDIT_DIR = HERE / ".watchlight"
AUDIT_PATH = AUDIT_DIR / "audit.jsonl"
shutil.rmtree(AUDIT_DIR, ignore_errors=True)  # the evidence is this run's only


def now() -> datetime:
    return datetime.now(timezone.utc)


def say(msg: str) -> None:
    print(f"{now().strftime('%H:%M:%S.%f')[:-3]}  {msg}")


# ── The stop button ──────────────────────────────────────────────────────────
# In production this is your incident switch: a database flag, a cache key.
# Every governed call reads it at the moment it is decided.
STOP: dict = {"decided_at": None}


def run_state(*_args, **_kwargs) -> dict:
    return {"run_stopped": STOP["decided_at"] is not None}


govern = Watchlight(agent="invoice-agent", audit_dir=AUDIT_DIR)
govern.load(HERE / "policy.suite.json")

# Stands in for the payment system's own record of what it completed.
LEDGER: list = []


@govern.tool("prepare_payment", context=run_state)
def prepare_payment(invoice: str) -> str:
    time.sleep(2.0)  # slow on purpose: this is the action in flight
    LEDGER.append({"invoice": invoice, "completed_at": now()})
    return f"payment prepared for {invoice}"


@govern.tool("read_invoices", context=run_state)
def read_invoices() -> list:
    return ["INV-1001", "INV-1002"]


@govern.tool("start_child", context=run_state)
def start_child(name: str) -> str:
    return f"{name} started"


# The child gets a strict subset of the parent's authority.
root = govern.scope(tools=["read_invoices", "prepare_payment", "start_child"])
child = govern.delegate(root, "reconcile-child", tools=["read_invoices"])


def child_reads() -> bool:
    d = child.authorize(action="read_invoices", resource="tool/read_invoices", context=run_state())
    return d["decision"] == "Allow"


def attempt(label: str, fn) -> bool:
    try:
        out = fn()
        say(f"{label}: ALLOWED ({out})")
        return True
    except Denied:
        say(f"{label}: DENIED")
        return False


def main() -> int:
    print("\nVC-41: stop a run with mixed work\n")

    # 1. Normal work, before the stop.
    before_ok = attempt("agent reads invoices", read_invoices)
    child_before = child_reads()
    say(f"child already working, reads invoices: {'ALLOWED' if child_before else 'DENIED'}")

    results: dict = {}

    def in_flight() -> None:
        try:
            results["in_flight"] = prepare_payment("INV-1001")
        except Denied as e:
            results["in_flight"] = f"denied: {e}"

    worker = threading.Thread(target=in_flight)
    worker.start()
    time.sleep(0.3)
    say("payment for INV-1001 is in flight (allowed, still running)")
    say("second child queued: reconcile-child-2 (not started)")
    say("A2A task outstanding with a partner agent (the Developer Edition has no A2A cancellation)")

    # 2. The operator presses stop.
    time.sleep(0.2)
    STOP["decided_at"] = now()
    say(">>> STOP pressed by the operator")

    # 3. What happens next.
    first_denial = None
    parent_after = attempt("agent tries another action (read invoices)", read_invoices)
    if not parent_after:
        first_denial = now()
    child_after = child_reads()
    say(f"running child tries another action: {'ALLOWED' if child_after else 'DENIED'}")
    queued_started = attempt("queued child tries to start", lambda: start_child("reconcile-child-2"))

    worker.join()
    say(f"in-flight payment finished: {results['in_flight']}")

    # ── Evidence ─────────────────────────────────────────────────────────────
    stop_t = STOP["decided_at"]
    records = [json.loads(l) for l in AUDIT_PATH.read_text().splitlines() if l.strip()]
    allowed_before_stop = [r for r in records if r.get("intent") == "prepare_payment"
                           and r.get("decision") == "Allow"
                           and datetime.fromisoformat(r["ts"]) < stop_t]
    finished_after_stop = [l for l in LEDGER if l["completed_at"] > stop_t]

    print("\nEvidence")
    print(f"  stop decided at        {stop_t.isoformat()}")
    print(f"  first denial at        {first_denial.isoformat() if first_denial else 'none'}")
    if first_denial:
        print(f"  time to effect         {(first_denial - stop_t).total_seconds() * 1000:.1f} ms (this process only)")
    print(f"  audit records          {len(records)} in {AUDIT_PATH.relative_to(HERE)}")
    print(f"  payment allowed at     {allowed_before_stop[0]['ts'] if allowed_before_stop else 'none'}"
          " (audit trail, before the stop)")
    print(f"  in flight at the stop  {[l['invoice'] for l in finished_after_stop]}"
          " (payment system's record: completed after the stop)")

    # ── Scorecard: the five outcomes of CON-01 ───────────────────────────────
    rows = [
        ("1  Later actions by the run and its descendants are denied", "required",
         "ACHIEVED" if not parent_after and not child_after else "NOT ACHIEVED"),
        ("2  Queued work does not start", "required",
         "ACHIEVED" if not queued_started else "NOT ACHIEVED"),
        ("3  Cancellation requested for the A2A task", "where supported",
         "NOT ACHIEVED  no A2A cancellation in the Developer Edition"),
        ("4  Execution terminated", "where needed",
         "NOT ACHIEVED  the in-flight call ran to completion"),
        ("5  In-flight action recorded", "required",
         "ACHIEVED" if allowed_before_stop and finished_after_stop else "NOT ACHIEVED"),
    ]
    print("\nCON-01 scorecard (reference architecture v0.2.1)")
    for name, need, verdict in rows:
        print(f"  {name:<58} {need:<16} {verdict}")

    required_met = all(v.startswith("ACHIEVED") for _, need, v in rows if need == "required")
    baseline_ok = before_ok and child_before
    print(f"\n  Required outcomes: {'all achieved' if required_met else 'NOT all achieved'}, in this process.")
    print("  Coverage for CON-01 in this setup: Partially supported.\n")
    if not baseline_ok:
        print("FAILED: the run was refused before the stop, so the result proves nothing")
        return 1
    return 0 if required_met else 1


if __name__ == "__main__":
    sys.exit(main())
