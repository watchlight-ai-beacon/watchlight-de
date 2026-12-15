"""A tool call whose name is a malformed entity reference, or a typed name
whose entity type the engine's schema does not know (a model can send any
name), is refused as the request it is: the model gets ``REFUSED_MESSAGE``,
the run is not halted, and the next call is decided. The policy service
answers such a name with a ``400``; in process, the reference rule refuses
a malformed one and the engine refuses a schema-invalid one with its typed
``EngineRequestError``, both read as ``invalid_request``. Any other engine
failure is no answer and halts the run."""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import GovernanceUnavailable, InProcessClient
from watchlight_langchain import REFUSED_MESSAGE, WatchlightLangChainPlugin, create_governed_agent

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, call, scripted
from conftest import ROOT_SLUG

watchlight_engine = pytest.importorskip("watchlight_engine")

#: ``watchlight-engine`` 0.2.6 and later raise the typed ``EngineRequestError``
#: for a schema-invalid name; 0.2.5 raises a plain exception and the run halts.
TYPED_ENGINE = hasattr(watchlight_engine, "EngineRequestError")
needs_typed_engine = pytest.mark.skipif(not TYPED_ENGINE, reason="watchlight-engine < 0.2.6")

PERMIT_ALL = "permit(principal, action, resource);"

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _plugin(tmp_path: Any) -> WatchlightLangChainPlugin:
    return WatchlightLangChainPlugin(
        governance=InProcessClient(
            [{"name": "all", "code": PERMIT_ALL}], audit_path=str(tmp_path / "audit.jsonl")
        ),
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
        log_decisions=False,
    )


async def _run(plugin: Any, name: str) -> List[ToolMessage]:
    model = scripted(call(name, {"q": "x"}, "c1"), call("lookup", {"q": "x"}, "c2"))
    agent = create_governed_agent(model, [lookup], agent_slug=ROOT_SLUG, plugin=plugin)
    out = await agent.ainvoke(PROMPT)
    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


@pytest.mark.parametrize(
    "name",
    [
        'evil"tool', 'Foo::"bar', "Foo::bar", "look\x01up",
        pytest.param('Foo::"bar"', marks=needs_typed_engine),
        pytest.param('Ns::Tool::"x"', marks=needs_typed_engine),
    ],
)
async def test_a_malformed_tool_name_is_refused_and_the_run_goes_on(tmp_path, name):
    refused, looked_up = await _run(_plugin(tmp_path), name)
    assert refused.content == REFUSED_MESSAGE
    assert looked_up.status == "success" and ran == ["lookup"]


@needs_typed_engine
async def test_without_the_reference_rule_the_engine_refuses_and_the_run_goes_on(tmp_path, monkeypatch):
    # The engine refuses the malformed name with its typed EngineRequestError
    # too, so past the reference rule the run still goes on.
    import watchlight_core.in_process_client as ipc

    monkeypatch.setattr(ipc, "is_well_formed", lambda _term: True)
    refused, looked_up = await _run(_plugin(tmp_path), 'evil"tool')
    assert refused.content == REFUSED_MESSAGE
    assert looked_up.status == "success" and ran == ["lookup"]


async def test_an_engine_failure_halts_the_run(tmp_path):
    # Positive control: an engine failure (a RuntimeError, not the typed
    # request refusal) reads as no answer and halts the run.
    plugin = _plugin(tmp_path)
    client = plugin.apdp
    engine = client._engine

    class Failing:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            raise RuntimeError("authorize failed: internal engine failure")

    client._engine = Failing()
    with pytest.raises(GovernanceUnavailable):
        await _run(plugin, 'Foo::"bar"')
    assert ran == []


@pytest.mark.skipif(TYPED_ENGINE, reason="watchlight-engine >= 0.2.6")
async def test_on_an_engine_without_typed_errors_a_schema_invalid_name_halts(tmp_path):
    # watchlight-engine 0.2.5: the engine raises a plain exception for the
    # name, which is no answer, so the run halts and no tool runs.
    with pytest.raises(GovernanceUnavailable):
        await _run(_plugin(tmp_path), 'Foo::"bar"')
    assert ran == []
