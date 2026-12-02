"""Scripted chat models for tests (tests only).

``ScriptedChatModel`` replays scripted turns in process, binds no tools and
makes no request; the ``plugin`` fixture allows its class as plain chat.
``scripted_anthropic`` builds a real ``ChatAnthropic`` whose provider
endpoint is a local server playing scripted answers, so the request goes
through the real ``anthropic`` SDK and the provider SDK gate.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

#: ``module:ClassName`` of :class:`ScriptedChatModel`, for allow-lists.
SCRIPTED_CHAT_MODEL = f"{__name__}:ScriptedChatModel"

PROMPT = {"messages": [{"role": "user", "content": "go"}]}


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted turns; counts its calls in ``calls`` (the async
    path runs ``_generate`` too)."""

    model_name: str = "scripted-local-model"
    calls: int = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        object.__setattr__(self, "calls", self.calls + 1)
        return super()._generate(*args, **kwargs)


def turns(*calls: Dict[str, Any], final: str = "done") -> Iterator[AIMessage]:
    """One AI turn per tool call (each a dict with ``name``, ``args``,
    ``id``), then a final answer."""
    out = [AIMessage(content="", tool_calls=[{**c, "type": "tool_call"}]) for c in calls]
    return iter(out + [AIMessage(content=final)])


def scripted(*calls: Dict[str, Any], final: str = "done") -> ScriptedChatModel:
    return ScriptedChatModel(messages=turns(*calls, final=final))


def call(name: str, args: Dict[str, Any] | None = None, call_id: str = "c1") -> Dict[str, Any]:
    return {"name": name, "args": args if args is not None else {"q": "x"}, "id": call_id}


def _as_messages_response(answer: AIMessage) -> Dict[str, Any]:
    content: List[Dict[str, Any]] = []
    if isinstance(answer.content, str) and answer.content:
        content.append({"type": "text", "text": answer.content})
    for c in answer.tool_calls:
        content.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]})
    return {
        "id": "msg_scripted",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": content or [{"type": "text", "text": ""}],
        "stop_reason": "tool_use" if answer.tool_calls else "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


class ScriptedEndpoint:
    """A local Anthropic Messages endpoint: answers in order, then the last
    one again. ``requests`` holds every request body received."""

    def __init__(self, answers: List[AIMessage]) -> None:
        self.answers = list(answers)
        self.requests: List[Dict[str, Any]] = []
        lock = threading.Lock()
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with lock:
                    endpoint.requests.append(json.loads(body or b"{}"))
                    answer = endpoint.answers[min(len(endpoint.requests), len(endpoint.answers)) - 1]
                payload = json.dumps(_as_messages_response(answer)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
