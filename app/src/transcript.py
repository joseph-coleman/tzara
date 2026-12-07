# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Agent-loop transcripts: a recorder over `run_agent_loop` events and a markdown
renderer for run-log pages.

The recorder keeps what the loop's events already carry - each step's `usage`
record (with its reasoning and any text streamed before a tool call), every tool
call's exact args and result, and the final answer - as JSON-serializable dicts.
Calls made outside the loop (report, memory, ledger) are added by their callers.

The renderer emits foldable `[!trace]` callouts. All verbatim text goes in
4-space INDENTED code blocks, not fences: Python-Markdown only recognizes fences
at the document top level, so a fence inside a callout collapses into inline
`<code>`, while indented code renders as an escaped `<pre>` that leaves embeds,
wikilinks, HTML and nested fences literal.
"""

import json
import re

from src.agent_runner import TRUNCATION_MARKER

TRACE_CALLOUT = "trace"

# String args at or under this length, single-line, share one compact JSON block;
# longer or multi-line ones (page content, code) get their own verbatim block.
_INLINE_ARG_CHARS = 200


class TranscriptRecorder:
    """Accumulates step records from `run_agent_loop` events (feed every event to
    `observe`). `partial` holds the reasoning/text of a step that never produced
    its usage record - a run cut off mid-generation by a timeout or cancel.

    `reserved` holds the calls made after the loop (report, memory, ledger),
    added by their callers through `reserved_turn`."""

    def __init__(self):
        self.records: list[dict] = []
        self.reserved: list[dict] = []
        self._partial_step: int | None = None
        self._partial_reasoning = ""
        self._partial_text = ""

    def _current(self) -> dict:
        if not self.records:
            self.records.append({"step": 0, "tool_calls": [], "notes": []})
        return self.records[-1]

    def observe(self, evt: dict) -> None:
        etype = evt.get("type")
        if etype == "reasoning":
            self._partial_step = evt.get("step") or len(self.records) + 1
            self._partial_reasoning += evt.get("text") or ""
        elif etype == "token":
            self._partial_text += evt.get("text") or ""
        elif etype == "retract":
            self._partial_text = ""
        elif etype == "usage":
            rec = {k: v for k, v in evt.items() if k != "type"}
            rec["tool_calls"] = []
            rec["notes"] = []
            self.records.append(rec)
            self._partial_step = None
            self._partial_reasoning = ""
            self._partial_text = ""
        elif etype == "activity":
            detail = evt.get("detail")
            step = self._current()
            if isinstance(detail, dict):
                result = detail.get("result")
                step["tool_calls"].append({
                    "narration": evt.get("text") or "",
                    "tool": detail.get("tool") or "",
                    "args": detail.get("args"),
                    "result": result,
                    "ms": detail.get("ms"),
                    "truncated": isinstance(result, str) and TRUNCATION_MARKER in result,
                })
            else:
                step["notes"].append(evt.get("text") or "")
        elif etype == "result":
            # The loop's clean finish: the last step called no tools, and its text
            # is the answer. Cancel, max-steps and stream-error exits carry
            # framework sentinels, not model text.
            res = evt.get("result")
            text = getattr(res, "final_text", "") or ""
            last = self.records[-1] if self.records else None
            if (text and last is not None and not last["tool_calls"]
                    and not getattr(res, "cancelled", False)
                    and not getattr(res, "stream_error", None)):
                last["answer"] = text

    def reserved_turn(self, name: str, *, note: str = "",
                      sections: list[tuple[str, str | None]] = (),
                      usage: dict | None = None, llm_ms: float | None = None,
                      error: str | None = None) -> None:
        """Record one call made outside the loop. `sections` are (label, verbatim
        text) pairs rendered in order; None renders as "(none)"."""
        usage = usage or {}
        self.reserved.append({
            "name": name, "note": note, "error": error,
            "sections": [[label, text] for label, text in sections],
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "finish_reason": usage.get("finish_reason"),
            "llm_ms": llm_ms,
        })

    @property
    def partial(self) -> dict | None:
        if not (self._partial_reasoning or self._partial_text):
            return None
        return {"step": self._partial_step or len(self.records) + 1,
                "reasoning": self._partial_reasoning, "text": self._partial_text}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _clean(text) -> str:
    """Newlines normalized to LF. A lone CR in a committed page (`\\r\\r\\n`) makes
    git treat the whole file as binary."""
    return str(text).replace("\r\n", "\n").replace("\r", "\n")


def _prefix(depth: int) -> str:
    return "> " * depth


def _blank(depth: int) -> str:
    return " ".join([">"] * depth)


def _code(text, depth: int) -> list[str]:
    """Verbatim text as an indented code block inside `depth` blockquote levels.
    Blank lines keep the 4-space indent so the block never splits."""
    body = _clean(text)
    if not body.strip():
        return [_prefix(depth) + "_(empty)_"]
    pre = _prefix(depth) + "    "
    return [pre + line for line in body.split("\n")]


def _inline_code(text: str) -> str:
    """One-line inline code span, fenced longer than any backtick run inside."""
    flat = re.sub(r"\s+", " ", _clean(text)).strip()
    longest = max((len(m) for m in re.findall(r"`+", flat)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if flat.startswith("`") or flat.endswith("`") else ""
    return f"{ticks}{pad}{flat}{pad}{ticks}"


def _num(n) -> str:
    return f"{n:,}" if isinstance(n, (int, float)) else "?"


def _section(label: str, lines: list[str], depth: int) -> list[str]:
    return [_prefix(depth) + f"**{label}**", _blank(depth), *lines, _blank(depth)]


def _usage_parts(rec: dict) -> list[str]:
    """Title fragments for a call's measured usage: prompt, cached, out, time."""
    parts = []
    prompt, ctx = rec.get("prompt_tokens"), rec.get("context_length")
    if prompt:
        parts.append(f"{_num(prompt)}" + (f" / {_num(ctx)}" if ctx else "") + " prompt tok")
    elif rec.get("estimated_tokens") is not None:
        parts.append(f"est. {_num(rec['estimated_tokens'])} prompt tok")
    cache_n = (rec.get("timings") or {}).get("cache_n")
    if cache_n:
        parts.append(f"{_num(cache_n)} cached")
    if rec.get("completion_tokens"):
        parts.append(f"{_num(rec['completion_tokens'])} out")
    if rec.get("llm_ms") is not None:
        parts.append(f"{rec['llm_ms'] / 1000:.1f} s")
    return parts


