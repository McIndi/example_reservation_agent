"""Agent tests: tool list, tool-call checks before MCP, and failure replies.

No network and no model. The chat client is a scripted fake and the MCP
call is replaced, so these run anywhere the agent's requirements install.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src import agent as agent_module
from src.agent import (
    SYSTEM_PROMPT_TEMPLATE,
    TOOL_FAILURE_REPLY,
    TOOL_PROGRESS,
    TOOLS,
    InvalidToolCall,
    ReservationAgent,
    validate_tool_call,
)

TOOL_NAMES = {
    "get_business_hours",
    "check_availability",
    "suggest_reservation_times",
    "book_reservation",
    "get_reservation",
    "cancel_reservation",
    "reschedule_reservation",
}


def test_tools_list_matches_the_tool_server():
    assert {t["function"]["name"] for t in TOOLS} == TOOL_NAMES
    assert set(TOOL_PROGRESS) == TOOL_NAMES


def test_business_hours_takes_no_arguments():
    hours = next(t for t in TOOLS if t["function"]["name"] == "get_business_hours")
    assert hours["function"]["parameters"]["properties"] == {}
    assert validate_tool_call("get_business_hours", "") == {}


def test_prompt_does_not_ask_for_a_name_to_find_a_reservation():
    assert "or their name" not in SYSTEM_PROMPT_TEMPLATE


# --- validate_tool_call ---------------------------------------------------

def test_valid_call_returns_parsed_arguments():
    args = validate_tool_call(
        "book_reservation", '{"customer_name": "Ann", "date": "2030-01-07", "time": "10:00"}'
    )
    assert args == {"customer_name": "Ann", "date": "2030-01-07", "time": "10:00"}


def test_empty_arguments_are_fine_when_nothing_is_required():
    assert validate_tool_call("suggest_reservation_times", None) == {}
    assert validate_tool_call("suggest_reservation_times", "{}") == {}


def test_unknown_tool_refused():
    with pytest.raises(InvalidToolCall, match="unknown tool"):
        validate_tool_call("delete_everything", "{}")


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", '"text"', "null", "3"])
def test_bad_json_or_non_object_refused(raw):
    with pytest.raises(InvalidToolCall):
        validate_tool_call("check_availability", raw)


@pytest.mark.parametrize(
    "name, raw",
    [
        ("check_availability", "{}"),
        ("check_availability", '{"date": null}'),
        ("book_reservation", '{"customer_name": "Ann", "date": "2030-01-07"}'),
        ("reschedule_reservation", '{"reservation_id": "a", "new_date": "2030-01-07"}'),
        ("cancel_reservation", '{"id": "a"}'),
    ],
)
def test_missing_required_field_refused(name, raw):
    with pytest.raises(InvalidToolCall, match="missing required"):
        validate_tool_call(name, raw)


# --- the agent loop -------------------------------------------------------

def _call(name, arguments, call_id="c1"):
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=raw))


class _Message(SimpleNamespace):
    def model_dump(self, exclude_none=True):
        out = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in self.tool_calls
            ]
        return out


def _reply(content=None, tool_calls=None):
    message = _Message(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        usage=None, choices=[SimpleNamespace(message=message, finish_reason="stop")]
    )


class _FakeChat:
    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        item = self._replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def make_agent(monkeypatch):
    monkeypatch.setenv("LLM_API_BASE", "http://llm.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "fake")
    sent: list[tuple[str, dict]] = []

    async def fake_call_tool(url, name, arguments, authorization=None):
        sent.append((name, arguments))
        return {"ok": True}

    monkeypatch.setattr(agent_module.mcp_client, "call_tool", fake_call_tool)

    def build(replies):
        agent = ReservationAgent()
        chat = _FakeChat(replies)
        agent._client = SimpleNamespace(chat=SimpleNamespace(completions=chat))
        return agent, chat

    return build, sent


def _run(agent, text="hi"):
    return asyncio.run(agent.invoke(text, "ctx"))


def test_valid_call_reaches_mcp(make_agent):
    build, sent = make_agent
    agent, _ = build([
        _reply(tool_calls=[_call("get_business_hours", "")]),
        _reply(content="Open 9 to 5."),
    ])
    assert _run(agent) == "Open 9 to 5."
    assert sent == [("get_business_hours", {})]


@pytest.mark.parametrize(
    "bad",
    [
        _call("delete_everything", {}),
        _call("check_availability", "{oops"),
        _call("book_reservation", {"customer_name": "Ann"}),
    ],
)
def test_invalid_call_never_reaches_mcp_and_completes_with_failure_reply(make_agent, bad):
    build, sent = make_agent
    agent, chat = build([_reply(tool_calls=[bad])])
    assert _run(agent) == TOOL_FAILURE_REPLY
    assert sent == []
    assert chat.calls == 1
    assert len(agent._histories["ctx"]) == 1  # only the system prompt is left


def test_one_bad_call_stops_the_good_one_beside_it(make_agent):
    build, sent = make_agent
    agent, _ = build([
        _reply(tool_calls=[
            _call("cancel_reservation", {"reservation_id": "a"}, "c1"),
            _call("check_availability", {}, "c2"),
        ]),
    ])
    assert _run(agent) == TOOL_FAILURE_REPLY
    assert sent == []


def test_llm_error_rolls_history_back(make_agent):
    build, _ = make_agent
    agent, _ = build([RuntimeError("model down")])
    with pytest.raises(RuntimeError):
        _run(agent)
    assert len(agent._histories["ctx"]) == 1


# --- the executor ---------------------------------------------------------

def test_executor_completes_the_task_when_the_agent_raises(monkeypatch):
    pytest.importorskip("a2a")
    from a2a.types import TaskState
    from src import agent_executor

    updates: list = []

    class FakeUpdater:
        def __init__(self, **kwargs):
            pass

        async def update_status(self, state, message=None):
            updates.append(state)

        async def add_artifact(self, parts):
            updates.append(parts)

    class FailingAgent:
        async def invoke(self, *args, **kwargs):
            raise ValueError("bad json from the model")

    class Queue:
        async def enqueue_event(self, event):
            pass

    monkeypatch.setattr(agent_executor, "TaskUpdater", FakeUpdater)
    monkeypatch.setattr(agent_executor, "get_message_text", lambda m: "hello")
    monkeypatch.setattr(agent_executor, "new_text_part", lambda text, media_type: text)
    task = SimpleNamespace(id="t", context_id="c")
    context = SimpleNamespace(current_task=task, message=object(), call_context=None)

    executor = agent_executor.ReservationAgentExecutor.__new__(agent_executor.ReservationAgentExecutor)
    executor._agent = FailingAgent()
    executor._tracer = agent_executor.tracing.get_tracer()
    asyncio.run(executor.execute(context, Queue()))

    assert updates[0] == [TOOL_FAILURE_REPLY]
    assert updates[-1] == TaskState.TASK_STATE_COMPLETED
