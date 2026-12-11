#!/usr/bin/env bash
# How this showcase is verified. Run it directly, or through
# examples/showcase/check.sh.
#
# Both lanes assert CON-01's required outcomes (later actions denied for the run
# and its child, queued work refused, the in-flight action recorded) and exit
# non-zero if one does not hold. Each lane deletes its own .watchlight first, so
# the evidence it reads is its own run's.
. "$(dirname "${BASH_SOURCE[0]}")/../_check_lib.sh"

generated .watchlight

suite policy.suite.json
lane "python" py agent.py
regenerate
lane "node"   node agent.mjs

finish
