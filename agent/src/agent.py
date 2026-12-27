"""Conversation engine for the reservation agent.

Reads LLM_API_BASE / LLM_MODEL / LLM_API_KEY the same way every other
Rossoctl example agent does (see
docs/how-to-guides/point-rossoctl-agents-at-a-provider.md in this repo),
and calls the reservation MCP tool at MCP_URL for every availability,
booking, cancellation, or reschedule question - the model never invents
a slot or reservation id on its own.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from openai import AsyncOpenAI
from opentelemetry.trace import SpanKind, Status, StatusCode

from . import mcp_client, tracing

MCP_URL = os.environ.get("MCP_URL", "http://reservation-tool-mcp:8000/mcp")

# MCP Gateway republishes a registered tool under the toolPrefix from its
# MCPServerRegistration, so the same function this agent knows as
# check_availability is reservation_check_availability once it is behind the
# gateway. The model keeps seeing the short names, which keeps the prompt
# readable; the prefix is added on the way out. Empty by default, because
# MCP_URL defaults to the tool Service directly, where there is no prefix.
MCP_TOOL_PREFIX = os.environ.get("MCP_TOOL_PREFIX", "")

# One LLM call has to finish inside the caller's gap budget. Rossoctl's chat
# proxy allows 120s between SSE events, and OpenShift's router cuts an idle
# connection sooner than that by default, so a call that runs longer than this
# should fail cleanly instead of hanging. openai-python's own defaults are 600s
# with 2 retries, which turns one slow call into a 30-minute stall.
LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "90"))

# How often to re-emit a status line while one step is in flight. The caller's
# timeout applies to the gap between SSE events, so a beat well under the
# tightest ceiling in the path keeps a slow round alive however long inference
# takes. OpenShift's router is the tightest one at 30s of inactivity by
# default, which is why this is not simply set to a minute.
HEARTBEAT_SECONDS = float(os.environ.get("HEARTBEAT_SECONDS", "10"))

# Ollama's OpenAI-compatible endpoint defaults to a high temperature when
# unset, which made tool-call decisions inconsistent run to run on the small
# CPU-served model this agent talks to by default. A low temperature plus a
# fixed seed makes rehearsal reproducible instead of different every attempt.
LLM_TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.2"))
LLM_SEED = int(os.environ.get("LLM_SEED", "42"))

SYSTEM_PROMPT_TEMPLATE = """You are a scheduling assistant. You book 30-minute
reservations, Monday-Friday, 09:00-17:00. Today's date is {today}.

Rules:
- Never state or assume an available slot, a reservation id, or a
  business-hours rule yourself. Always call a tool to check or change
  real availability and reservations.
- When a customer wants to book and has not named a date/time, call
  suggest_reservation_times, then offer every option it returned,
  each with its real date and time from the tool result.
- If the customer names a date/time, call check_availability for that
  date. If it is free, confirm it back to them before booking. If it
  is taken, call suggest_reservation_times starting from that date and
  offer three alternatives.
- Only call book_reservation after the customer has clearly agreed to
  one specific date and time.
- For a cancellation or reschedule, get the reservation id from the
  customer (ask for it if they do not give one), then
  call cancel_reservation or reschedule_reservation.
- After a successful tool call, confirm what happened in plain
  language: the date, time, and reservation id.
- Keep replies short and concrete.

Format:
Whenever you offer more than one time, put each on its own line as a
bullet, shaped "- <weekday> <day> <month> at <h:mm am/pm>". Never run
several times together in one sentence, and never write "these times"
or "the following times" without listing them. Introduce them in one
short line, then the bullets, then ask which one works.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_business_hours",
            "description": "Return the business days, opening hours and reservation length.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "suggest_reservation_times",
            "description": "Suggest the next open 30-minute reservation slots.",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 3},
                    "earliest_date": {"type": "string", "description": "YYYY-MM-DD"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_availability",
            "description": "List open 30-minute slots for one date.",
            "parameters": {
                "type": "object",
                "properties": {"date": {"type": "string", "description": "YYYY-MM-DD"}},
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_reservation",
            "description": "Book a 30-minute reservation at an agreed date and time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string"},
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "time": {"type": "string", "description": "HH:MM"},
                },
                "required": ["customer_name", "date", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_reservation",
            "description": "Look up one reservation by id.",
            "parameters": {
                "type": "object",
                "properties": {"reservation_id": {"type": "string"}},
                "required": ["reservation_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_reservation",
            "description": "Cancel an existing reservation.",
            "parameters": {
                "type": "object",
                "properties": {"reservation_id": {"type": "string"}},
                "required": ["reservation_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_reservation",
            "description": "Move an existing reservation to a new date and time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reservation_id": {"type": "string"},
                    "new_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "new_time": {"type": "string", "description": "HH:MM"},
                },
                "required": ["reservation_id", "new_date", "new_time"],
            },
        },
    },
]

