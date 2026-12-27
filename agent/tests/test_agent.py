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
    CAP_REPLY,
    MAX_TOOL_ROUNDS,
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
        self.kwargs: list[dict] = []

    async def create(self, **kwargs):
        self.calls += 1
        self.kwargs.append(kwargs)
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


# --- rollback, the round cap, and changes that must be reported -----------

BOOKED = {"id": "r-17", "customer_name": "Zed Quux", "date": "2030-01-07",
          "time": "10:00", "status": "booked"}
BOOK_ARGS = {"customer_name": "Zed Quux", "date": "2030-01-07", "time": "10:00"}


def _script_tool(monkeypatch, handler):
    """Replace the MCP call with handler(name, arguments) -> result or raise."""
    sent: list[str] = []

    async def fake(url, name, arguments, authorization=None):
        sent.append(name)
        return handler(name, arguments)

    monkeypatch.setattr(agent_module.mcp_client, "call_tool", fake)
    return sent


def test_transport_failure_rolls_back_only_this_turn(make_agent, monkeypatch):
    build, _ = make_agent
    agent, _ = build([
        _reply(content="Hello."),
        _reply(tool_calls=[_call("check_availability", {"date": "2030-01-07"})]),
    ])
    assert _run(agent) == "Hello."
    kept = list(agent._histories["ctx"])

    def boom(name, args):
        raise ConnectionError("gateway down")

    _script_tool(monkeypatch, boom)
    assert _run(agent) == TOOL_FAILURE_REPLY
    assert agent._histories["ctx"] == kept


def test_last_round_offers_no_tools_and_returns_its_words(make_agent):
    build, sent = make_agent
    looping = [_reply(tool_calls=[_call("get_business_hours", "", f"c{i}")])
               for i in range(MAX_TOOL_ROUNDS)]
    agent, chat = build(looping + [_reply(content="Open weekdays 9 to 5.")])
    assert _run(agent) == "Open weekdays 9 to 5."
    assert chat.calls == MAX_TOOL_ROUNDS + 1
    assert all("tools" in k for k in chat.kwargs[:-1])
    assert "tools" not in chat.kwargs[-1]
    assert len(sent) == MAX_TOOL_ROUNDS
    # the notice is sent with the last round only, never stored
    assert "tool limit" in chat.kwargs[-1]["messages"][-1]["content"]
    assert all("tool limit" not in str(m) for m in agent._histories["ctx"])


def test_last_round_that_asks_for_a_tool_runs_nothing(make_agent):
    build, sent = make_agent
    rounds = [_reply(tool_calls=[_call("get_business_hours", "", f"c{i}")])
              for i in range(MAX_TOOL_ROUNDS + 1)]
    agent, chat = build(rounds)
    assert _run(agent) == CAP_REPLY
    assert len(sent) == MAX_TOOL_ROUNDS
    assert chat.calls == MAX_TOOL_ROUNDS + 1


def test_booking_is_reported_when_the_cap_hides_it(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: BOOKED if name == "book_reservation" else ["10:30"])
    rounds = [_reply(tool_calls=[_call("book_reservation", BOOK_ARGS, "c0")])]
    rounds += [_reply(tool_calls=[_call("check_availability", {"date": "2030-01-07"}, f"c{i}")])
               for i in range(1, MAX_TOOL_ROUNDS)]
    rounds += [_reply(content="Sorry, I lost track of that.")]
    agent, _ = build(rounds)
    reply = _run(agent)
    assert "r-17" in reply and "2030-01-07 at 10:00" in reply


def test_reply_that_already_names_the_booking_is_left_alone(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: BOOKED)
    agent, _ = build([
        _reply(tool_calls=[_call("book_reservation", BOOK_ARGS)]),
        _reply(content="You are booked, id r-17."),
    ])
    assert _run(agent) == "You are booked, id r-17."


def test_failure_after_a_booking_does_not_say_nothing_was_booked(make_agent, monkeypatch):
    build, _ = make_agent

    def handler(name, args):
        if name == "book_reservation":
            return BOOKED
        raise ConnectionError("gateway down")

    _script_tool(monkeypatch, handler)
    agent, _ = build([
        _reply(tool_calls=[_call("book_reservation", BOOK_ARGS, "c1")]),
        _reply(tool_calls=[_call("cancel_reservation", {"reservation_id": "x"}, "c2")]),
    ])
    reply = _run(agent)
    assert "r-17" in reply
    assert "Nothing has been booked" not in reply
    assert len(agent._histories["ctx"]) == 1


