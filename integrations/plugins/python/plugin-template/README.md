# Watchlight Plugin Template

Forkable skeleton for building a Watchlight plugin for any AI agent
framework. Copy it, fill in the TODOs and run conformance.

<!-- TODO: replace <Framework>/<Vendor> with your framework and its trademark owner (or "their respective owners" if unsure). -->
> **Independent third-party plugin.** This is an independent integration built by Watchlight AI. It is **not affiliated with, endorsed by, or sponsored by** <Vendor>. `<Framework>` and related names are trademarks of <Vendor or "their respective owners">, used here nominatively only to describe compatibility.

> **SDK reference**: [`watchlight-core`](../watchlight-core/README.md)

---

## What this is

A complete, working "hello-world" plugin that:

- Exports `WatchlightTemplatePlugin` — the plugin class your
  customer code instantiates.
- Exports `translate_template_event` — the framework-event →
  canonical-`ExecutionEvent` translator.
- Exports `state_from_template_plugin` — a one-liner adapter for
  the Watchlight Beacon dashboard's governance card.
- Includes tests that pass as shipped (`tests/`), among them the
  conformance run (`tests/test_conformance.py`).

You replace the placeholder identifiers (`template`, `Template`)
with your framework's name, then wire your framework's lifecycle
callbacks in at the `TODO` markers.

---

## Fork → fill → ship in 7 steps

The test doubles and the conformance runner
(`watchlight-agent-sdk-testing`) are installed from this repository, so
start from a clone of it, in `integrations/plugins/python/`.

```bash
# 1. Copy the template (run this in integrations/plugins/python/)
PLUGINS="$PWD"
cp -r plugin-template ~/my-framework-plugin
cd ~/my-framework-plugin

# 2. Rename the package directory
mv watchlight_template watchlight_myframework

# 3. Search-and-replace identifiers (this is the macOS form of sed;
#    with GNU sed write `-i` in place of `-i ''`)
find . -type f \( -name '*.py' -o -name '*.toml' -o -name '*.md' \) \
    -exec sed -i '' \
    -e 's/watchlight_template/watchlight_myframework/g' \
    -e 's/WatchlightTemplate/WatchlightMyframework/g' \
    -e 's/template\./myframework./g' \
    -e 's/translate_template_/translate_myframework_/g' \
    -e 's/state_from_template_/state_from_myframework_/g' \
    {} \;
#    The command leaves these for you to change by hand:
#      - `name`, `description`, `authors` and the repository URL in
#        pyproject.toml
#      - URI_SCHEME in watchlight_myframework/traces.py (conformance
#        expects tool URIs to start with `myframework://`)
#      - the "template" framework string in
#        watchlight_myframework/plugin.py and state_adapter.py

# 4. Fill in the TODOs in watchlight_myframework/plugin.py
#    and watchlight_myframework/traces.py
$EDITOR watchlight_myframework/plugin.py
$EDITOR watchlight_myframework/traces.py

# 5. Install in dev mode + run tests
pip install -e "$PLUGINS/watchlight-core" \
    -e "$PLUGINS/watchlight-agent-sdk-testing" -e '.[dev]'
pytest

# 6. Run the conformance suite
python -m watchlight_core_testing.conformance watchlight_myframework

# 7. Build a wheel + ship to your customers
pip install build
python -m build
# → dist/watchlight_myframework-0.1.0-py3-none-any.whl
#   (once `name` in pyproject.toml is `watchlight-myframework`)
```

---

## The four TODOs

You fill in four things. Everything else is provided by
`watchlight-agent-sdk`.

### TODO 1: `start_run()` — open a governed session for your agent

In `watchlight_template/plugin.py`. Resolves the agent's name to its
id, opens a session, returns a `RunHandle`.

The session carries `application_id` — the AI application the run
belongs to — when one is set: per run on `start_run(...,
application_id=...)`, on the plugin constructor, or via
`WATCHLIGHT_APPLICATION_ID`. Keep all three going through
`watchlight_core.resolve_application_id` so empty / whitespace means
unset and a non-UUID is refused before any session opens. That is a
format check only: the server decides whether the agent belongs to the
application.

### TODO 2: Lifecycle hooks → `handle.authorize_action()`

Wire your framework's "about-to-run-a-tool" callback to call
`await handle.authorize_action(action, resource)`. Deny → raise
`PermissionError` (or your framework's equivalent); allow → proceed.

Where this lives depends on the framework's lifecycle model — see
the four reference plugins for examples:

- **LangGraph** (explicit primitives): wire into your graph node's
  body — see `../watchlight-langgraph/watchlight_langgraph/`
- **Google ADK** (callbacks): register the plugin on a `Runner`
  — see `../watchlight-adk/watchlight_adk/plugin.py`
- **AWS Bedrock** (decorator): wrap your Lambda action handlers
  — see `../watchlight-bedrock/watchlight_bedrock/`
- **Pydantic AI** (instrumented `Agent.run`, and a decorator on each
  tool) — see `../watchlight-pydantic-ai/`

### TODO 3: Event translator — `translate_template_event()`

In `watchlight_template/traces.py`. Pure function that maps one
framework callback dict to one canonical `ExecutionEvent` (or
`None` to drop). `assert_canonical_event` from
`watchlight_core_testing` checks the shape of the output;
`tests/test_conformance.py` shows how to call it.

### TODO 4: Optional — `plan_observed` emission

If your framework exposes a "plan" signal (the agent declared
intent to call N tools before calling them), emit a
`plan_observed` event. It records which tools the agent said it
would call.

For frameworks without a plan signal, skip this — the SDK supports
plan-less plugins.

---

## Reading list

Before you start, skim:

1. [`watchlight-core`](../watchlight-core/README.md) — the SDK.
2. [`events_schema.py`](../watchlight-core/watchlight_core/events_schema.py) — the canonical `ExecutionEvent` shape.
3. One of the four reference plugins — pick the closest fit to
   your framework's lifecycle model.

---

## Testing

The template's tests (`tests/`) pass as shipped. They use
`watchlight_core_testing.MockApdpClient`, so they run without a
server. When you fork, `tests/test_conformance.py` stays passing as
long as `start_run` and the run handle keep emitting canonical events.

You'll add framework-specific tests on top — most plugins ship with
~30-50 tests covering callback translation, plan emission, and the
error paths.
