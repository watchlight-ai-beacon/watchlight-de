"""One instrumenting plugin per process.

The ``Agent`` instrumentation is installed on the class, so the plugin that
installed it opens every governed run in the process. A second plugin is
therefore refused while the first is installed, whichever of the two has the
narrower policies; ``uninstall_instrumentation()`` is how a process switches
plugins. A tool bound to a run of one plugin is refused inside a run another
plugin opened.

Every case runs on the in-process engine, with real policies, so the
assertions are about which plugin's policies decided. The engine is
required here. Without it the tests fail; they never skip.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import warnings
from typing import Any, Callable, List, Optional, Tuple

import pytest

pytest.importorskip("pydantic_ai")

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from watchlight_core import GovernanceUnavailable, InProcessClient  # noqa: E402
from watchlight_pydantic_ai import (  # noqa: E402
    WatchlightPydanticAIPlugin,
    guarded_tool,
    install_instrumentation,
    is_instrumented,
    uninstall_instrumentation,
)
from watchlight_pydantic_ai import instrumentation  # noqa: E402
from watchlight_pydantic_ai import plugin as plugin_module  # noqa: E402
from watchlight_pydantic_ai.instrumentation import (  # noqa: E402
    _reset_contextvar_for_tests,
)

ENTRY_POINTS = ("run", "run_sync", "run_stream", "iter", "run_stream_sync")


@pytest.fixture(autouse=True)
def _clean_instrumentation():
    uninstall_instrumentation()
    _reset_contextvar_for_tests()
    yield
    uninstall_instrumentation()
    _reset_contextvar_for_tests()


def _permits(resource: str) -> List[dict]:
    return [
        {
            "name": "permit-one-tool",
            "code": (
                "permit(principal is Agent, "
                'action == Action::"execute", '
                f'resource == Resource::"{resource}");'
            ),
        }
    ]


def _allowing() -> InProcessClient:
    """A backend whose policies permit the ``web_search`` tool."""
    return InProcessClient(_permits("web_search"))


def _denying() -> InProcessClient:
    """A backend whose policies do not permit the ``web_search`` tool."""
    return InProcessClient(_permits("another_tool"))


def _model() -> FunctionModel:
    """Calls ``web_search`` once, then answers."""
    turns = iter([("web_search", {"query": "q"}), "done"])

    def respond(messages: Any, info: Any) -> ModelResponse:
        turn = next(turns)
        if isinstance(turn, str):
            return ModelResponse(parts=[TextPart(turn)])
        return ModelResponse(parts=[ToolCallPart(tool_name=turn[0], args=turn[1])])

    return FunctionModel(respond)


def _agent(
    name: str,
    ran: List[str],
    decorator: Optional[Callable[..., Any]] = None,
) -> Agent:
    """An agent with one guarded ``web_search`` tool that records its runs."""
    agent = Agent(_model(), name=name)

    @agent.tool_plain
    @(decorator or guarded_tool())
    async def web_search(query: str) -> str:
        ran.append(name)
        return "3 results"

    return agent


async def _run(agent: Agent) -> Tuple[str, Optional[BaseException]]:
    try:
        result = await agent.run("go")
    except Exception as exc:  # noqa: BLE001 - the test asserts on the class
        return "raised", exc
    return str(result.output), None


def _entry_points() -> dict:
    return {name: getattr(Agent, name) for name in ENTRY_POINTS}


def _assert_refused(construct: Callable[[], Any]) -> None:
    with pytest.raises(GovernanceUnavailable) as excinfo:
        construct()
    assert "uninstall_instrumentation()" in str(excinfo.value)


# ─── A second instrumenting plugin is refused ────────────────────────


def test_second_plugin_is_refused_after_the_first_ran() -> None:
    async def scenario() -> None:
        ran: List[str] = []
        WatchlightPydanticAIPlugin(governance=_allowing())
        output, error = await _run(_agent("first", ran))
        assert (output, error) == ("done", None)
        installed = _entry_points()

        _assert_refused(lambda: WatchlightPydanticAIPlugin(governance=_denying()))

        assert _entry_points() == installed

    asyncio.run(scenario())


def test_second_plugin_is_refused_when_the_first_never_ran() -> None:
    WatchlightPydanticAIPlugin(governance=_allowing())
    installed = _entry_points()

    _assert_refused(lambda: WatchlightPydanticAIPlugin(governance=_denying()))

    assert _entry_points() == installed


def test_second_plugin_is_refused_whichever_is_narrower() -> None:
    async def scenario() -> None:
        ran: List[str] = []
        WatchlightPydanticAIPlugin(governance=_denying())
        output, error = await _run(_agent("first", ran))
        assert isinstance(error, PermissionError)

        _assert_refused(lambda: WatchlightPydanticAIPlugin(governance=_allowing()))

        # The installed plugin still decides: nothing was replaced.
        output, error = await _run(_agent("second", ran))
        assert isinstance(error, PermissionError)
        assert ran == []

    asyncio.run(scenario())


def test_install_instrumentation_refuses_another_plugin() -> None:
    WatchlightPydanticAIPlugin(governance=_allowing())
    other = WatchlightPydanticAIPlugin(governance=_denying(), auto_instrument=False)
    installed = _entry_points()

    _assert_refused(lambda: install_instrumentation(other))

    assert _entry_points() == installed


def test_a_refused_plugin_does_not_take_over_later() -> None:
    """A refused construction leaves the first plugin installed and deciding."""

    async def scenario() -> None:
        ran: List[str] = []
        WatchlightPydanticAIPlugin(governance=_denying())
        with pytest.raises(GovernanceUnavailable):
            WatchlightPydanticAIPlugin(governance=_allowing())
        with pytest.raises(GovernanceUnavailable):
            WatchlightPydanticAIPlugin(governance=_allowing())

        output, error = await _run(_agent("agent", ran))
        assert isinstance(error, PermissionError)
        assert ran == []

    asyncio.run(scenario())


# ─── Switching plugins with uninstall_instrumentation() ──────────────


def test_after_uninstall_the_new_plugin_decides_a_deny() -> None:
    async def scenario() -> None:
        ran: List[str] = []
        WatchlightPydanticAIPlugin(governance=_allowing())
        output, error = await _run(_agent("first", ran))
        assert (output, error) == ("done", None)
        assert ran == ["first"]

        uninstall_instrumentation()
        assert not is_instrumented()
        WatchlightPydanticAIPlugin(governance=_denying())
        assert is_instrumented()

        output, error = await _run(_agent("second", ran))
        assert isinstance(error, PermissionError), (output, error)
        assert ran == ["first"], "the second plugin's policies deny this tool"

    asyncio.run(scenario())


def test_after_uninstall_the_new_plugin_decides_an_allow() -> None:
    async def scenario() -> None:
        ran: List[str] = []
        WatchlightPydanticAIPlugin(governance=_denying())
        output, error = await _run(_agent("first", ran))
        assert isinstance(error, PermissionError)
        assert ran == []

        uninstall_instrumentation()
        WatchlightPydanticAIPlugin(governance=_allowing())

        output, error = await _run(_agent("second", ran))
        assert (output, error) == ("done", None)
        assert ran == ["second"], "the second plugin's policies permit this tool"

    asyncio.run(scenario())


def test_the_plugin_method_uninstall_also_lets_a_new_plugin_install() -> None:
    first = WatchlightPydanticAIPlugin(governance=_allowing())
    first.uninstall_instrumentation()

    WatchlightPydanticAIPlugin(governance=_denying())

    assert is_instrumented()


# ─── The same plugin installs once ───────────────────────────────────


def test_installing_again_for_the_same_plugin_changes_nothing() -> None:
    async def scenario() -> None:
        ran: List[str] = []
        plugin = WatchlightPydanticAIPlugin(governance=_allowing())
        installed = _entry_points()

        install_instrumentation(plugin)
        install_instrumentation(plugin)

        assert _entry_points() == installed
        for name, entry in installed.items():
            original = getattr(entry, instrumentation._WL_PATCH_MARKER)
            assert not hasattr(original, instrumentation._WL_PATCH_MARKER), (
                f"Agent.{name} is wrapped twice"
            )
        output, error = await _run(_agent("agent", ran))
        assert (output, error) == ("done", None)
        assert ran == ["agent"]

    asyncio.run(scenario())


# ─── Plugins constructed at the same time ────────────────────────────


def test_only_one_of_several_plugins_constructed_at_once_installs() -> None:
    count = 8
    start = threading.Barrier(count)
    built: List[WatchlightPydanticAIPlugin] = []
    refused: List[BaseException] = []
    other: List[BaseException] = []
    record = threading.Lock()

    def construct() -> None:
        backend = _allowing()
        start.wait(timeout=30)
        try:
            plugin = WatchlightPydanticAIPlugin(governance=backend)
        except GovernanceUnavailable as exc:
            with record:
                refused.append(exc)
        except BaseException as exc:  # noqa: BLE001 - reported below
            with record:
                other.append(exc)
        else:
            with record:
                built.append(plugin)

    threads = [threading.Thread(target=construct) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert other == []
    assert len(built) == 1
    assert len(refused) == count - 1
    assert instrumentation._instrumentation_owner is built[0]
    for name in ENTRY_POINTS:
        original = getattr(getattr(Agent, name), instrumentation._WL_PATCH_MARKER)
        assert not hasattr(original, instrumentation._WL_PATCH_MARKER)


# ─── An install this module holds no record of ───────────────────────


def test_an_install_with_no_recorded_plugin_is_refused_until_uninstalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the module is reloaded its records are empty while ``Agent``
    is still patched for the earlier plugin."""
    original_run = Agent.run
    WatchlightPydanticAIPlugin(governance=_allowing())
    monkeypatch.setattr(instrumentation, "_installed_patches", [])
    monkeypatch.setattr(instrumentation, "_instrumentation_owner", None, raising=False)

    _assert_refused(lambda: WatchlightPydanticAIPlugin(governance=_denying()))

    uninstall_instrumentation()
    assert Agent.run is original_run
    WatchlightPydanticAIPlugin(governance=_denying())
    assert is_instrumented()