def test_cancel_and_reschedule_are_described(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: {"id": "r-9", "date": "2030-02-04",
                                                  "time": "09:30", "status": "booked"})
    rounds = [_reply(tool_calls=[_call("reschedule_reservation",
                                       {"reservation_id": "r-9", "new_date": "2030-02-04",
                                        "new_time": "09:30"}, "c0")])]
    rounds += [_reply(tool_calls=[_call("get_business_hours", "", f"c{i}")])
               for i in range(1, MAX_TOOL_ROUNDS)]
    rounds += [_reply(content="Done.")]
    agent, _ = build(rounds)
    assert "Moved reservation r-9 to 2030-02-04 at 09:30." in _run(agent)


def test_early_text_answer_still_names_the_booking(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: BOOKED)
    agent, _ = build([
        _reply(tool_calls=[_call("book_reservation", BOOK_ARGS)]),
        _reply(content="All sorted."),
    ])
    reply = _run(agent)
    assert reply.startswith("All sorted.")
    assert "r-17" in reply and "2030-01-07 at 10:00" in reply


def test_model_failure_after_a_booking_reports_it(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: BOOKED)
    agent, _ = build([
        _reply(tool_calls=[_call("book_reservation", BOOK_ARGS)]),
        RuntimeError("model down"),
    ])
    reply = _run(agent)
    assert "r-17" in reply
    assert "Nothing has been booked" not in reply
    assert len(agent._histories["ctx"]) == 1


# --- spans carry shape, not customer text ----------------------------------

def _provider():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _span_text(exporter) -> str:
    parts = []
    for span in exporter.get_finished_spans():
        parts.append(str(dict(span.attributes)))
        parts.append(str(span.status.description))
        parts.extend(str(e.attributes) for e in span.events)
    return " ".join(parts)


def test_tool_spans_do_not_hold_the_customer_name(make_agent, monkeypatch):
    build, _ = make_agent
    _script_tool(monkeypatch, lambda name, args: BOOKED)
    agent, _ = build([
        _reply(tool_calls=[_call("book_reservation", BOOK_ARGS)]),
        _reply(content="Booked."),
    ])
    provider, exporter = _provider()
    agent._tracer = provider.get_tracer("t")
    _run(agent)
    text = _span_text(exporter)
    assert "Zed" not in text and "Quux" not in text
    assert "object with keys" in text


def test_failed_tool_span_keeps_the_exception_message_out(make_agent, monkeypatch):
    build, _ = make_agent

    def handler(name, args):
        raise RuntimeError("no route for Zed Quux")

    _script_tool(monkeypatch, handler)
    agent, _ = build([_reply(tool_calls=[_call("book_reservation", BOOK_ARGS)])])
    provider, exporter = _provider()
    agent._tracer = provider.get_tracer("t")
    assert _run(agent) == TOOL_FAILURE_REPLY
    text = _span_text(exporter)
    assert "Quux" not in text
    assert "RuntimeError" in text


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


def test_executor_span_holds_lengths_not_words(monkeypatch):
    pytest.importorskip("a2a")
    from src import agent_executor

    class FakeUpdater:
        def __init__(self, **kwargs):
            pass

        async def update_status(self, state, message=None):
            pass

        async def add_artifact(self, parts):
            pass

    class EchoAgent:
        async def invoke(self, *args, **kwargs):
            return "Booked for Zed Quux."

    class Queue:
        async def enqueue_event(self, event):
            pass

    monkeypatch.setattr(agent_executor, "TaskUpdater", FakeUpdater)
    monkeypatch.setattr(agent_executor, "get_message_text", lambda m: "Book me, I am Zed Quux")
    monkeypatch.setattr(agent_executor, "new_text_part", lambda text, media_type: text)
    provider, exporter = _provider()
    task = SimpleNamespace(id="t", context_id="c")
    context = SimpleNamespace(current_task=task, message=object(), call_context=None)
    executor = agent_executor.ReservationAgentExecutor.__new__(agent_executor.ReservationAgentExecutor)
    executor._agent = EchoAgent()
    executor._tracer = provider.get_tracer("t")
    asyncio.run(executor.execute(context, Queue()))

    text = _span_text(exporter)
    assert "Quux" not in text
    assert "text of 22 characters" in text