# Rounds in which the model may call tools. One more round follows, with no
# tools offered, so it has to answer in words.
MAX_TOOL_ROUNDS = 4

# Tools that change a reservation. A turn that got one of these through has
# changed state, and the customer must be told what changed.
STATE_CHANGING_TOOLS = {"book_reservation", "cancel_reservation", "reschedule_reservation"}

# Sent only with the last round, which has no tools. Not stored in history.
FINAL_ROUND_NOTICE = (
    "The tool limit for this turn is reached. Do not call tools. Reply to the "
    "customer now with what was done and what is still open."
)

# Every round re-sends the whole history, so an unbounded history makes each
# turn slower than the last. That bites hardest on CPU-only inference, where
# prompt evaluation is not free.
MAX_HISTORY_MESSAGES = 24

# Shown to the customer while a tool call is in flight. On a slow model this is
# the only thing they see for tens of seconds, so name the actual step.
TOOL_PROGRESS = {
    "get_business_hours": "Checking business hours...",
    "suggest_reservation_times": "Looking for open times...",
    "check_availability": "Checking that date...",
    "book_reservation": "Booking that slot...",
    "get_reservation": "Looking up that reservation...",
    "cancel_reservation": "Cancelling that reservation...",
    "reschedule_reservation": "Moving that reservation...",
}

# Called with a short status line at each step of a turn. agent_executor passes
# one that pushes an A2A status update, which reaches the UI as its own SSE
# event and keeps the connection from going quiet.
ProgressCallback = Callable[[str], Awaitable[None]]

# What the customer sees when a tool call could not be completed. Saying that
# nothing was booked matters: the failure modes here are auth and network, and
# a customer left unsure whether a booking landed is worse off than one told
# plainly that it did not.
TOOL_FAILURE_REPLY = (
    "I couldn't reach the scheduling system just now, so I don't have a real "
    "answer for you. Nothing has been booked or changed. Please try again in a "
    "moment."
)

CAP_REPLY = (
    "I'm having trouble finishing that through the scheduling tool right "
    "now. Could you try again in a moment?"
)

logger = logging.getLogger(__name__)

# The model's tool calls are untrusted input. Only these names go to MCP, and
# each one must carry the fields TOOLS documents as required.
_REQUIRED_FIELDS = {
    t["function"]["name"]: t["function"]["parameters"].get("required", []) for t in TOOLS
}


class InvalidToolCall(ValueError):
    """The model asked for a tool call this agent will not send."""


def validate_tool_call(name: str, raw_arguments: str | None) -> dict:
    """Check one model tool call before it goes to MCP.

    Returns the parsed arguments. Raises InvalidToolCall for a name outside
    TOOLS, arguments that are not a JSON object, or a missing required field.
    """
    if name not in _REQUIRED_FIELDS:
        raise InvalidToolCall(f"unknown tool '{name}'")
    try:
        arguments = json.loads(raw_arguments or "{}")
    except json.JSONDecodeError as exc:
        raise InvalidToolCall(f"arguments for {name} are not valid JSON") from exc
    if not isinstance(arguments, dict):
        raise InvalidToolCall(f"arguments for {name} are not a JSON object")
    missing = [f for f in _REQUIRED_FIELDS[name] if arguments.get(f) is None]
    if missing:
        raise InvalidToolCall(f"{name} is missing required field(s): {', '.join(missing)}")
    return arguments