def _step_title(rec: dict) -> str:
    parts = [f"Step {rec.get('step', '?')}"]
    n = len(rec.get("tool_calls") or [])
    parts.append(f"{n} tool call{'' if n == 1 else 's'}" if n else "no tool calls")
    parts += _usage_parts(rec)
    if rec.get("overflow"):
        parts.append("context full")
    if rec.get("finish_reason") == "length":
        parts.append("output limit")
    if rec.get("stream_retries"):
        parts.append(f"retried {rec['stream_retries']}×")
    return " · ".join(parts)


def _args_lines(args, depth: int) -> list[str]:
    if not isinstance(args, dict):
        return _section("Arguments", _code(json.dumps(args, indent=2, ensure_ascii=False,
                                                       default=str), depth), depth)
    small = {k: v for k, v in args.items()
             if not (isinstance(v, str) and ("\n" in v or len(v) > _INLINE_ARG_CHARS))}
    out: list[str] = []
    if small or not args:
        out += _section("Arguments", _code(json.dumps(small, indent=2, ensure_ascii=False,
                                                       default=str), depth), depth)
    for k, v in args.items():
        if k not in small:
            out += _section(f"Argument `{k}` ({_num(len(v))} chars)", _code(v, depth), depth)
    return out


def _tool_lines(call: dict, depth: int) -> list[str]:
    meta = [_inline_code(call.get("narration") or call.get("tool") or "tool")]
    result = call.get("result")
    if isinstance(result, str):
        meta.append(f"{_num(len(result))} chars")
    if call.get("ms") is not None:
        meta.append(f"{_num(call['ms'])} ms")
    if call.get("truncated"):
        meta.append("truncated")
    lines = [_prefix(depth) + f"[!{TRACE_CALLOUT}]- " + " · ".join(meta), _blank(depth)]
    lines += _args_lines(call.get("args"), depth)
    if result is None:
        lines += [_prefix(depth) + "_(not executed)_", _blank(depth)]
    else:
        lines += _section("Result sent to the model", _code(result, depth), depth)
    return lines


def _step_lines(rec: dict) -> list[str]:
    lines = [f"> [!{TRACE_CALLOUT}]- {_step_title(rec)}", ">"]
    reasoning = rec.get("reasoning")
    lines += _section("Reasoning", _code(reasoning, 1) if reasoning else ["> _(none)_"], 1)
    if rec.get("assistant_text"):
        lines += _section("Text before tool call", _code(rec["assistant_text"], 1), 1)
    if rec.get("answer"):
        lines += _section("Final answer", _code(rec["answer"], 1), 1)
    for note in rec.get("notes") or []:
        lines += ["> - " + re.sub(r"\s+", " ", _clean(note)).strip()]
    if rec.get("notes"):
        lines.append(">")
    for call in rec.get("tool_calls") or []:
        lines += _tool_lines(call, 2)
        lines.append(">")
    return lines


def _reserved_lines(rec: dict) -> list[str]:
    parts = [rec.get("name") or "Reserved turn", *_usage_parts(rec)]
    if rec.get("finish_reason") == "length":
        parts.append("output limit")
    if rec.get("error"):
        parts.append("failed")
    lines = [f"> [!{TRACE_CALLOUT}]- " + " · ".join(parts), ">"]
    if rec.get("note"):
        lines += ["> " + re.sub(r"\s+", " ", _clean(rec["note"])).strip(), ">"]
    if rec.get("error"):
        lines += _section("Error", _code(rec["error"], 1), 1)
    for label, text in rec.get("sections") or []:
        lines += _section(label, _code(text, 1) if text else ["> _(none)_"], 1)
    return lines


def _block(title: str, text: str) -> list[str]:
    return [f"> [!{TRACE_CALLOUT}]- {title} · {_num(len(text or ''))} chars", ">",
            *_code(text, 1)]


def render_transcript_md(records: list[dict], *, system_prompt: str = "",
                         kickoff: str = "", partial: dict | None = None,
                         reserved: list[dict] | None = None) -> str:
    """Body of a run log's `## Transcript` section: the system prompt, the kickoff
    message, then one foldable callout per step with its reasoning and a nested
    callout per tool call holding the exact arguments and result, then one
    callout per reserved call made after the loop."""
    blocks: list[list[str]] = [
        ["Everything the model was given and produced, in order. Text is verbatim."],
        _block("System prompt", system_prompt),
        _block("Kickoff message", kickoff),
    ]
    blocks += [_step_lines(rec) for rec in records]
    if partial:
        lines = [f"> [!{TRACE_CALLOUT}]- Step {partial.get('step', '?')} · "
                 "interrupted before the step finished", ">"]
        if partial.get("reasoning"):
            lines += _section("Reasoning so far", _code(partial["reasoning"], 1), 1)
        if partial.get("text"):
            lines += _section("Text so far", _code(partial["text"], 1), 1)
        blocks.append(lines)
    blocks += [_reserved_lines(rec) for rec in reserved or []]
    return "\n\n".join("\n".join(b) for b in blocks)
