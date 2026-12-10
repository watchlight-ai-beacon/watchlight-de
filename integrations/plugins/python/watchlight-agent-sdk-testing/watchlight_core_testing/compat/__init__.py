"""Cross-backend conformance harness.

The harness runs one standard scenario through a plugin twice: once against
the in-process engine (``InProcessClient``) and once against a networked
policy service (``ApdpClient``). It records what each backend decided and
what the plugin did, and :func:`compare` checks that the two runs agree,
step by step.

* :mod:`.scenario`: the scenario (policies, agent names, steps and
  the model script) and :func:`run_scenario`, which drives it.
* :mod:`.adapter`: the :class:`PluginAdapter` protocol an adapter for one
  plugin implements.
* :mod:`.recorder`: :class:`Recorder`, which wraps a backend and records
  every decision, spawn and ``publish_events`` call.
* :mod:`.compare`: the equality rules, and :func:`assert_fail_closed` for
  a leg run with the policy service stopped part way.
* :mod:`.intent`: the greenfield intent rows, one policy that reads
  ``context.execution.intent_provenance`` decided the same on both
  backends.
* :mod:`.adapters`: one adapter per plugin. Each needs its own extra, for
  example ``watchlight-agent-sdk-testing[compat-langchain]``.
"""

from __future__ import annotations

from .adapter import PluginAdapter, StepOutcome
from .compare import (
    CompareResult,
    CompatMismatch,
    assert_fail_closed,
    assert_same,
    compare,
    fail_closed_lineage_problems,
    fail_closed_problems,
    recording_problems,
)
from .intent import (
    APPROVAL_EQUIVALENCE,
    GREENFIELD_POLICY,
    INTENT_ROWS,
    LEG_EXCEPTIONS,
    IntentComparison,
    LegEquivalence,
    compare_intent_rows,
    compare_intent_rows_report,
    intent_policies,
    intent_row_problems,
    legs_equivalent,
    run_intent_rows,
)
from .recorder import Recorder, Recording
from .scenario import (
    STEPS,
    Script,
    ScenarioError,
    Step,
    StepKind,
    expectation_problems,
    policies,
    run_scenario,
)

__all__ = [
    "CompareResult",
    "CompatMismatch",
    "GREENFIELD_POLICY",
    "INTENT_ROWS",
    "IntentComparison",
    "LEG_EXCEPTIONS",
    "APPROVAL_EQUIVALENCE",
    "LegEquivalence",
    "legs_equivalent",
    "PluginAdapter",
    "Recorder",
    "Recording",
    "STEPS",
    "ScenarioError",
    "Script",
    "Step",
    "StepKind",
    "StepOutcome",
    "assert_fail_closed",
    "assert_same",
    "compare",
    "compare_intent_rows",
    "compare_intent_rows_report",
    "expectation_problems",
    "fail_closed_lineage_problems",
    "fail_closed_problems",
    "intent_policies",
    "intent_row_problems",
    "policies",
    "recording_problems",
    "run_intent_rows",
    "run_scenario",
]