def _describe(exc: BaseException, limit: int = 6) -> str:
    """Flatten an exception into something a log line can carry.

    A transport failure arrives as an ExceptionGroup whose str() is only
    "unhandled errors in a TaskGroup (1 sub-exception)", which names
    nothing at all. The cause sits in the group's members and in __cause__
    chains, so walk both and report what is actually there.
    """
    seen: set[int] = set()
    parts: list[str] = []
    queue: list[BaseException] = [exc]
    while queue and len(parts) < limit:
        current = queue.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            queue.extend(current.exceptions)
            continue
        parts.append(f"{type(current).__name__}: {current}")
        if current.__cause__ is not None:
            queue.append(current.__cause__)
    return " <- ".join(parts) if parts else f"{type(exc).__name__}: {exc}"


def _summarize(result: Any) -> str:
    """Describe a tool result in shape only, never in content.

    Answers "did three options actually come back" when the model's reply
    does not match what the tool returned, which is otherwise invisible
    from outside the process. Customer names and booking details stay out
    of the log.
    """
    if isinstance(result, list):
        return f"list of {len(result)}"
    if isinstance(result, dict):
        return f"object with keys {sorted(result)}"
    return type(result).__name__


def shape(value: Any) -> str:
    """Describe a value for a span without copying it.

    Customer text and tool payloads carry names and booking details, so spans
    get the shape only: key names, list lengths, text length.
    """
    if isinstance(value, str):
        return f"text of {len(value)} characters"
    return _summarize(value)


def _describe_change(tool: str, result: Any) -> str:
    """One plain sentence for a reservation change the tool confirmed."""
    data = result if isinstance(result, dict) else {}
    where = f"{data.get('date', '?')} at {data.get('time', '?')}"
    rid = data.get("id", "unknown id")
    if tool == "book_reservation":
        return f"Booked reservation {rid} for {where}."
    if tool == "reschedule_reservation":
        return f"Moved reservation {rid} to {where}."
    return f"Cancelled reservation {rid}."


def _failure_reply(changes: list[str]) -> str:
    """The failure sentence, corrected when earlier steps of the turn landed."""
    if not changes:
        return TOOL_FAILURE_REPLY
    return (
        "I couldn't finish that. Before the problem, this went through: "
        + " ".join(changes)
        + " Nothing else was changed. Please check the rest and try again."
    )


def _with_changes(reply: str, changes: list[str], ids: list[str]) -> str:
    """Make sure a reply names every change, adding what it left out."""
    if not changes or all(i in reply for i in ids):
        return reply
    return (reply.rstrip() + "\n\n" + " ".join(changes)).strip()


