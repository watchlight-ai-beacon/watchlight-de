"""The botocore service-model check made when a client is wrapped.

botocore drops every response field its model does not know, so a check
that reads a field an older model lacks reads ``None`` and passes. Wrapping
a client refuses one whose model lacks any member the checks read
(``sdk_model_outdated``). The stub models here are the installed botocore's
own models with one member removed.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import io
import json
import re
from pathlib import Path
from typing import Any, List, Tuple

import boto3
import botocore
import botocore.session
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.model import ServiceModel
from botocore.parsers import create_parser

from watchlight_bedrock import (
    BedrockRequestRefused,
    GovernedBedrockAgentRuntime,
    GovernedBedrockRuntime,
    SdkModelOutdated,
)
from watchlight_bedrock import agent_runtime as agent_runtime_module
from watchlight_bedrock import sdk_model
from watchlight_bedrock.sdk_model import MIN_BOTO3, MIN_BOTOCORE, REQUIRED_MODEL_MEMBERS

PACKAGE = Path(__file__).resolve().parents[1]
CI = PACKAGE.parent / "ci"

#: Every (service, operation, path) the check requires.
ENTRIES = [(svc, op, path) for svc, entries in REQUIRED_MODEL_MEMBERS.items() for op, path in entries]


def _client(service: str, model: Any = None):
    client = boto3.client(service, region_name="us-east-1", config=Config(signature_version=UNSIGNED))
    if model is not None:
        client.meta._service_model = model
    return client


def _model_json(service: str) -> dict:
    loader = botocore.session.get_session().get_component("data_loader")
    return copy.deepcopy(loader.load_service_model(service, "service-2"))


def _without(service: str, operation: str, path: str) -> ServiceModel:
    """The installed ``service`` model with the last member of ``path``
    removed from its shape."""
    data = _model_json(service)
    shapes = data["shapes"]
    names = path.split(".")
    current = data["operations"][operation]["output"]["shape"]
    for i, name in enumerate(names):
        while shapes[current]["type"] == "list":
            current = shapes[current]["member"]["shape"]
        shape = shapes[current]
        if i == len(names) - 1:
            del shape["members"][name]
            if name in shape.get("required", []):
                shape["required"].remove(name)
        else:
            current = shape["members"][name]["shape"]
    return ServiceModel(data, service_name=service)


def _without_operation(service: str, operation: str) -> ServiceModel:
    data = _model_json(service)
    del data["operations"][operation]
    return ServiceModel(data, service_name=service)


def _wrap(service: str, model: Any) -> None:
    """Wrap clients the way a run does, with ``model`` on the ``service`` one."""
    if service == "bedrock-runtime":
        GovernedBedrockRuntime(_client(service, model), object())
        return
    runtime = _client("bedrock-agent-runtime", model if service == "bedrock-agent-runtime" else None)
    agents = _client("bedrock-agent", model if service == "bedrock-agent" else None)
    GovernedBedrockAgentRuntime(runtime, object(), agent_client=agents)


# ── the installed botocore passes ─────────────────────────────────────


@pytest.mark.parametrize("service", sorted(REQUIRED_MODEL_MEMBERS))
def test_installed_botocore_has_every_required_member(service: str) -> None:
    assert sdk_model.missing_members(_client(service).meta.service_model, service) == ()


@pytest.mark.parametrize("service", sorted(REQUIRED_MODEL_MEMBERS))
def test_wrapping_with_the_installed_botocore_passes(service: str) -> None:
    _wrap(service, None)


def test_a_get_agent_response_keeps_its_orchestration_fields() -> None:
    """Parsed through the installed botocore, the fields the checks read
    reach the plugin instead of being dropped."""
    client = _client("bedrock-agent")
    model = client.meta.service_model
    _wrap("bedrock-agent", model)
    body = {
        "agent": {
            "agentId": "AGENT12345",
            "agentName": "a",
            "agentArn": "arn:aws:bedrock:us-east-1:111122223333:agent/AGENT12345",
            "agentVersion": "DRAFT",
            "agentStatus": "PREPARED",
            "idleSessionTTLInSeconds": 600,
            "agentResourceRoleArn": "arn:aws:iam::111122223333:role/r",
            "createdAt": "2026-10-01T00:00:00Z",
            "updatedAt": "2026-10-01T00:00:00Z",
            "orchestrationType": "CUSTOM_ORCHESTRATION",
            "customOrchestration": {"executor": {"lambda": "arn:aws:lambda:us-east-1:111122223333:function:o"}},
            "agentCollaboration": "SUPERVISOR",
        }
    }
    parsed = create_parser(model.metadata["protocol"]).parse(
        {"status_code": 200, "headers": {}, "body": json.dumps(body).encode()},
        model.operation_model("GetAgent").output_shape,
    )
    agent = parsed["agent"]
    assert agent["orchestrationType"] == "CUSTOM_ORCHESTRATION"
    assert agent["customOrchestration"]["executor"]["lambda"].endswith(":o")
    assert agent["agentCollaboration"] == "SUPERVISOR"
    with pytest.raises(BedrockRequestRefused) as refused:
        agent_runtime_module._refuse_customer_lambdas(agent)
    assert refused.value.reason == "custom_orchestration_unsupported"
    with pytest.raises(BedrockRequestRefused) as refused:
        agent_runtime_module._refuse_supervisor(agent.get("agentCollaboration"))
    assert refused.value.reason == "supervisor_unsupported"


# ── a model without a member is refused at wrap ───────────────────────


@pytest.mark.parametrize(("service", "operation", "path"), ENTRIES, ids=[f"{s}:{o}.{p}" for s, o, p in ENTRIES])
def test_a_model_without_a_required_member_is_refused(service: str, operation: str, path: str) -> None:
    with pytest.raises(SdkModelOutdated) as refused:
        _wrap(service, _without(service, operation, path))
    assert refused.value.reason == "sdk_model_outdated"
    assert isinstance(refused.value, BedrockRequestRefused)
    assert f"{operation}.{path}" in refused.value.missing
    assert f"botocore>={MIN_BOTOCORE}" in str(refused.value)


@pytest.mark.parametrize(
    ("service", "operation"),
    sorted({(s, o) for s, o, _ in ENTRIES}),
)
def test_a_model_without_a_required_operation_is_refused(service: str, operation: str) -> None:
    with pytest.raises(SdkModelOutdated) as refused:
        _wrap(service, _without_operation(service, operation))
    assert f"{operation} (operation)" in refused.value.missing


class _UnreadableModel:
    service_name = "bedrock-runtime"

    @property
    def operation_names(self) -> List[str]:
        raise RuntimeError("cannot read the model")


class _Meta:
    def __init__(self, model: Any) -> None:
        self.service_model = model


class _Client:
    def __init__(self, model: Any) -> None:
        self.meta = _Meta(model)


@pytest.mark.parametrize(
    "client",
    [_Client(None), _Client(_UnreadableModel()), object()],
    ids=["no-model", "unreadable-model", "no-meta"],
)
def test_a_model_that_cannot_be_read_is_refused(client: Any) -> None:
    with pytest.raises(SdkModelOutdated) as refused:
        sdk_model.require_service_model(client, "bedrock-runtime")
    assert refused.value.reason == "sdk_model_outdated"


def test_a_model_of_another_service_is_refused() -> None:
    with pytest.raises(SdkModelOutdated):
        sdk_model.require_service_model(_client("bedrock-runtime"), "bedrock-agent")


def test_the_result_is_cached_per_service_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []
    real = sdk_model.missing_members

    def counting(model: Any, service: str) -> Tuple[str, ...]:
        calls.append(service)
        return real(model, service)

    monkeypatch.setattr(sdk_model, "missing_members", counting)
    outdated = _client("bedrock-runtime", _without("bedrock-runtime", "Converse", "output.message.content.toolUse.name"))
    for _ in range(3):
        with pytest.raises(SdkModelOutdated):
            sdk_model.require_service_model(outdated, "bedrock-runtime")
    assert calls == ["bedrock-runtime"]
    fresh = _client("bedrock-runtime", _without("bedrock-runtime", "Converse", "output.message.content.toolUse.name"))
    with pytest.raises(SdkModelOutdated):
        sdk_model.require_service_model(fresh, "bedrock-runtime")
    assert calls == ["bedrock-runtime", "bedrock-runtime"]


# ── the list covers every field the checks read ───────────────────────
#
# The checks run on responses whose every mapping records the members read
# from it, by path from the operation. Each path read must be a required
# member (or lead to one).


class _Rec(dict):
    def __init__(self, data: dict, path: Tuple[str, ...], log: set) -> None:
        super().__init__({k: _wrap_value(v, path + (k,), log) for k, v in data.items()})
        self._path, self._log = path, log

    def get(self, key: Any, default: Any = None) -> Any:
        self._log.add(self._path + (key,))
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:
        self._log.add(self._path + (key,))
        return super().__getitem__(key)

    def __contains__(self, key: Any) -> bool:
        self._log.add(self._path + (key,))
        return super().__contains__(key)


class _RecList(list):
    pass


def _wrap_value(value: Any, path: Tuple[str, ...], log: set) -> Any:
    if isinstance(value, dict):
        return _Rec(value, path, log)
    if isinstance(value, list):
        return _RecList(_wrap_value(v, path, log) for v in value)
    return value


#: Members a check reads that the model does not have, on purpose: a
#: numbered version does not report its orchestration (the working draft's
#: is checked instead, and the version must be granted by policy).
_READ_BUT_NOT_MODELLED = {
    ("GetAgentVersion", "agentVersion", "orchestrationType"),
    ("GetAgentVersion", "agentVersion", "customOrchestration"),
}


_T0 = datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc)


class _Agents:
    """A ``bedrock-agent`` client whose answers record what is read."""

    def __init__(self, log: set) -> None:
        self._log = log

    def _answer(self, op: str, data: dict) -> _Rec:
        return _Rec(data, (op,), self._log)

    def get_agent_alias(self, **_: Any) -> _Rec:
        return self._answer("GetAgentAlias", {"agentAlias": {"routingConfiguration": [{"agentVersion": "1"}]}})

    def get_agent(self, **_: Any) -> _Rec:
        return self._answer(
            "GetAgent",
            {
                "agent": {
                    "agentStatus": "PREPARED",
                    "preparedAt": _T0,
                    "updatedAt": _T0,
                    "orchestrationType": "DEFAULT",
                    "agentCollaboration": "DISABLED",
                    "promptOverrideConfiguration": {"promptConfigurations": []},
                }
            },
        )

    def get_agent_version(self, **_: Any) -> _Rec:
        return self._answer(
            "GetAgentVersion",
            {"agentVersion": {"agentCollaboration": "DISABLED", "promptOverrideConfiguration": {"promptConfigurations": []}}},
        )

    def list_agent_action_groups(self, **_: Any) -> _Rec:
        return self._answer(
            "ListAgentActionGroups",
            {"actionGroupSummaries": [{"actionGroupId": "G1", "actionGroupState": "ENABLED", "updatedAt": _T0}]},
        )

    def get_agent_action_group(self, **_: Any) -> _Rec:
        return self._answer(
            "GetAgentActionGroup",
            {
                "agentActionGroup": {
                    "actionGroupState": "ENABLED",
                    "parentActionSignature": "AMAZON.CodeInterpreter",
                    "updatedAt": _T0,
                }
            },
        )

    def list_agent_knowledge_bases(self, **_: Any) -> _Rec:
        return self._answer(
            "ListAgentKnowledgeBases",
            {
                "agentKnowledgeBaseSummaries": [
                    {"knowledgeBaseId": "KB12345678", "knowledgeBaseState": "ENABLED", "updatedAt": _T0}
                ]
            },
        )


class _Turn:
    def seal(self) -> None:
        pass


def _bare_runtime(log: set, op: str, response: dict) -> GovernedBedrockRuntime:
    """A runtime wrapper whose model call returns ``response`` recorded
    under ``op``, and whose decisions all allow."""
    rt = object.__new__(GovernedBedrockRuntime)

    async def gate(*_: Any, **__: Any) -> _Turn:
        return _Turn()

    async def call(*_: Any, **__: Any) -> Any:
        return _Rec(response, (op,), log)

    async def allow(*_: Any, **__: Any) -> None:
        return None

    rt._gate_request = gate  # type: ignore[method-assign]
    rt._call = call  # type: ignore[method-assign]
    rt._authorize_blocks = allow  # type: ignore[method-assign]
    rt._observe = allow  # type: ignore[method-assign]
    return rt


def _reads() -> set:
    log: set = set()

    # bedrock-agent: the definition of DRAFT and of a numbered version.
    agents = object.__new__(GovernedBedrockAgentRuntime)
    agents._agents = _Agents(log)
    agents._definitions = {}
    agents._definition_capabilities("AGENT12345", "ALIAS12345")
    agents._read_definition("AGENT12345", "DRAFT")

    # bedrock-agent-runtime: the completion stream watch, on both operations.
    for op in ("InvokeAgent", "InvokeInlineAgent"):
        lambda_call = {"invocationInput": {"actionGroupInvocationInput": {"executionType": "LAMBDA"}}}
        stream = _wrap_value(
            [
                {"trace": {"trace": {"orchestrationTrace": {}}}},
                {"trace": {"trace": {"orchestrationTrace": lambda_call}}},
                {"trace": {"trace": {"routingClassifierTrace": lambda_call}}},
                {"chunk": {}},
            ],
            (op, "completion"),
            log,
        )
        assert list(agent_runtime_module._watch_completion(stream, lambda _reason: None))

    # bedrock-runtime: Converse, ConverseStream and InvokeModel.
    converse = {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"text": "x"}, {"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {}}}],
            }
        }
    }
    asyncio.run(_bare_runtime(log, "Converse", converse).converse(modelId="m", messages=[]))

    events = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "t1", "name": "lookup"}}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"text": "x"}, "contentBlockIndex": 1}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"metadata": {}},
    ]

    async def drain() -> None:
        rt = _bare_runtime(log, "ConverseStream", {"stream": events})
        out = await rt.converse_stream(modelId="m", messages=[])
        assert [event async for event in out["stream"]]

    asyncio.run(drain())

    answer = json.dumps({"content": [{"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}]}).encode()
    rt = _bare_runtime(log, "InvokeModel", {})
    rt._call = lambda *_a, **_k: _async(_Rec({"body": io.BytesIO(answer)}, ("InvokeModel",), log))  # type: ignore[method-assign]
    request = json.dumps({"anthropic_version": "bedrock-2023-05-31", "messages": []})
    asyncio.run(rt.invoke_model(modelId="anthropic.claude", body=request))
    return log


async def _async(value: Any) -> Any:
    return value


def test_the_required_members_cover_every_field_the_checks_read() -> None:
    required = {(op, *path.split(".")) for entries in REQUIRED_MODEL_MEMBERS.values() for op, path in entries}
    reads = _reads()
    assert reads, "nothing was recorded"
    uncovered = sorted(
        read
        for read in reads
        if read not in _READ_BUT_NOT_MODELLED and not any(r[: len(read)] == read for r in required)
    )
    assert not uncovered, f"fields read that REQUIRED_MODEL_MEMBERS does not list: {uncovered}"
    # Every operation the checks read is in the list.
    assert {read[0] for read in reads} == {r[0] for r in required}


def test_the_unmodelled_reads_are_still_absent_from_the_model() -> None:
    """If a numbered version starts reporting its orchestration, the check
    on it reads real data and the member must join the required list."""
    model = _client("bedrock-agent").meta.service_model
    for op, *names in _READ_BUT_NOT_MODELLED:
        shape = model.operation_model(op).output_shape
        for name in names[:-1]:
            shape = shape.members[name]
        assert names[-1] not in shape.members, (op, names)


# ── the floor is the one CI tests and the README states ──────────────


def test_the_floor_lock_pins_the_stated_minimum() -> None:
    lock = (CI / "bedrock-min.txt").read_text(encoding="utf-8")
    assert re.search(rf"^botocore=={re.escape(MIN_BOTOCORE)} ", lock, re.M)
    assert re.search(rf"^boto3=={re.escape(MIN_BOTO3)} ", lock, re.M)


def test_the_readme_states_the_minimum() -> None:
    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    assert f"boto3 {MIN_BOTO3}" in readme
    assert f"botocore {MIN_BOTOCORE}" in readme


def test_the_installed_botocore_is_at_or_above_the_floor() -> None:
    def version(text: str) -> Tuple[int, ...]:
        return tuple(int(x) for x in text.split(".")[:3])

    assert version(botocore.__version__) >= version(MIN_BOTOCORE)
