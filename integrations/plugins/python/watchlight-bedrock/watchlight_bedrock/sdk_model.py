"""The botocore service-model check made when a client is wrapped.

botocore parses a response with the service model it ships, and drops every
field that model does not know. With an older botocore, a field the plugin's
checks read (an agent's ``orchestrationType`` or ``agentCollaboration``, the
``customOrchestrationTrace`` part of a trace, a ``toolUse`` block) never
reaches the plugin: it reads ``None`` and the check passes. So wrapping a
client checks that the client's own service model (``client.meta.service_model``)
has every member the plugin reads, and refuses the wrap with
:class:`SdkModelOutdated` when one is missing.

The check reads the model itself, not a version number: a botocore with
models loaded from ``AWS_DATA_PATH``, or a vendored copy, is judged by the
shapes it really has. A model that cannot be read is refused too. The result
is cached per service-model object.

The plugin declares no dependency on boto3 or botocore. :data:`MIN_BOTOCORE`
and :data:`MIN_BOTO3` are the oldest releases whose models have every member
(the README states them, and CI tests the plugin at exactly those releases).
"""

from __future__ import annotations

import threading
import weakref
from typing import Any, Mapping, Optional, Tuple

from .runtime import BedrockRequestRefused

__all__ = ["MIN_BOTO3", "MIN_BOTOCORE", "REQUIRED_MODEL_MEMBERS", "SdkModelOutdated", "require_service_model"]

#: The oldest botocore whose models have every member in
#: :data:`REQUIRED_MODEL_MEMBERS`, and the boto3 released with it.
MIN_BOTOCORE = "1.35.74"
MIN_BOTO3 = "1.35.74"

#: Every response member the plugin's checks read, per service, as
#: ``(operation, path)``. A path names members from the operation's output
#: shape, one per dot; a list is read through to its items, and an event
#: stream through to its events. ``tests/test_sdk_model.py`` fails when a
#: check reads a member this list does not name. A few members (memory,
#: prepared state, update times, return of control) are listed ahead of the
#: checks that will read them, so the floor already covers those checks.
REQUIRED_MODEL_MEMBERS: Mapping[str, Tuple[Tuple[str, str], ...]] = {
    "bedrock-agent": (
        # The alias is resolved to the versions it routes to.
        ("GetAgentAlias", "agentAlias.routingConfiguration.agentVersion"),
        # The working draft: custom orchestration, collaboration, prompt
        # override Lambda, memory and prepared state.
        ("GetAgent", "agent.orchestrationType"),
        ("GetAgent", "agent.customOrchestration"),
        ("GetAgent", "agent.agentCollaboration"),
        ("GetAgent", "agent.promptOverrideConfiguration.overrideLambda"),
        ("GetAgent", "agent.memoryConfiguration.enabledMemoryTypes"),
        ("GetAgent", "agent.agentStatus"),
        ("GetAgent", "agent.preparedAt"),
        ("GetAgent", "agent.updatedAt"),
        # A numbered version.
        ("GetAgentVersion", "agentVersion.agentCollaboration"),
        ("GetAgentVersion", "agentVersion.promptOverrideConfiguration.overrideLambda"),
        ("GetAgentVersion", "agentVersion.memoryConfiguration.enabledMemoryTypes"),
        # Action groups: every page, each group's state and signature.
        ("ListAgentActionGroups", "actionGroupSummaries.actionGroupId"),
        ("ListAgentActionGroups", "actionGroupSummaries.actionGroupState"),
        ("ListAgentActionGroups", "actionGroupSummaries.updatedAt"),
        ("ListAgentActionGroups", "nextToken"),
        ("GetAgentActionGroup", "agentActionGroup.actionGroupState"),
        ("GetAgentActionGroup", "agentActionGroup.parentActionSignature"),
        ("GetAgentActionGroup", "agentActionGroup.actionGroupExecutor.customControl"),
        ("GetAgentActionGroup", "agentActionGroup.updatedAt"),
        # Knowledge bases: every page, each base's id and state.
        ("ListAgentKnowledgeBases", "agentKnowledgeBaseSummaries.knowledgeBaseId"),
        ("ListAgentKnowledgeBases", "agentKnowledgeBaseSummaries.knowledgeBaseState"),
        ("ListAgentKnowledgeBases", "agentKnowledgeBaseSummaries.updatedAt"),
        ("ListAgentKnowledgeBases", "nextToken"),
    ),
    "bedrock-agent-runtime": (
        # The completion stream: the trace part that shows custom
        # orchestration, and return of control.
        ("InvokeAgent", "completion.trace.trace.customOrchestrationTrace"),
        ("InvokeAgent", "completion.returnControl"),
        # An action-group invocation in the trace: anything but a Lambda
        # execution ends the run.
        ("InvokeAgent", "completion.trace.trace.orchestrationTrace.invocationInput.actionGroupInvocationInput.executionType"),
        ("InvokeAgent", "completion.trace.trace.routingClassifierTrace.invocationInput.actionGroupInvocationInput.executionType"),
        ("InvokeInlineAgent", "completion.trace.trace.customOrchestrationTrace"),
        ("InvokeInlineAgent", "completion.returnControl"),
        ("InvokeInlineAgent", "completion.trace.trace.orchestrationTrace.invocationInput.actionGroupInvocationInput.executionType"),
        ("InvokeInlineAgent", "completion.trace.trace.routingClassifierTrace.invocationInput.actionGroupInvocationInput.executionType"),
    ),
    "bedrock-runtime": (
        # The tool uses of a Converse answer.
        ("Converse", "output.message.content.toolUse.name"),
        ("Converse", "output.message.content.toolUse.toolUseId"),
        ("Converse", "output.message.content.toolUse.input"),
        # The tool uses of a ConverseStream turn, and its end.
        ("ConverseStream", "stream.contentBlockStart.contentBlockIndex"),
        ("ConverseStream", "stream.contentBlockStart.start.toolUse.name"),
        ("ConverseStream", "stream.contentBlockStart.start.toolUse.toolUseId"),
        ("ConverseStream", "stream.contentBlockDelta.contentBlockIndex"),
        ("ConverseStream", "stream.contentBlockDelta.delta.toolUse.input"),
        ("ConverseStream", "stream.contentBlockStop.contentBlockIndex"),
        ("ConverseStream", "stream.messageStop"),
        # The InvokeModel answer body.
        ("InvokeModel", "body"),
    ),
}