class ReservationAgent:
    """Holds one chat client and a per-conversation message history."""

    def __init__(self) -> None:
        self._client = AsyncOpenAI(
            base_url=os.environ["LLM_API_BASE"],
            api_key=os.environ.get("LLM_API_KEY", "unused"),
            timeout=LLM_TIMEOUT_SECONDS,
            max_retries=0,
        )
        self._model = os.environ["LLM_MODEL"]
        self._histories: dict[str, list[dict]] = {}
        self._tracer = tracing.get_tracer()

    def _history(self, context_id: str) -> list[dict]:
        if context_id not in self._histories:
            self._histories[context_id] = [
                {
                    "role": "system",
                    "content": SYSTEM_PROMPT_TEMPLATE.format(today=date.today().isoformat()),
                }
            ]
        return self._histories[context_id]

    def _trim(self, history: list[dict]) -> None:
        """Drop the oldest exchanges, keeping the system prompt.

        Cuts back to the next user message, so a tool result never ends up
        first in the window without the assistant message that asked for it.
        The completions API rejects that pairing.
        """
        if len(history) <= MAX_HISTORY_MESSAGES:
            return
        keep = history[-MAX_HISTORY_MESSAGES:]
        while keep and keep[0].get("role") != "user":
            keep.pop(0)
        history[1:] = keep

    async def _with_heartbeat(
        self,
        awaitable,
        on_progress: ProgressCallback | None,
        label: str,
    ):
        """Run one step, re-emitting a status line while it is in flight.

        Per-round updates alone bound the gap between events to one LLM
        call, which is still long enough to trip a 30s router timeout on
        CPU inference. A beat bounds it to HEARTBEAT_SECONDS instead, and
        needs no cluster-side setting that a later reinstall could drop.

        The elapsed count keeps consecutive beats distinct rather than
        repeating one phrase, and doubles as a progress signal on a model
        slow enough to need this in the first place.
        """
        if on_progress is None:
            return await awaitable
        task = asyncio.ensure_future(awaitable)
        started = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS)
                if done:
                    return task.result()
                await on_progress(f"{label} ({int(time.monotonic() - started)}s)...")
        finally:
            if not task.done():
                task.cancel()

    async def invoke(
        self,
        user_text: str,
        context_id: str,
        on_progress: ProgressCallback | None = None,
        authorization: str | None = None,
    ) -> str:
        history = self._history(context_id)
        self._trim(history)
        checkpoint = len(history)
        history.append({"role": "user", "content": user_text})
        try:
            return await self._run(history, checkpoint, on_progress, authorization)
        except Exception:
            # Never leave half a turn behind: an assistant message that asked
            # for tools with no results after it makes every later call fail.
            del history[checkpoint:]
            raise

    async def _chat(
        self,
        history: list[dict],
        on_progress: ProgressCallback | None,
        final: bool,
        changes: list[str],
    ):
        """One model round. The final round is sent with no tools at all."""
        if on_progress:
            await on_progress("Thinking...")
        messages = history
        kwargs: dict[str, Any] = {"tools": TOOLS}
        if final:
            notice = FINAL_ROUND_NOTICE
            if changes:
                notice += " Changes already made this turn: " + " ".join(changes)
            messages = history + [{"role": "system", "content": notice}]
            kwargs = {}
        with self._tracer.start_as_current_span(
            f"chat {self._model}", kind=SpanKind.CLIENT
        ) as chat_span:
            chat_span.set_attribute("gen_ai.operation.name", "chat")
            chat_span.set_attribute("gen_ai.request.model", self._model)
            chat_span.set_attribute("gen_ai.provider.name", "openai")
            chat_span.set_attribute("llm.model_name", self._model)
            chat_span.set_attribute("llm.system", "openai")
            try:
                response = await self._with_heartbeat(
                    self._client.chat.completions.create(
                        model=self._model,
                        messages=messages,
                        temperature=LLM_TEMPERATURE,
                        seed=LLM_SEED,
                        **kwargs,
                    ),
                    on_progress,
                    "Still thinking",
                )
                usage = response.usage
                if usage is not None:
                    chat_span.set_attribute("gen_ai.usage.input_tokens", usage.prompt_tokens)
                    chat_span.set_attribute("gen_ai.usage.output_tokens", usage.completion_tokens)
                    chat_span.set_attribute("llm.token_count.prompt", usage.prompt_tokens)
                    chat_span.set_attribute("llm.token_count.completion", usage.completion_tokens)
                finish_reason = response.choices[0].finish_reason
                if finish_reason:
                    chat_span.set_attribute("gen_ai.response.finish_reasons", [finish_reason])
                chat_span.set_status(Status(StatusCode.OK))
            except Exception as exc:
                tracing.fail_span(chat_span, exc)
                raise
        return response

    async def _run(
        self,
        history: list[dict],
        checkpoint: int,
        on_progress: ProgressCallback | None,
        authorization: str | None,
    ) -> str:
        # Reservation changes the tool confirmed during this turn, as plain
        # sentences, and the ids they name.
        changes: list[str] = []
        ids: list[str] = []

        for round_no in range(MAX_TOOL_ROUNDS + 1):
            final = round_no == MAX_TOOL_ROUNDS
            try:
                response = await self._chat(history, on_progress, final, changes)
            except Exception as exc:
                if not changes:
                    raise
                # A change already went through, so the customer must hear
                # about it. Raising would send the "nothing changed" sentence.
                logger.warning("model call failed after a change: %s", _describe(exc))
                del history[checkpoint:]
                return _failure_reply(changes)
            message = response.choices[0].message

            if final:
                # No tools were offered. A model that asks for one anyway gets
                # nothing run, and its message stays out of history.
                if message.tool_calls or not (message.content or "").strip():
                    return _with_changes(CAP_REPLY, changes, ids)
                history.append(message.model_dump(exclude_none=True))
                return _with_changes(message.content, changes, ids)

            history.append(message.model_dump(exclude_none=True))

            if not message.tool_calls:
                return _with_changes(message.content or "", changes, ids)

            # Check every call before sending any, so one bad call cannot
            # leave the others half applied.
            try:
                parsed = [
                    validate_tool_call(tc.function.name, tc.function.arguments)
                    for tc in message.tool_calls
                ]
            except InvalidToolCall as exc:
                logger.warning("model sent an invalid tool call: %s", exc)
                del history[checkpoint:]
                return _failure_reply(changes)

            tool_failure: Exception | None = None
            for tool_call, arguments in zip(message.tool_calls, parsed):
                if on_progress:
                    await on_progress(
                        TOOL_PROGRESS.get(tool_call.function.name, "Working on that...")
                    )
                with self._tracer.start_as_current_span(
                    f"execute_tool {tool_call.function.name}",
                    kind=SpanKind.INTERNAL,
                ) as tool_span:
                    tool_span.set_attribute("gen_ai.operation.name", "execute_tool")
                    tool_span.set_attribute("gen_ai.tool.name", tool_call.function.name)
                    tool_span.set_attribute("openinference.span.kind", "TOOL")
                    # Shape only: the arguments hold the customer's name.
                    tool_span.set_attribute("input.value", shape(arguments))
                    try:
                        result = await self._with_heartbeat(
                            mcp_client.call_tool(
                                MCP_URL,
                                MCP_TOOL_PREFIX + tool_call.function.name,
                                arguments,
                                authorization=authorization,
                            ),
                            on_progress,
                            "Still working",
                        )
                        logger.info(
                            "tool %s returned %s",
                            tool_call.function.name,
                            _summarize(result),
                        )
                        content = json.dumps(result)
                        tool_span.set_attribute("output.value", shape(result))
                        tool_span.set_status(Status(StatusCode.OK))
                        if tool_call.function.name in STATE_CHANGING_TOOLS:
                            changes.append(_describe_change(tool_call.function.name, result))
                            if isinstance(result, dict) and result.get("id"):
                                ids.append(str(result["id"]))
                    except mcp_client.ToolCallFailed as exc:
                        # The tool ran and said no: that slot is taken, no such
                        # reservation, that date is a weekend. The model has a
                        # real answer to relay, so the turn carries on. That is
                        # a real tool response, not a span-level failure.
                        content = json.dumps({"error": str(exc)})
                        tool_span.set_attribute("output.value", "error reply from the tool")
                        tool_span.set_status(Status(StatusCode.OK))
                    except Exception as exc:
                        # The tool did not answer at all - auth, network, the
                        # gateway, or (per docs/how-to-guides/
                        # run-the-reimagined-aaa-and-ibac-demo.md) an IBAC
                        # block. There is nothing here for the model to work
                        # from, and handing it over invites a confident,
                        # invented reply, so record it and end the turn
                        # instead. This is the span Phoenix Trace 5 in that
                        # guide points at: present, but marked as failed,
                        # with the tool's own span missing behind it.
                        logger.warning(
                            "tool call %s (sent as %s) failed: %s",
                            tool_call.function.name,
                            MCP_TOOL_PREFIX + tool_call.function.name,
                            _describe(exc),
                        )
                        tool_failure = exc
                        content = json.dumps({"error": str(exc)})
                        tracing.fail_span(tool_span, exc)
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": content,
                    }
                )

            if tool_failure is not None:
                # Roll the turn back rather than leave the failed exchange in
                # history. A later turn that can see it will build on it, which
                # is how a dead credential turns into a confidently invented
                # booking confirmation. Changes that already went through stay
                # true, so the reply names them.
                del history[checkpoint:]
                return _failure_reply(changes)

        raise AssertionError("unreachable: the final round always returns")