# ─── A plugin constructed with auto_instrument=False ─────────────────


def _logged_warnings(run: Callable[[], Any]) -> List[str]:
    messages: List[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                messages.append(record.getMessage())

    target = plugin_module.logger
    handler = _Capture(level=logging.WARNING)
    previous = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        run()
    finally:
        target.removeHandler(handler)
        target.setLevel(previous)
    return messages


def test_non_instrumenting_plugin_is_built_with_a_warning_and_installs_nothing() -> None:
    first = WatchlightPydanticAIPlugin(governance=_allowing())
    installed = _entry_points()

    messages = _logged_warnings(
        lambda: WatchlightPydanticAIPlugin(governance=_denying(), auto_instrument=False)
    )

    assert any("auto_instrument=False" in m for m in messages), messages
    assert _entry_points() == installed
    assert instrumentation._instrumentation_owner is first


def test_non_instrumenting_plugin_alone_logs_no_such_warning() -> None:
    messages = _logged_warnings(
        lambda: WatchlightPydanticAIPlugin(governance=_denying(), auto_instrument=False)
    )

    assert not any("auto_instrument=False" in m for m in messages), messages
    assert not is_instrumented()


@pytest.mark.parametrize("instrumenting_first", [True, False])
def test_tool_bound_to_another_plugins_run_is_refused(instrumenting_first: bool) -> None:
    """A tool decorated on a run of the non-instrumenting plugin, called in
    an ``Agent`` run the instrumenting plugin opened, does not run: neither
    plugin's run decides it."""

    async def scenario() -> None:
        ran: List[str] = []
        if instrumenting_first:
            WatchlightPydanticAIPlugin(governance=_allowing())
            manual = WatchlightPydanticAIPlugin(
                governance=_denying(), auto_instrument=False
            )
        else:
            manual = WatchlightPydanticAIPlugin(
                governance=_denying(), auto_instrument=False
            )
            WatchlightPydanticAIPlugin(governance=_allowing())
        handle = await manual.start_run("manual-agent")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            bound = handle.guarded_tool()

        output, error = await _run(_agent("agent", ran, decorator=bound))

        assert isinstance(error, GovernanceUnavailable), (output, error)
        assert "uninstall_instrumentation()" in str(error)
        assert ran == []

    asyncio.run(scenario())


def test_tool_bound_to_a_run_is_still_decided_by_that_run_outside_agent_runs() -> None:
    """With no ``Agent`` run in progress, a tool bound to a run of the
    non-instrumenting plugin is decided by that plugin's policies."""

    async def scenario() -> None:
        WatchlightPydanticAIPlugin(governance=_allowing())
        denying = WatchlightPydanticAIPlugin(
            governance=_denying(), auto_instrument=False
        )
        handle = await denying.start_run("manual-agent")
        ran: List[str] = []

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)

            @handle.guarded_tool()
            async def web_search(query: str) -> str:
                ran.append("manual")
                return "3 results"

        async with handle:
            with pytest.raises(PermissionError):
                await web_search("q")
        assert ran == []

    asyncio.run(scenario())