_REASON = "sdk_model_outdated"


class SdkModelOutdated(BedrockRequestRefused):
    """The client's botocore service model lacks a member the plugin's
    checks read, or could not be read, so the client was not wrapped.
    ``missing`` names each absent member as ``"<Operation>.<path>"``."""

    def __init__(self, service: str, missing: Tuple[str, ...]) -> None:
        self.service = service
        self.missing = missing
        shown = ", ".join(missing[:4]) + (f" and {len(missing) - 4} more" if len(missing) > 4 else "")
        super().__init__(
            _REASON,
            f"the installed botocore's '{service}' model lacks {shown}, so responses would be read "
            f"without them; install botocore>={MIN_BOTOCORE} (boto3>={MIN_BOTO3})",
        )


#: Service model -> the members it lacks (empty when it has them all).
_checked: "weakref.WeakKeyDictionary[Any, Tuple[str, ...]]" = weakref.WeakKeyDictionary()
_checked_lock = threading.Lock()


def _member(shape: Any, name: str) -> Optional[Any]:
    """The member ``name`` of ``shape``, read through lists, or ``None``."""
    while getattr(shape, "type_name", None) == "list":
        shape = shape.member
    if getattr(shape, "type_name", None) != "structure":
        return None
    members = shape.members
    return members[name] if name in members else None


def missing_members(service_model: Any, service: str) -> Tuple[str, ...]:
    """The required members of ``service`` that ``service_model`` lacks.
    An operation the model does not have, or a model that cannot be read,
    counts as missing (fail closed)."""
    missing = []
    for operation, path in REQUIRED_MODEL_MEMBERS[service]:
        try:
            if operation not in service_model.operation_names:
                if f"{operation} (operation)" not in missing:
                    missing.append(f"{operation} (operation)")
                continue
            shape = service_model.operation_model(operation).output_shape
            for name in path.split("."):
                shape = _member(shape, name)
                if shape is None:
                    break
        except Exception:  # noqa: BLE001 - a model that cannot be read is refused
            shape = None
        if shape is None:
            missing.append(f"{operation}.{path}")
    return tuple(missing)


def require_service_model(client: Any, service: str) -> None:
    """Raise :class:`SdkModelOutdated` unless ``client``'s service model is
    the ``service`` model and has every member in
    :data:`REQUIRED_MODEL_MEMBERS`."""
    model = getattr(getattr(client, "meta", None), "service_model", None)
    if model is None or getattr(model, "service_name", None) != service:
        raise SdkModelOutdated(service, ("service model (unreadable)",))
    try:
        with _checked_lock:
            cached = _checked.get(model)
    except TypeError:  # not weakly referenceable: check every time
        cached = None
    if cached is None:
        cached = missing_members(model, service)
        try:
            with _checked_lock:
                _checked[model] = cached
        except TypeError:
            pass
    if cached:
        raise SdkModelOutdated(service, cached)

