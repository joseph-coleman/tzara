# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic agent loop engine - the reusable core shared by interactive chat
and headless background agents.

This module owns ONLY engine concerns: call the LLM with tools, parse/validate
tool calls, execute them, feed results back, and repeat until the model stops,
an approval-gated tool is hit, or the step budget runs out.

It is deliberately free of any surface-specific code (no SSE formatting, no
ChatSession, no scratchpad). Callers drive it as an async generator that yields
structured event dicts and supply an ``execute_tool`` callable plus small
profile hooks (status labels, narration, approval policy). The interactive chat
loop translates the yielded events into SSE; a background agent just consumes
(or logs) them and reads the final ``AgentRunResult``.
"""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from config import CHARS_PER_TOKEN, response_reserve_tokens
from src.compaction import estimate_tokens, log_history_stats

logger = logging.getLogger("agent_runner")


@asynccontextmanager
async def _null_cm():
    """No-op async context manager (used when no per-call LLM gate is supplied)."""
    yield

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_AGENT_ITERATIONS = 10

# Placeholder final_text for a loop that ran out of iterations mid-tool-call.
# Callers that judge a run's final text must recognize it as a non-answer.
MAX_STEPS_SENTINEL = "(Reached maximum steps.)"

# How many times to re-request a single step that ended on a malformed-stream error
# (Ollama could not parse a tool call) before giving up and surfacing it as a failure.
MAX_STREAM_ERROR_RETRIES = 2
# Sent in place of a reply cut off mid-tool-call at the output limit. Re-asking the
# same step would hit the same limit, so ask for a smaller edit instead.
OUTPUT_LIMIT_NOTE = ("[Your last reply was cut off at the output length limit before it "
                     "finished, so it was discarded. Make smaller edits: replace one exact "
                     "passage at a time, or edit one section at a time, instead of "
                     "rewriting large blocks.]")
STREAM_PREFIX_BUFFER_SIZE = 200  # chars to buffer before streaming for garbage detection


# ---------------------------------------------------------------------------
# Tool-result sizing (shared by chat, background agents, editors)
# ---------------------------------------------------------------------------

# Cap = a fraction of the loaded context window, floored at TOOL_RESULT_MIN_CHARS.
# A fixed small cap silently hands the model a partial section, which it then
# treats as the whole thing (an edit drops the tail).
TOOL_RESULT_MIN_CHARS = 2000
TOOL_RESULT_CONTEXT_FRACTION = 0.25
TRUNCATION_MARKER = "[TRUNCATED"
# Room for a tool's own paging note on top of a full page, so the runner's
# backstop never cuts off the note naming the continue offset.
TOOL_NOTE_SLACK = 1000


def tool_result_limit(llm_mgr) -> int:
    """Char cap for a single tool result, scaled to the loaded context window."""
    context_length = getattr(llm_mgr, "_context_length", None) or 4096
    return max(TOOL_RESULT_MIN_CHARS,
               int(context_length * CHARS_PER_TOKEN * TOOL_RESULT_CONTEXT_FRACTION))


def window_tool_text(text: str, limit: int, offset: int | None = None,
                     pageable: bool = False) -> str:
    """`text[offset:offset+limit]`, plus an explicit note whenever the view is partial.

    `pageable` tools accept an `offset` argument, so the note names the exact call
    that continues; other tools can only say the rest was not shown.
    """
    n = len(text)
    start = max(0, offset or 0)
    if n and start >= n:
        return f"(offset {start} is past the end; the text has {n} characters)"
    end = min(n, start + limit)
    if start == 0 and end == n:
        return text
    note = f"{TRUNCATION_MARKER}: showing characters {start}-{end} of {n}."
    if end < n:
        note += (f" Call again with offset={end} to read the next part." if pageable
                 else " The remainder was NOT shown to you.")
    note += " Do not rewrite, edit, or compute over this text as if it were complete.]"
    return text[start:end] + "\n\n" + note


def truncate_tool_result(text: str, llm_mgr=None, offset: int | None = None,
                         pageable: bool = False) -> str:
    """Window a tool result to the context-scaled limit (see window_tool_text)."""
    return window_tool_text(text, tool_result_limit(llm_mgr), offset, pageable)


def fit_to_context(text: str, room_chars: int | None) -> str:
    """Cut a tool result to the context room left in THIS turn. Compaction only runs
    between turns, so several large results in one tool loop could otherwise overflow
    the window mid-turn (which the server resolves by silently dropping the FRONT)."""
    if room_chars is None or len(text) <= room_chars:
        return text
    keep = max(0, room_chars - 400)   # leave room for the note itself
    return (text[:keep] + f"\n\n{TRUNCATION_MARKER}: the context window is nearly full; "
            f"showing {keep} of {len(text)} characters. Answer with what you have, or "
            f"tell the user to continue in a new message.]")


# Measured prompt size at or above this share of the window means the server most
# likely truncated the request (Ollama drops the FRONT: system prompt, document).
OVERFLOW_FRACTION = 0.98


def estimate_request_tokens(messages: list, system_prompt: str, tool_defs: list) -> int:
    """Estimated prompt tokens for one request, tool schemas included."""
    schema_chars = len(json.dumps(tool_defs)) if tool_defs else 0
    return (estimate_tokens(messages)
            + int((len(system_prompt or "") + schema_chars) / CHARS_PER_TOKEN))


def usage_event(step: int, chunk, estimated: int, context_length: int | None,
                llm_ms: int | None = None, *, assistant_text: str | None = None,
                stream_retries: int = 0) -> dict:
    """Structured `usage` event, the per-step record: server-measured tokens vs the
    estimate, timing (wall-clock always; the server's prompt/generation breakdown
    when reported), and what the model produced besides tool calls - its reasoning
    and any text it streamed before deciding to call a tool (retracted from view)."""
    prompt = getattr(chunk, "prompt_tokens", None)
    return {
        "type": "usage",
        "step": step,
        "prompt_tokens": prompt,
        "completion_tokens": getattr(chunk, "completion_tokens", None),
        "finish_reason": getattr(chunk, "finish_reason", None),
        "estimated_tokens": estimated,
        "context_length": context_length,
        "overflow": bool(prompt and context_length
                         and prompt >= OVERFLOW_FRACTION * context_length),
        "llm_ms": llm_ms,
        "timings": getattr(chunk, "timings", None),
        "reasoning": getattr(chunk, "reasoning", None),
        "assistant_text": assistant_text or None,
        "stream_retries": stream_retries,
    }


def _result_event(result, messages: list) -> dict:
    """Terminal event for every loop exit. Strips the turn's `thinking` first:
    reasoning lives only while the loop that produced it runs (harmony drops a
    turn's analysis once it ends), so callers' histories, compaction and later
    turns never carry it."""
    for m in messages:
        m.pop("thinking", None)
    return {"type": "result", "result": result}

# ---------------------------------------------------------------------------
# Stream prefix filter
# ---------------------------------------------------------------------------

class StreamPrefixFilter:
    """Buffer first N chars of a stream for garbage detection before forwarding.

    ``markers`` are substrings that, if found in the buffered prefix, indicate
    the model is regurgitating the system prompt; such streams are suppressed.
    """

    def __init__(self, buffer_size: int = STREAM_PREFIX_BUFFER_SIZE, markers=()):
        self._buffer = ""
        self._buffer_size = buffer_size
        self._markers = tuple(markers)
        self._flushed = False
        self._suppressed = False

    def feed(self, token: str) -> list[str]:
        """Feed a token. Returns list of tokens to emit (may be empty while buffering)."""
        if self._suppressed:
            return []
        if not self._flushed:
            self._buffer += token
            if len(self._buffer) >= self._buffer_size:
                if self._is_garbage(self._buffer):
                    self._suppressed = True
                    return []
                self._flushed = True
                return [self._buffer]
            return []
        return [token]

    def flush_remaining(self) -> list[str]:
        """Call after stream ends. Returns any unflushed buffer content."""
        if self._suppressed:
            return []
        if not self._flushed and self._buffer:
            if self._is_garbage(self._buffer):
                self._suppressed = True
                return []
            self._flushed = True
            return [self._buffer]
        return []

    @property
    def is_suppressed(self) -> bool:
        return self._suppressed

    def _is_garbage(self, text: str) -> bool:
        for marker in self._markers:
            if marker in text:
                return True
        return False


# ---------------------------------------------------------------------------
# Tool-call normalization helpers (pure)
# ---------------------------------------------------------------------------

def _tool_call_name(tc) -> str:
    """Extract function name from an Ollama tool call object or dict."""
    func = getattr(tc, "function", None) or (tc.get("function", {}) if hasattr(tc, "get") else {})
    return getattr(func, "name", "") or (func.get("name", "") if hasattr(func, "get") else "")


def _normalize_tool_call(tc, index: int = 0) -> dict:
    """Convert Ollama ToolCall object or dict to a serializable dict."""
    func = getattr(tc, "function", None) or (tc.get("function", {}) if hasattr(tc, "get") else {})
    name = getattr(func, "name", "") or (func.get("name", "") if hasattr(func, "get") else "")
    args = getattr(func, "arguments", None) or (func.get("arguments", {}) if hasattr(func, "get") else {})
    return {
        "type": "function",
        "function": {"index": index, "name": name, "arguments": dict(args) if args else {}},
    }


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class AgentRunResult:
    """Outcome of a run_agent_loop pass, read by the caller after iteration."""
    final_text: str = ""
    already_streamed: bool = False
    any_tools_executed: bool = False
    reached_max_steps: bool = False
    cancelled: bool = False               # cooperative cancel tripped between steps
    stream_error: str | None = None       # last unrecovered malformed-stream error, if the run ended on one
    pending_approval: dict | None = None  # {"name": str, "args": dict} when a gated tool was hit
    activity_log: list = field(default_factory=list)
    last_usage: dict = field(default_factory=dict)  # measured accounting of the latest step
    output_truncated: bool = False        # final text was cut off at the output limit


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

async def run_agent_loop(
    *,
    messages: list,
    system_prompt: str,
    tool_defs: list,
    tool_names: set,
    llm_mgr,
    execute_tool,                      # async (name, args, status_callback) -> str
    status_label=lambda name: f"Executing {name}...",
    activity_narration=lambda name, args: name,
    needs_approval=frozenset(),        # tool names that pause (return pending_approval) instead of executing
    approval_narration=lambda name, args: f"Proposed {name}",
    parse_tool_call_from_text=None,    # optional callable(text, tool_names) -> {"name","arguments"} | None
    stream_markers=(),
    llm_gate=None,                     # optional zero-arg callable -> async CM, entered around each LLM call
    cancel_check=None,                 # optional async () -> bool; True at a step boundary stops the run
    yield_check=None,                  # optional async () -> bool; True at a step boundary PAUSES the run
    yield_poll_s: float = 5.0,         # how often to re-check while paused
    yield_max_s: float = 300.0,        # give up standing aside after this long
    max_iterations: int = MAX_AGENT_ITERATIONS,
    think: bool = True,
    log_label: str = "",
    on_result_cut=None,                # optional (tool_name, full, delivered) -> None; a backstop cut a result after the tool ran
):
    """Run the iterative tool-calling loop, yielding structured event dicts.

    Mutates ``messages`` in place (appends assistant/tool turns). The terminal
    event is ``{"type": "result", "result": AgentRunResult}``; the caller reads
    that to drive change-detection, approval prompts, compaction, etc.

    Event types yielded: ``status``, ``token``, ``reasoning`` (live analysis-channel
    deltas), ``retract``, ``usage`` (the per-step record, including the step's full
    reasoning), ``activity``, ``result``.
    """
    result = AgentRunResult()
    measured = None
    length_notes = 0

    def _room_chars(msgs: list, measured_pair) -> int | None:
        """Chars left before the next request reaches ctx - reply reserve. Uses the
        server-measured size of the last request when known, plus the estimated
        growth since; pure estimate otherwise."""
        ctx = getattr(llm_mgr, "_context_length", None)
        if not ctx:
            return None
        est_now = estimate_request_tokens(msgs, system_prompt, tool_defs)
        used = (measured_pair[0] + est_now - measured_pair[1]) if measured_pair else est_now
        return max(0, int((ctx - response_reserve_tokens(ctx) - used) * CHARS_PER_TOKEN))

    # Per-RUN yield budget: see the yield block below for why this must not live
    # inside the loop. `announced_pause` keeps the status message to once per run
    # rather than once per step boundary.
    yielded_total = 0.0
    announced_pause = False

    for iteration in range(max_iterations):
        # Cooperative cancel: checked at each step boundary (between LLM turns),
        # so it stops a run grinding through steps - but NOT one wedged inside a
        # single generation (that needs the per-run wall clock / an asyncio cancel).
        if cancel_check is not None and await cancel_check():
            result.cancelled = True
            result.final_text = "(Run cancelled.)"
            yield _result_event(result, messages)
            return

        # Stand aside for a person, at the same step boundary as the cancel check.
        # BETWEEN turns, never during one: the LLM server is serial and a turn in
        # flight cannot be preempted, so this bounds how long a human waits to at
        # most one agent turn instead of a whole run.
        #
        # The budget is PER RUN (yielded_total lives outside this loop), not per
        # step. Per-step it multiplies by max_iterations, and an agent declaring
        # `max_iterations: 30` would then yield up to 30 x 300s = 150 min while
        # holding the GLOBAL agent run lock, whose TTL is 120 min - the lock would
        # expire mid-run and let a second mutating run start, which is exactly the
        # single-writer invariant it exists to enforce. A run's total delay must
        # fit inside that lock, and only a per-run cap makes that true by
        # construction rather than by arithmetic on a value set in a markdown file.
        if yield_check is not None:
            while yielded_total < yield_max_s and await yield_check():
                if cancel_check is not None and await cancel_check():
                    result.cancelled = True
                    result.final_text = "(Run cancelled.)"
                    yield _result_event(result, messages)
                    return
                if not announced_pause:
                    yield {"type": "status", "text": "Pausing while you're working…"}
                    announced_pause = True
                await asyncio.sleep(yield_poll_s)
                yielded_total += yield_poll_s

        yield {"type": "status", "text": f"Thinking... (step {iteration + 1})"}

        # Stream response with tools - tokens arrive live, tool_calls on final chunk.
        # An ABNORMAL stream exit (Ollama aborts on a tool call it can't parse; a
        # mid-stream network error also lands here) is retried in this INNER loop, so
        # a retry is the same step re-asked and does NOT consume the outer step budget.
        # Bounded so a model that reliably emits garbage can't spin forever.
        step_t0 = time.monotonic()      # whole step, retries included
        stream_attempt = 0
        while True:
            prefix_filter = StreamPrefixFilter(markers=stream_markers)
            accumulated_text = ""
            final_tool_calls = None
            any_tokens_streamed = False
            stream_error = None
            final_chunk = None

            # Optional per-call gate: held only for the duration of THIS LLM stream
            # (released before tool execution), so a background caller interleaves
            # fairly with other gated work instead of holding a slot for the whole loop.
            stream_cm = llm_gate() if llm_gate is not None else _null_cm()
            # Hold a reference so we can deterministically aclose() the stream on early
            # break (we break on chunk.done) rather than leaving it for GC, which can
            # race into "aclose(): asynchronous generator is already running" at loop
            # teardown and leak suspended streams across runs in the worker.
            stream = llm_mgr.chat_stream_with_tools(
                messages, tool_defs, system=system_prompt, think=think
            )
            try:
                async with stream_cm:
                    async for chunk in stream:
                        accumulated_text += chunk.token
                        if chunk.done:
                            final_tool_calls = chunk.tool_calls
                            final_chunk = chunk
                            stream_error = chunk.error
                            for t in prefix_filter.flush_remaining():
                                yield {"type": "token", "text": t}
                                any_tokens_streamed = True
                            break
                        reasoning_delta = getattr(chunk, "reasoning_delta", None)
                        if reasoning_delta:
                            yield {"type": "reasoning", "text": reasoning_delta,
                                   "step": iteration + 1}
                        # Reasoning-only chunks carry token="". Once the filter has
                        # flushed, feed("") returns [""]: one empty token event per
                        # reasoning delta.
                        if not chunk.token:
                            continue
                        for t in prefix_filter.feed(chunk.token):
                            yield {"type": "token", "text": t}
                            any_tokens_streamed = True
            except Exception as e:
                # Any streaming failure must route through stream_error - NOT just the
                # ResponseError that chat_stream_with_tools converts to chunk.error.
                # Otherwise the empty turn below is silently misread as "the model
                # chose to stop" (the original silent-truncation bug, general case).
                logger.warning("Error during LLM streaming (iteration %d): %s", iteration, e)
                final_tool_calls = None
                stream_error = f"stream failed: {e!r}"
            finally:
                try:
                    await stream.aclose()
                except Exception:
                    pass

            # Retry only when the stream ended abnormally AND left nothing usable; a
            # stream_error that still carried tool_calls is trusted as-is. Re-sending
            # the identical request usually succeeds because sampling is nondeterministic.
            cut_at_limit = getattr(final_chunk, "finish_reason", None) == "length"
            if stream_error is not None and not final_tool_calls and not cut_at_limit:
                stream_attempt += 1
                if stream_attempt <= MAX_STREAM_ERROR_RETRIES:
                    logger.warning(
                        "Retrying step %d stream (attempt %d/%d) after abnormal exit: %s",
                        iteration + 1, stream_attempt, MAX_STREAM_ERROR_RETRIES, stream_error,
                    )
                    if any_tokens_streamed:
                        yield {"type": "retract"}
                    yield {"type": "status", "text": "Recovering from a malformed model response…"}
                    continue
            break

        text_content = accumulated_text
        tool_calls = final_tool_calls

        # Measured vs estimated request size for this step (None fields when the
        # server does not report usage).
        context_length = getattr(llm_mgr, "_context_length", None)
        usage = usage_event(iteration + 1, final_chunk,
                            estimate_request_tokens(messages, system_prompt, tool_defs),
                            context_length,
                            int((time.monotonic() - step_t0) * 1000),
                            # Text before a structured tool call is retracted from view;
                            # a final answer is not, so it is not repeated here.
                            assistant_text=text_content if tool_calls else None,
                            stream_retries=stream_attempt)
        result.last_usage = usage
        # (measured, estimated) for this request: corrects later in-turn estimates.
        measured = ((usage["prompt_tokens"], usage["estimated_tokens"])
                    if usage["prompt_tokens"] else None)
        # llama.cpp `cache_n` = prompt tokens restored from a KV slot instead of
        # processed. A backend that sends cache_prompt:false must always see 0;
        # anything else means the server reused a slot it was told not to.
        cache_n = (usage["timings"] or {}).get("cache_n")
        if usage["prompt_tokens"]:
            logger.info("%susage step %d: prompt %s (est %d, ratio %.2f) of ctx %s, finish=%s%s%s",
                        log_label, usage["step"], usage["prompt_tokens"],
                        usage["estimated_tokens"],
                        usage["estimated_tokens"] / usage["prompt_tokens"],
                        context_length, usage["finish_reason"],
                        f", cached={cache_n}" if cache_n is not None else "",
                        " OVERFLOW" if usage["overflow"] else "")
        if cache_n and getattr(llm_mgr, "no_prompt_cache", False):
            logger.warning("%sstep %d: server restored %d cached prompt tokens despite "
                           "cache_prompt:false - possible KV slot contamination",
                           log_label, usage["step"], cache_n)
        yield usage

        # Validate structured tool call names against allowed set
        if tool_calls:
            valid = [tc for tc in tool_calls if _tool_call_name(tc) in tool_names]
            if len(valid) < len(tool_calls):
                dropped = [_tool_call_name(tc) for tc in tool_calls if _tool_call_name(tc) not in tool_names]
                logger.warning("Dropping unrecognized tool calls: %s", dropped)
            tool_calls = valid or None

        # Fallback: try to parse tool call from text
        parsed_from_text = None
        if not tool_calls and text_content and parse_tool_call_from_text is not None:
            parsed_from_text = parse_tool_call_from_text(text_content, tool_names)

        if not tool_calls and not parsed_from_text and cut_at_limit:
            if stream_error is not None and length_notes < 1:
                # A tool call cut off mid-arguments: discard it and ask for a smaller
                # edit (once; a second cut in a row falls through to the failure below).
                length_notes += 1
                if any_tokens_streamed:
                    yield {"type": "retract"}
                narration = "Reply hit the output length limit; asked for smaller edits"
                yield {"type": "activity", "text": narration}
                result.activity_log.append(narration)
                messages.append({"role": "user", "content": OUTPUT_LIMIT_NOTE})
                continue
            if stream_error is None:
                result.output_truncated = True   # a text answer cut short

        if not tool_calls and not parsed_from_text:
            if stream_error is not None:
                # Exhausted the stream retries above with nothing usable: surface a
                # FAILURE, not a clean finish, so callers can tell "the model stopped"
                # from "the stream kept breaking". The salvaged reasoning text (if any)
                # is preserved verbatim in stream_error.
                logger.error("Giving up after %d stream retries: %s", stream_attempt, stream_error)
                result.stream_error = stream_error
                result.final_text = "(The model returned a malformed response and the run could not continue.)"
                yield _result_event(result, messages)
                return
            # Model is done - text was already streamed (if prefix was clean)
            result.final_text = text_content
            if any_tokens_streamed and not prefix_filter.is_suppressed:
                result.already_streamed = True
            yield _result_event(result, messages)
            return

        # Tool call path - retract any accidentally streamed tokens
        if any_tokens_streamed:
            yield {"type": "retract"}

        # Build list of tool calls to process
        if parsed_from_text:
            calls_to_process = [{"name": parsed_from_text["name"], "arguments": parsed_from_text["arguments"]}]
            tc_for_history = [{
                "type": "function",
                "function": {"index": 0, "name": parsed_from_text["name"], "arguments": parsed_from_text["arguments"]},
            }]
            text_content = ""
        else:
            tc_for_history = [_normalize_tool_call(tc, index=i) for i, tc in enumerate(tool_calls)]
            calls_to_process = [{"name": n["function"]["name"], "arguments": n["function"]["arguments"]} for n in tc_for_history]

        # Append assistant message once before tool results
        assistant_msg = {"role": "assistant", "content": text_content or ""}
        assistant_msg["tool_calls"] = tc_for_history
        # Sent back on later steps of THIS loop so the model keeps its plan; without
        # it gpt-oss re-chose a topic and called remember again every step.
        reasoning = getattr(final_chunk, "reasoning", None)
        if reasoning:
            assistant_msg["thinking"] = reasoning
        messages.append(assistant_msg)

        # Execute each tool call and append results
        result.any_tools_executed = True
        approval_hit = False
        for ci, call in enumerate(calls_to_process):
            func_name = call["name"]
            func_args = call["arguments"]

            # Approval-gated tool: don't execute here. Stash the call, pair every
            # remaining tool_call in this batch with a placeholder result so the
            # chat template stays valid, and break to let the caller propose it.
            if func_name in needs_approval:
                result.pending_approval = {"name": func_name, "args": func_args}
                messages.append({
                    "role": "tool", "tool_name": func_name,
                    "content": "Code execution is pending user approval.",
                })
                for skipped in calls_to_process[ci + 1:]:
                    messages.append({
                        "role": "tool", "tool_name": skipped["name"],
                        "content": "Not executed - pending approval of the proposed code.",
                    })
                narration = approval_narration(func_name, func_args)
                yield {"type": "activity", "text": narration,
                       "detail": {"tool": func_name, "args": func_args}}
                result.activity_log.append(narration)
                approval_hit = True
                break

            # Emit status event
            yield {"type": "status", "text": status_label(func_name)}

            # Execute tool with real-time status draining via queue
            status_queue = asyncio.Queue()

            async def emit_status(text):
                await status_queue.put(text)

            tool_t0 = time.monotonic()
            tool_task = asyncio.create_task(execute_tool(func_name, func_args, emit_status))

            # Drain status events in real-time while tool runs
            while not tool_task.done():
                try:
                    status_text = await asyncio.wait_for(status_queue.get(), timeout=0.1)
                    yield {"type": "status", "text": status_text}
                except asyncio.TimeoutError:
                    continue

            tool_result = await tool_task
            tool_ms = int((time.monotonic() - tool_t0) * 1000)
            if not isinstance(tool_result, str):
                tool_result = str(tool_result)
            # Backstop for every tool (custom tools included): the per-result cap,
            # then whatever context room this turn has left. A tool that recorded
            # what it returned (agent reads) is told when less reached the model.
            delivered = tool_result
            if len(delivered) > tool_result_limit(llm_mgr) + TOOL_NOTE_SLACK:
                delivered = truncate_tool_result(delivered, llm_mgr)
            delivered = fit_to_context(delivered, _room_chars(messages, measured))
            if delivered != tool_result and on_result_cut is not None:
                on_result_cut(func_name, tool_result, delivered)
            tool_result = delivered

            # Drain any remaining status events
            while not status_queue.empty():
                yield {"type": "status", "text": status_queue.get_nowait()}

            # Emit activity narration and track in activity log
            narration = activity_narration(func_name, func_args)
            if "not found" in tool_result:
                for verb in ("Edited", "Read", "Deleted"):
                    narration = narration.replace(verb, f"Failed to {verb.lower()}")
            # detail = exactly what the model sent and got back, for trace views.
            yield {"type": "activity", "text": narration,
                   "detail": {"tool": func_name, "args": func_args,
                              "result": tool_result, "ms": tool_ms}}
            result.activity_log.append(narration)

            # Append tool result with tool_name for multi-turn
            messages.append({"role": "tool", "tool_name": func_name, "content": tool_result})

        log_history_stats(f"{log_label}tool-step {iteration + 1}", messages, system_prompt)

        # The agent proposed an approval-gated call; pause and let the caller propose it.
        if approval_hit:
            yield _result_event(result, messages)
            return

    else:
        # Max iterations reached - the model still wanted to call tools when the
        # budget ran out. Flag for the caller's resume affordance.
        result.reached_max_steps = True
        result.final_text = MAX_STEPS_SENTINEL

    yield _result_event(result, messages)
