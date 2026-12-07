# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic agent capabilities: the declarative internal-tool registry.

An agent markdown file grants itself tools by NAME (frontmatter
`capabilities:`); this module is the canonical menu those names resolve
against. Each capability pairs an Ollama tool schema - typed, described,
defaulted parameters - with a plain SYNC function `fn(vault_id, **kwargs)`.
One async dispatcher (execute_capability) validates/coerces/clamps the
model-supplied args against the schema and runs the function off the event
loop, so adding a capability never means adding dispatcher code.

Sources of capabilities:
- vault analysis queries (src.vault_analysis) - orphans, near-duplicates,
  missing links, stale stubs, broken links;
- thin wrappers over existing retrieval (kernel_api search/related,
  a vault-scoped document listing);
- read/outline helpers over the run's staged overlay (write_gate.read_through);
- write PROPOSALS (propose_*, apply_wikilink/remove_wikilink) that go through
  the write gate: they stage shadow copies reviewed in the /agents inbox. The
  gate lives BELOW the agent, so an injected agent can only stage, never apply.
  (Agents running in act-with-checkpoint mode have their proposals applied
  immediately with a pre-image checkpoint commit - same chokepoint, per-agent
  trust.)

The write menu is deliberately SYMMETRIC at both granularities - whole page
(propose_create/edit/append), one section (propose_section_edit/insert/delete),
one link (apply_wikilink/remove_wikilink) - and each level can add, change and
remove. One passage (propose_replace_text) is the small-edit level: the model
emits only what changes, so an edit is not bounded by the reply length. An agent given only add-shaped tools cannot maintain a structure, only
inflate it; that is why the remove halves exist. Sections are addressed and
spliced via src.md_sections, shared with chat's section tools; every write
still lands as one whole-file gated_write, so staging and drift detection are
unchanged.

Schema convention: every property carries a `description`; optional params
carry a `default` (documentation + prompt rendering) and numeric params may
carry `minimum`/`maximum` (enforced by clamping in _validate_args). These are
standard JSON-Schema keywords, passed through to the model harmlessly.
"""

import asyncio
import json
import logging
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field

import psycopg2.extras

from config import (
    AGENT_LEDGER_MAX_ITEMS,
    AGENT_LEDGER_RECALL_ROWS,
    AGENT_OUTPUT_DIR,
    CHARS_PER_TOKEN,
)
from src.agent_runner import TRUNCATION_MARKER
from src.arg_coercion import arg_as_str, arg_as_int, arg_as_float, arg_as_list

logger = logging.getLogger("agent_capabilities")


# ---------------------------------------------------------------------------
# Argument validation (schema-driven; replaces per-tool dispatcher ladders)
# ---------------------------------------------------------------------------

def _validate_args(tool_def: dict, args: dict) -> tuple[dict, list[str]]:
    """Coerce + clamp model-supplied args against the tool schema.

    Unknown args are dropped; typed args are coerced (int/float/bool/str) and
    clamped to the property's minimum/maximum; missing required args error.
    Returns (kwargs, errors).
    """
    params = tool_def["function"].get("parameters") or {}
    props = params.get("properties") or {}
    required = params.get("required") or []
    args = args or {}

    errors = [f"missing required argument '{k}'"
              for k in required if str(args.get(k, "") or "").strip() == ""]
    kwargs: dict = {}
    for key, val in args.items():
        spec = props.get(key)
        if spec is None:
            continue  # drop args not in the schema
        expected = spec.get("type", "string")
        # Recover the common small-model shape errors (bracket-wrapped scalars,
        # one-element lists, nested dicts) instead of rejecting them.  Only
        # genuinely non-numeric input still errors out for numeric types.
        if expected == "integer":
            coerced = arg_as_int(val)
            if coerced is None:
                errors.append(f"argument '{key}' must be {expected} (got {val!r})")
                continue
            val = coerced
        elif expected == "number":
            coerced = arg_as_float(val)
            if coerced is None:
                errors.append(f"argument '{key}' must be {expected} (got {val!r})")
                continue
            val = coerced
        elif expected == "boolean":
            val = val if isinstance(val, bool) else str(val).strip().lower() in (
                "1", "true", "yes", "on")
        elif expected == "array":
            val = arg_as_list(val)
        else:
            val = arg_as_str(val)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in spec:
                val = max(spec["minimum"], val)
            if "maximum" in spec:
                val = min(spec["maximum"], val)
        kwargs[key] = val
    return kwargs, errors


def _format_rows(name: str, rows: list) -> str:
    """Compact, model-friendly rendering of a result set."""
    if not rows:
        return f"{name}: no results."
    return f"{name}: {len(rows)} result(s)\n" + "\n".join(
        json.dumps(r, ensure_ascii=False) for r in rows
    )


# Capabilities that act on a page that must already exist. Models often name a page
# by its bare title, so these resolve `doc_id` vault-wide the way wikilinks do.
# propose_create is excluded: a new page's name must never land on an existing page
# elsewhere. Link tools keep their own target semantics (a link may name a planned page).
_EXISTING_PAGE_CAPS = frozenset({
    "read_document", "get_outline", "read_section", "find_related",
    "propose_edit", "propose_append", "propose_replace_text", "propose_delete",
    "propose_move", "propose_section_edit", "propose_section_insert",
    "propose_section_delete",
})


def resolve_existing_doc_id(vault_id: str, doc_id: str) -> tuple[str, str]:
    """(doc_id to use, note for the model). The literal path wins, staged overlay
    included; otherwise a vault-wide wikilink-style match; unresolvable -> unchanged."""
    from src import vault_index, write_gate
    try:
        rel = _doc_id(doc_id)
        if write_gate.read_through(vault_id, rel) is not None:
            return doc_id, ""
    except Exception:
        return doc_id, ""
    resolved = vault_index.resolve(doc_id, "", vault=vault_id)
    if not resolved or resolved.casefold() == rel.casefold():
        return doc_id, ""
    shown = resolved[:-3] if resolved.lower().endswith(".md") else resolved
    return shown, f"(Resolved '{doc_id}' to '{shown}'.)\n\n"


def _doc_id(path: str) -> str:
    """Normalize a model-supplied page reference to a stored doc_id."""
    from src.kernel_api import _normalize_doc_id
    return _normalize_doc_id(path)


# ---------------------------------------------------------------------------
# Retrieval wrappers (sync; reuse existing vault-scoped code paths)
# ---------------------------------------------------------------------------

def search_wiki(vault_id: str, query: str, top_k: int = 8) -> list[dict]:
    """Hybrid + graph-expanded RAG search (kernel_api's uniform row shape)."""
    from src.kernel_api import _op_search
    return _op_search({"query": query, "top_k": top_k}, vault_id)


def find_related(vault_id: str, doc_id: str, top_k: int = 10) -> list[dict]:
    """Documents related to a page via links, tags, and embeddings."""
    from src.kernel_api import _op_related
    return _op_related({"path": doc_id, "top_k": top_k}, vault_id)


# list_documents is an ENUMERATION, not a ranked search: it answers "what pages
# are here?", so a silent row cap is a blind spot (the caller mistakes a prefix
# for the whole vault). These bounds are single-sourced into the schema below,
# and the result header always reports the TRUE total so truncation is visible.
# Default is high enough that a whole personal-scale vault comes back in ONE
# call - completeness matters more than payload size for an enumeration, and a
# small model can't be relied on to react to a TRUNCATED hint by paginating.
# The MAX is a real ceiling for the rare huge vault (the header still reports the
# true total there so truncation stays visible).
LIST_DOCS_DEFAULT_LIMIT = 500
LIST_DOCS_MAX_LIMIT = 2000


def _rows_to_listing(rows: list[dict], total: int, limit: int,
                     note: str = "") -> str:
    """Shared header + JSON body for both list_documents branches."""
    header = f"list_documents: {len(rows)} of {total} matching page(s)"
    if len(rows) == limit:      # a full page: more may remain - hand back the cursor
        header += (f" - MORE MAY REMAIN; continue with after='{rows[-1]['doc_id']}', "
                   f"or narrow with path_prefix/tag")
    if note:
        header += f" ({note})"
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    return header + ("\n" + body if body else "")


def _list_owned_area(vault_id: str, prefix: str, tag: str,
                     limit: int, after: str) -> str:
    """Enumerate the agent-owned area from the FILESYSTEM.

    The documents table cannot answer this: AGENT_OUTPUT_DIR is watcher-ignored,
    so only pages whose agent sets `index_output: true` ever get a row. vault_index
    is the canonical cached enumerator and sees the whole area, which is what makes
    a peer agent's report discoverable rather than exact-path-only.

    Per-run logs are opt-in within the area, the same way the area itself is opt-in:
    they outnumber reports by two orders of magnitude, so including them by default
    would bury the report an agent came looking for. Name the `logs/` folder in the
    prefix to get them.

    Three differences from the indexed branch, all stated in the header rather than
    left silent - an enumeration that quietly answers a narrower question than it
    was asked is the blind spot LIST_DOCS_DEFAULT_LIMIT's comment warns about:
    `tag` cannot be honored (no document_tags rows), `title` is the filename stem
    rather than frontmatter, and logs are omitted unless asked for.
    """
    from config import AGENT_LOGS_SUBDIR
    from src import vault_index

    logs_seg = f"/{AGENT_LOGS_SUBDIR}/"
    want_logs = logs_seg in f"/{prefix}" or prefix.endswith(f"/{AGENT_LOGS_SUBDIR}")
    paths, _ = vault_index.get_index(vault_id)
    matched = sorted(p for p in paths
                     if p.lower().endswith(".md") and p.startswith(prefix))
    n_all = len(matched)
    if not want_logs:
        matched = [p for p in matched if logs_seg not in f"/{p}"]
    n_logs_hidden = n_all - len(matched)
    total = len(matched)                       # total ignores the paging cursor
    if after.strip():                          # keyset: resume strictly past `after`
        matched = [p for p in matched if p > after.strip()]

    # Same row shape as the indexed branch - no date, for the reason given there.
    rows = [{"doc_id": rel, "title": os.path.basename(rel)[:-3]}
            for rel in matched[:limit]]

    notes = ["agent-owned area: titles are filenames; use read_document for content"]
    if n_logs_hidden:
        notes.append(f"{n_logs_hidden} per-run log page(s) omitted - add "
                     f"'{AGENT_LOGS_SUBDIR}/' to path_prefix to list them")
    if tag.strip():
        notes.append("tag filter IGNORED here - agent-owned pages are not tag-indexed")
    return _rows_to_listing(rows, total, limit, "; ".join(notes))


def list_documents(vault_id: str, path_prefix: str = "", tag: str = "",
                   limit: int = LIST_DOCS_DEFAULT_LIMIT, after: str = "") -> str:
    """Vault-scoped document listing, optionally filtered by folder prefix
    and/or tag. Returns a header line ("N of TOTAL matching page(s)") followed by
    one JSON row per page.

    Agent-owned pages (AGENT_OUTPUT_DIR) are hidden from an ordinary listing -
    that is the location rule keeping agent output out of corpus work. Naming that
    folder in `path_prefix` is an explicit request for it and IS honored, via the
    filesystem: peer agents' reports have to be discoverable by something, and this
    is the only tool that can enumerate.

    KEYSET-paged by doc_id: a whole personal-scale vault fits in one call, but a
    vault larger than `limit` is still fully reachable - the header hands back a
    `continue with after='<last doc_id>'` cursor. Unlike the kernel client this
    does NOT auto-paginate (the rows land in the model's context, which must stay
    bounded); the agent pages on demand when the header says more remain."""
    from src.rag_search import _get_pg_connection
    from src.vault_analysis import _like_prefix

    prefix = (path_prefix or "").strip().lstrip("/")
    if prefix.split("/", 1)[0] == AGENT_OUTPUT_DIR:
        return _list_owned_area(vault_id, prefix, tag, limit, after)

    # Build the filter once; reuse for the COUNT (true total) and the page query.
    # The exclusion MUST be escaped: `_` is a LIKE wildcard, so a raw "_dada/%"
    # also swallows "Xdada/..." (see _like_prefix).
    where = ["d.vault_id = %s AND d.doc_exists = TRUE",
             "d.doc_id NOT LIKE %s ESCAPE '\\'"]
    binds: list = [vault_id, _like_prefix(AGENT_OUTPUT_DIR + "/")]
    if path_prefix.strip():
        where.append("d.doc_id LIKE %s ESCAPE '\\'")
        binds.append(_like_prefix(path_prefix))
    if tag.strip():
        where.append("EXISTS (SELECT 1 FROM document_tags dt"
                     " WHERE dt.vault_id = d.vault_id"
                     "   AND dt.doc_id = d.doc_id AND dt.tag = %s)")
        binds.append(tag.strip())
    count_where = " AND ".join(where)          # total ignores the paging cursor
    page_where = count_where
    page_binds = list(binds)
    if after.strip():                          # keyset: resume strictly past `after`
        page_where += " AND d.doc_id > %s"
        page_binds.append(after.strip())

    conn = _get_pg_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f"SELECT COUNT(*) AS n FROM documents d WHERE {count_where}", binds)
        count_row = cur.fetchone()
        total = count_row["n"] if count_row else 0
        # No date column: documents.updated_at is when THIS install last indexed
        # the page (every reindex resets it), not an edit date - and no local
        # timestamp survives syncing a vault between machines.
        cur.execute(
            f"SELECT d.doc_id, d.title FROM documents d "
            f"WHERE {page_where} ORDER BY d.doc_id LIMIT %s", page_binds + [limit])
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    return _rows_to_listing(rows, total, limit)


# Read windows. The SYSTEM sizes every read from the model's context
# (read_window_chars) - a model given the knob chose 2000-char reads with 119k
# tokens free and then rewrote pages from the fragments. DEFAULT is the window
# outside an agent/editor run (kernel API, tests); MIN/MAX clamp the scaled
# window, and MAX also bounds which pages propose_edit will replace whole.
READ_DOC_DEFAULT_CHARS = 8000
READ_DOC_MIN_CHARS = 2000
READ_DOC_MAX_CHARS = 20000
# Per-read share of the context: background runs don't compact, so every read
# stays in the history for the rest of the run.
READ_WINDOW_CONTEXT_DIVISOR = 16

# Opens the header of a partial view. Notes about a partial view sit OUTSIDE the
# page text - this header before it, a TRUNCATION_MARKER footer after it - so a
# model never meets tool commentary in the middle of a document.
PARTIAL_VIEW_MARKER = "[PARTIAL VIEW"


def read_window_chars(context_length: int | None) -> int:
    """The read window for a model with this context length (chars)."""
    if not context_length:
        return READ_DOC_DEFAULT_CHARS
    scaled = int(context_length * CHARS_PER_TOKEN / READ_WINDOW_CONTEXT_DIVISOR)
    return max(READ_DOC_MIN_CHARS, min(READ_DOC_MAX_CHARS, scaled))


@dataclass
class ReadContext:
    """One run's read state: the window every read uses, and what the run has
    been shown of each page - `(vault_id, rel) -> {"hash", "ranges"}`, against the
    version it was shown - which is what propose_edit checks before replacing a
    page whole.

    `last_read` is the newest read's receipt, kept so a cut the loop makes after
    the tool returned (note_result_cut) can take back what did not reach the
    model."""
    window: int
    seen: dict = field(default_factory=dict)
    last_read: dict | None = None


# Set per run by the caller that owns the loop (background agents, editors); the
# same idiom as write_gate._run_ctx. asyncio.to_thread copies the context, so the
# sync capabilities see this object and update its `seen` in place.
_read_ctx: ContextVar[ReadContext | None] = ContextVar("agent_read_ctx", default=None)


def set_read_context(window: int):
    return _read_ctx.set(ReadContext(window=int(window)))


def reset_read_context(token) -> None:
    _read_ctx.reset(token)


def current_read_window() -> int:
    ctx = _read_ctx.get()
    return ctx.window if ctx is not None else READ_DOC_DEFAULT_CHARS


def _merge_ranges(ranges: list) -> list:
    out: list = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def _note_seen(vault_id: str, rel: str, text: str, start: int, end: int) -> None:
    """Record that this run was shown `text[start:end]` of a page."""
    ctx = _read_ctx.get()
    if ctx is None or end <= start:
        return
    from src.write_gate import _content_hash
    digest = _content_hash(text)
    entry = ctx.seen.get((vault_id, rel))
    if entry is None or entry["hash"] != digest:
        entry = ctx.seen[(vault_id, rel)] = {"hash": digest, "ranges": []}
    entry["ranges"] = _merge_ranges(entry["ranges"] + [[start, end]])


def _content_lead(result: str, shown: int) -> int:
    """Where the page text starts in a window_document result: 0 when unframed,
    else after the PARTIAL VIEW header (the footer follows the text)."""
    if len(result) == shown:
        return 0
    return max(0, result.rfind(f"\n\n{TRUNCATION_MARKER}") - shown)


def _note_read(vault_id: str, rel: str, text: str, result: str,
               lo: int, hi: int, shown: int) -> None:
    """Record a read tool's result: `text[lo:hi]` seen, its last `shown` chars
    delivered as the page text inside `result`. Keeps a receipt for
    note_result_cut."""
    ctx = _read_ctx.get()
    if ctx is None or hi <= lo:
        return
    key = (vault_id, rel)
    before = ctx.seen.get(key)
    ctx.last_read = {
        "key": key, "text": text, "result": result, "lo": lo, "hi": hi,
        "shown": shown, "lead": _content_lead(result, shown),
        "before": None if before is None else
        {"hash": before["hash"], "ranges": [list(r) for r in before["ranges"]]}}
    _note_seen(vault_id, rel, text, lo, hi)


def note_result_cut(tool: str, full: str, delivered: str) -> None:
    """The loop cut a tool result after the tool returned (agent_runner's size
    and context-room backstops). If it was a read, undo what that read recorded
    and count only the page text that reached the model."""
    ctx = _read_ctx.get()
    if (tool not in ("read_document", "read_section") or ctx is None
            or ctx.last_read is None or ctx.last_read["result"] != full):
        return
    receipt, ctx.last_read = ctx.last_read, None
    kept = next((i for i, (a, b) in enumerate(zip(full, delivered)) if a != b),
                min(len(full), len(delivered)))
    got = min(receipt["shown"], max(0, kept - receipt["lead"]))
    if got == receipt["shown"]:
        return                      # only the footer was cut
    if receipt["before"] is None:
        ctx.seen.pop(receipt["key"], None)
    else:
        ctx.seen[receipt["key"]] = receipt["before"]
    if got:
        vault_id, rel = receipt["key"]
        _note_seen(vault_id, rel, receipt["text"], receipt["lo"],
                   receipt["hi"] - (receipt["shown"] - got))


def _note_written(vault_id: str, rel: str, text: str, whole: bool) -> None:
    """After this run's own write: a page it had seen whole (or created) stays seen
    whole; otherwise offsets have moved and nothing of the new text counts as seen."""
    ctx = _read_ctx.get()
    if ctx is None:
        return
    from src.write_gate import _content_hash
    ctx.seen[(vault_id, rel)] = {"hash": _content_hash(text),
                                 "ranges": [[0, len(text)]] if whole and text else []}


def _unseen(vault_id: str, rel: str, text: str) -> list | None:
    """Ranges of `text` this run has not been shown; None outside a read context."""
    ctx = _read_ctx.get()
    if ctx is None:
        return None
    from src.write_gate import _content_hash
    entry = ctx.seen.get((vault_id, rel))
    if entry is None or entry["hash"] != _content_hash(text):
        return [(0, len(text))] if text else []
    gaps, cursor = [], 0
    for start, end in entry["ranges"]:
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < len(text):
        gaps.append((cursor, len(text)))
    return gaps


def _blocks(text: str) -> list[tuple[int, int, str]]:
    """The page cut flat at every heading: (start, end, label). The first block is
    everything above the first heading, frontmatter included. md_sections decides
    what a heading is, so `#` lines inside fences never split a block."""
    from src import md_sections
    sections = md_sections.parse_sections(text)
    starts = {}
    for s in sections:
        if s["level"] > 0:
            indent = "  " * (s["level"] - 1)
            starts[md_sections.section_start(text, s)] = f"[{s['index']}] {indent}{s['heading']}"
    top = next((s for s in sections if s["level"] == 0), None)
    top_label = (f"[{top['index']}] (content before first heading)" if top
                 else "(frontmatter)")
    bounds = sorted({0, len(text), *starts})
    return [(a, b, starts.get(a, top_label)) for a, b in zip(bounds, bounds[1:])]


def window_document(text: str, window: int, offset: int | None = None,
                    label: str = "", tool: str | None = "read_document") -> tuple[str, int, int]:
    """(result, start, end): `text` whole when it fits, else a partial view of whole
    blocks (see _blocks) starting at `offset`.

    A partial view is framed OUTSIDE the content: a header listing every block as
    shown / not shown, then `text[start:end]` exactly, then a TRUNCATION_MARKER
    footer naming the offset that continues. A block bigger than the window is
    cut at a line end. Continuation offsets are always block or line starts, so
    paging rebuilds the text byte for byte. `tool=None` is for a reader with no
    read tools: the frame says the rest is unavailable instead of how to get it."""
    n = len(text)
    start = 0
    if offset:
        start = max(0, int(offset))
        if start >= n:
            return (f"(offset {start} is past the end; the text has {n} characters)",
                    0, 0)
        start = text.rfind("\n", 0, start) + 1      # never start mid-line
    if start == 0 and n <= window:
        return text, 0, n

    blocks = _blocks(text)
    what = label or "this text"

    def header(end: int) -> str:
        rows = []
        for a, b, name in blocks:
            if a >= start and b <= end:
                status, size = "shown    ", ""
            elif b <= start or a >= end:
                status, size = "not shown", f" ({b - a:,} chars)"
            else:
                status = "partly   "
                size = f" ({max(0, min(b, end) - max(a, start)):,} of {b - a:,} chars shown)"
            rows.append(f"  {status}  {name}{size}")
        if tool:
            more = (f"continue in order with {tool}(offset={end})" if end < n
                    else "this view reaches the end")
            how = (f"Read a missing section with read_section, or {more}. "
                   "Do not rewrite this page from this view.")
        else:
            how = ("The parts not shown are not available to you; say so when a "
                   "question needs them.")
        return (f"{PARTIAL_VIEW_MARKER} of {what} ({n:,} chars). This view holds only "
                f"the parts marked \"shown\"; the others are NOT in it.\n"
                + "\n".join(rows) + f"\n{how}]\n\n")

    budget = max(window - len(header(n)) - 200, window // 2)
    end = start
    for a, b, _ in blocks:
        if b <= start:
            continue
        if b - start > budget:
            break
        end = b
    if end == start:        # the next block alone overflows: cut at a line end
        cut = text.rfind("\n", start, start + budget)
        end = cut + 1 if cut > start else min(n, start + budget)

    hidden = sum(1 for a, b, _ in blocks if not (a >= start and b <= end))
    footer = (f"\n\n{TRUNCATION_MARKER}: end of partial view - characters {start}-{end} "
              f"of {n}; {hidden} part(s) not shown, listed above.")
    footer += f" Continue with offset={end}.]" if end < n and tool else "]"
    return header(end) + text[start:end] + footer, start, end


def read_document(vault_id: str, doc_id: str, offset: int | None = None) -> str:
    """Read a document's raw markdown, through the run's staged overlay
    (write_gate) so the agent sees its own pending proposals. A page longer than
    the run's read window comes back as a partial view (window_document); `offset`
    continues it, so no part of a page is unreachable."""
    from src import write_gate
    try:
        safe = _doc_id(doc_id)
        text = write_gate.read_through(vault_id, safe)
    except Exception as e:  # pragma: no cover - defensive
        return f"(failed to read '{doc_id}': {e})"
    if text is None:
        return f"(document '{doc_id}' not found on disk)"
    result, start, end = window_document(text, current_read_window(), offset,
                                         label=f"'{safe}'")
    _note_read(vault_id, safe, text, result, start, end, end - start)
    return result


def get_outline(vault_id: str, doc_id: str) -> str:
    """Section outline (heading tree with indices) of a document."""
    from src import md_sections, write_gate
    try:
        safe = _doc_id(doc_id)
        text = write_gate.read_through(vault_id, safe)
    except Exception as e:  # pragma: no cover - defensive
        return f"(failed to read '{doc_id}': {e})"
    if text is None:
        return f"(document '{doc_id}' not found on disk)"
    outline = md_sections.build_outline(md_sections.parse_sections(text))
    return outline or "(document has no headings)"


def section_text(vault_id: str, doc_id: str, section_heading: str,
                 section_index: int | None = None) -> str:
    """Full body of one section, read through the run's staged overlay. Raises
    ValueError naming the available sections when the heading doesn't resolve."""
    from src import md_sections
    content, sections = _sections_for(vault_id, _doc_id(doc_id))
    if content is None:
        raise ValueError(f"not found: {doc_id}")
    section, err = _resolve_section(sections, section_heading, section_index)
    if err:
        raise ValueError(err)
    return md_sections.section_body(content, section)


def read_section(vault_id: str, doc_id: str, section_heading: str,
                 section_index: int | None = None,
                 offset: int | None = None) -> str:
    """One section's body, windowed like read_document (offsets within the
    section). Counts toward the page's seen text, heading line included."""
    from src import md_sections
    rel = _doc_id(doc_id)
    content, sections = _sections_for(vault_id, rel)
    if content is None:
        return f"read_section: not found: {doc_id}"
    section, err = _resolve_section(sections, section_heading, section_index)
    if err:
        return f"read_section: {err}"
    body = md_sections.section_body(content, section)
    result, start, end = window_document(
        body, current_read_window(), offset,
        label=f"section '{section['heading']}' of '{rel}'", tool="read_section")
    if end > start:
        base = section["content_start"]
        lo = md_sections.section_start(content, section) if start == 0 else base + start
        _note_read(vault_id, rel, content, result, lo, base + end, end - start)
    return result


# ---------------------------------------------------------------------------
# Write proposals (all funnel through the write gate - never direct writes)
# ---------------------------------------------------------------------------

def _stage(vault_id: str, rel: str, new_content: str, note: str) -> str:
    # gated_write: stages in propose mode, applies-with-checkpoint in act mode
    # (the mode rides the run context, set from the blessed agent file).
    from src import write_gate
    current = write_gate.read_through(vault_id, rel)
    # A write that ADDS a read tool's note copied text out of a partial view.
    # Counting, not mere presence, so a page that legitimately quotes the
    # marker (help pages, run logs) can still be edited.
    for marker in (PARTIAL_VIEW_MARKER, TRUNCATION_MARKER):
        if new_content.count(marker) > (current or "").count(marker):
            return (f"refused - the new text contains the read tool's '{marker}...' "
                    "note, which is not part of the page. Remove it, and read any part "
                    "you have not seen before changing it.")
    whole_before = current is None or not _unseen(vault_id, rel, current)
    result = write_gate.gated_write(vault_id, rel, new_content, note=note)
    if (_read_ctx.get() is not None
            and write_gate.read_through(vault_id, rel) == new_content):
        _note_written(vault_id, rel, new_content, whole_before)
    return result


def _unseen_summary(text: str, gaps: list) -> str:
    """The blocks a gap touches, e.g. `[3] ## Key Locations, [5] ## GM Hook`."""
    names = [name for a, b, name in _blocks(text)
             if any(a < g_end and g_start < b for g_start, g_end in gaps)]
    shown = ", ".join(re.sub(r"\]\s+", "] ", n, count=1) for n in names[:12])
    return shown + (f", and {len(names) - 12} more" if len(names) > 12 else "")


def propose_create(vault_id: str, doc_id: str, content: str, note: str = "") -> str:
    """Propose a brand-new page; errors if the page already exists."""
    from src import write_gate
    rel = _doc_id(doc_id)
    if write_gate.read_through(vault_id, rel) is not None:
        return (f"propose_create: '{rel}' already exists - use propose_edit or "
                "propose_append instead.")
    body = content.rstrip() + "\n"
    result = _stage(vault_id, rel, body, note or f"new page {rel}")
    return f"propose_create: {result}"


def propose_edit(vault_id: str, doc_id: str, new_content: str, note: str = "") -> str:
    """Propose replacing a page's full content; errors if the page is missing."""
    from src import write_gate
    rel = _doc_id(doc_id)
    current = write_gate.read_through(vault_id, rel)
    if current is None:
        return f"propose_edit: '{rel}' not found - use propose_create for new pages."
    # Regenerating a large page whole is bounded by the reply length - the shape
    # of an edit that silently drops the tail. Route to targeted edits instead.
    if len(current) > READ_DOC_MAX_CHARS:
        return (f"propose_edit: '{rel}' is {len(current)} characters, larger than one "
                f"read window ({READ_DOC_MAX_CHARS}); replacing it whole risks dropping "
                f"text. Use propose_section_edit or propose_replace_text instead.")
    # Read-before-write: a whole-page replacement written from a partial view
    # deletes what the model never saw. Enforced here, not asked for in a prompt.
    gaps = _unseen(vault_id, rel, current)
    if gaps:
        seen = len(current) - sum(b - a for a, b in gaps)
        return (f"propose_edit: refused - in this run you have read {seen:,} of "
                f"{len(current):,} characters of '{rel}' as it is now; not read: "
                f"{_unseen_summary(current, gaps)}. Replacing the page whole would drop "
                "what you have not read. Change only the part you mean to with a "
                "section or passage tool, or read the rest first (read_section or "
                "read_document) and try again.")
    body = new_content.rstrip() + "\n"
    result = _stage(vault_id, rel, body, note or f"edit {rel}")
    return f"propose_edit: {result}"


def propose_replace_text(vault_id: str, doc_id: str, find: str, replace: str,
                         note: str = "") -> str:
    """Propose replacing ONE exact passage of a page (see md_sections.replace_text_once)."""
    from src import md_sections, write_gate
    rel = _doc_id(doc_id)
    current = write_gate.read_through(vault_id, rel)
    if current is None:
        return f"propose_replace_text: '{rel}' not found."
    body, err = md_sections.replace_text_once(current, find or "", replace or "")
    if err:
        return f"propose_replace_text: {err}"
    result = _stage(vault_id, rel, body, note or f"replace a passage in {rel}")
    return f"propose_replace_text: {result}"


def propose_append(vault_id: str, doc_id: str, content: str, note: str = "") -> str:
    """Propose appending a block to the end of an existing page."""
    from src import write_gate
    rel = _doc_id(doc_id)
    current = write_gate.read_through(vault_id, rel)
    if current is None:
        return f"propose_append: '{rel}' not found - use propose_create for new pages."
    body = current.rstrip() + "\n\n" + content.strip() + "\n"
    result = _stage(vault_id, rel, body, note or f"append to {rel}")
    return f"propose_append: {result}"


# --- whole-page removal and relocation ------------------------------------------
#
# The undo of propose_create, and the page-level move a human gets from /index.
# Same gate, same modes; the inbox shows the decision rather than a diff body.


def _inbound(vault_id: str, rel: str) -> int:
    from src import content_ops
    try:
        return content_ops.inbound_referrer_count(vault_id, rel)
    except Exception:  # pragma: no cover - a count must never fail the tool
        return 0


def propose_delete(vault_id: str, doc_id: str, note: str = "") -> str:
    """Propose deleting a whole page; inbound links are left to go unresolved."""
    from src import write_gate
    rel = _doc_id(doc_id)
    ok, msg = write_gate.gated_delete(vault_id, rel, note=note or f"delete {rel}")
    if not ok:
        return msg
    n = _inbound(vault_id, rel)
    tail = (f" {n} page(s) link to it; those links will become unresolved - fix or "
            "remove them unless the page is coming back." if n else "")
    return f"propose_delete: {msg}{tail}"


def propose_move(vault_id: str, doc_id: str, new_doc_id: str, note: str = "") -> str:
    """Propose moving/renaming a page; inbound links are rewritten to follow it."""
    from src import write_gate
    if not (new_doc_id or "").strip():
        return "propose_move: new_doc_id is required (the page's new path)."
    rel, dest = _doc_id(doc_id), _doc_id(new_doc_id)
    ok, msg = write_gate.gated_move(vault_id, rel, dest,
                                    note=note or f"move {rel} -> {dest}")
    if not ok:
        return msg
    n = _inbound(vault_id, dest if write_gate.current_mode() == "act-with-checkpoint"
                 else rel)
    tail = f" Links to it in {n} page(s) are rewritten to the new path." if n else ""
    return f"propose_move: {msg}{tail}"


# --- section-scoped proposals -------------------------------------------------
#
# Whole-document propose_edit forces a small model to re-emit a page to change
# one part of it - expensive, and it drops frontmatter and unrelated prose it
# was never asked to touch. These address ONE section instead, so the staged
# diff a human reviews is the size of the actual change. Addressing and splicing
# are md_sections' (shared with chat's section tools); staging is unchanged.


def _sections_for(vault_id: str, rel: str):
    """(content, sections) for a page, or (None, None) if it isn't on disk."""
    from src import md_sections, write_gate
    content = write_gate.read_through(vault_id, rel)
    if content is None:
        return None, None
    return content, md_sections.parse_sections(content)


def _resolve_section(sections, heading, index):
    """(section, error_message). The error names every available section - a
    small model recovers from a listed alternative, not from a bare failure."""
    from src import md_sections
    section = md_sections.lookup_section(sections, heading, index)
    if section is None:
        return None, (f"section '{heading}' not found. Available sections: "
                      + (md_sections.describe_sections(sections) or "(none)"))
    return section, ""


def propose_section_edit(vault_id: str, doc_id: str, section_heading: str,
                         new_content: str, section_index: int | None = None,
                         note: str = "") -> str:
    """Propose replacing ONE section's body, leaving its heading and the rest of
    the page untouched."""
    from src import md_sections
    rel = _doc_id(doc_id)
    content, sections = _sections_for(vault_id, rel)
    if content is None:
        return f"propose_section_edit: '{rel}' not found - use propose_create for new pages."
    section, err = _resolve_section(sections, section_heading, section_index)
    if err:
        return f"propose_section_edit: {err}"
    body = md_sections.replace_section(content, section, new_content)
    result = _stage(vault_id, rel, body,
                    note or f"edit section '{section['heading']}' in {rel}")
    return f"propose_section_edit: {result} (section '{section['heading']}')"


def propose_section_insert(vault_id: str, doc_id: str, heading: str,
                           content: str, position: str = "after",
                           reference_section: str = "",
                           reference_section_index: int | None = None,
                           note: str = "") -> str:
    """Propose inserting a new section before/after an existing one (or at the
    end of the page when no reference section is given)."""
    from src import md_sections
    rel = _doc_id(doc_id)
    current, sections = _sections_for(vault_id, rel)
    if current is None:
        return f"propose_section_insert: '{rel}' not found - use propose_create for new pages."

    position = (position or "after").strip().lower()
    if position not in ("before", "after"):
        position = "after"

    reference = None
    if reference_section:
        reference, err = _resolve_section(sections, reference_section,
                                          reference_section_index)
        if err:
            return f"propose_section_insert: {err}"

    body = md_sections.insert_section(current, heading, content,
                                      reference=reference, position=position)
    where = f"{position} '{reference_section}'" if reference else "at end"
    result = _stage(vault_id, rel, body,
                    note or f"insert section '{heading}' in {rel}")
    return f"propose_section_insert: {result} ('{heading}' {where})"


def propose_section_delete(vault_id: str, doc_id: str, section_heading: str,
                           section_index: int | None = None,
                           note: str = "") -> str:
    """Propose removing a whole section - its heading and its body."""
    from src import md_sections
    rel = _doc_id(doc_id)
    content, sections = _sections_for(vault_id, rel)
    if content is None:
        return f"propose_section_delete: '{rel}' not found."
    section, err = _resolve_section(sections, section_heading, section_index)
    if err:
        return f"propose_section_delete: {err}"
    body = md_sections.delete_section(content, section)
    removed = len(content) - len(body)
    result = _stage(vault_id, rel, body,
                    note or f"delete section '{section['heading']}' from {rel}")
    return (f"propose_section_delete: {result} "
            f"(section '{section['heading']}', {removed} chars removed)")


# --- wikilink add / remove ----------------------------------------------------

def _related_section(content: str):
    """The page's `## Related` section dict, or None."""
    from src import md_sections
    for s in md_sections.parse_sections(content):
        if s["level"] > 0 and s["heading_text"].strip().lower() == "related":
            return s
    return None


# A markdown list marker: bullet (-, *, +) or ordered (1. / 1)). Matched against
# the line ALREADY stripped of indentation, so nested list items count too.
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")

# A task checkbox immediately after the marker. Task items are NOT link
# listings - `- [x] [[X]]` records that something was DONE and `- [ ] [[X]]` is
# outstanding work. Deleting either destroys information a link list never
# carried, so these are protected and reported, never pruned.
_TASK_BOX_RE = re.compile(r"^\[[ xX]\][ \t]*")

# What may remain beside the link on a removable bullet: emphasis markers and
# trailing punctuation, nothing that carries meaning.
_BULLET_DECORATION = " \t*_`~-–—:;,.()"


def _classify_link_lines(content: str, target_doc: str) -> tuple[list[int], dict[int, str]]:
    """Split the lines mentioning target_doc into (removable, {index: reason}).

    REMOVABLE: a plain list bullet whose only payload is the link - `-`, `*`,
    `+`, `1.`, `1)`, nested/indented, with emphasis or trailing punctuation
    allowed. That is the shape apply_wikilink writes, so a pruning agent can
    undo a filed link without touching anything a human composed.

    PROTECTED: everything else that mentions the target - a link inside a
    sentence, a bullet carrying prose or a second link, and TASK items
    (`- [ ]` / `- [x]`), which are records of work rather than link listings.
    The caller reports these instead of editing them.
    """
    from src.content_ops import iter_wikilinks, link_targets_doc
    removable: list[int] = []
    protected: dict[int, str] = {}
    for i, line in enumerate(content.split("\n")):
        stripped = line.strip()
        matched = [m for m, t, _a, _al, _e in iter_wikilinks(stripped)
                   if link_targets_doc(t, target_doc)]
        if not matched:
            continue

        marker = _LIST_MARKER_RE.match(stripped)
        if marker is None:                      # prose, heading, table cell...
            protected[i] = "prose"
            continue
        payload = stripped[marker.end():]
        if _TASK_BOX_RE.match(payload):         # a task, not a link listing
            protected[i] = "task"
            continue

        remainder = payload
        for m in matched:
            remainder = remainder.replace(m.group(0), "")
        if remainder.strip(_BULLET_DECORATION):  # carries something else
            protected[i] = "prose"
        else:
            removable.append(i)
    return removable, protected


def _link_bullet_lines(content: str, target_doc: str) -> list[int]:
    """Removable link-bullet line indices (see _classify_link_lines)."""
    return _classify_link_lines(content, target_doc)[0]


def apply_wikilink(vault_id: str, source_doc: str, target_doc: str,
                   reason: str = "") -> str:
    """Propose adding a wikilink to target_doc under a `## Related` section in
    source_doc. Nothing touches the real page here: the change goes through the
    write gate like every proposal.

    It never edits existing prose - only adds a Related link. Reads go
    through the run's staged overlay so multiple links to the same source
    accumulate into one reviewable shadow.
    """
    from src import md_sections, write_gate
    from src.content_ops import iter_wikilinks, link_targets_doc

    src_rel = source_doc.lstrip("/")
    content = write_gate.read_through(vault_id, src_rel)
    if content is None:
        return f"apply_wikilink: source '{source_doc}' not found on disk."

    target_stem = os.path.splitext(target_doc.lstrip("/"))[0]
    # Plain form, NOT "[[/stem]]". The agents that call this also write prose
    # links through propose_section_edit, and a model writes those the Obsidian
    # way - unanchored. Emitting the root-anchored spelling here put two spellings
    # of one link on the same page, which a pruning agent then reads as a
    # duplicate. target_stem is the full vault-relative path minus extension, so
    # the suffix match resolve_linkpath does on it is still unambiguous.
    wikilink = f"[[{target_stem}]]"

    # Idempotency: does any existing link already resolve to the target? Matched
    # per path-segment (link_targets_doc), NOT by substring - a page linking
    # [[Ceres Station]] must not suppress a genuine link to [[Ceres]].
    if any(link_targets_doc(t, target_doc) for _m, t, _a, _al, _e
           in iter_wikilinks(content)):
        return f"apply_wikilink: '{source_doc}' already links to '{target_doc}'; skipped."

    related_line = f"- {wikilink}"
    related = _related_section(content)
    if related is not None:
        # Add the bullet at the END OF THE RELATED SECTION - not end of file.
        # Related is often not the last section, and appending at EOF filed the
        # link under whatever section happened to come last.
        body = md_sections.section_body(content, related).strip()
        new_body = (body + "\n" + related_line) if body else related_line
        new_content = md_sections.replace_section(content, related, new_body)
    else:
        # Same shape the branch above produces, so a page's Related section
        # looks identical whether this call created it or extended it.
        new_content = md_sections.insert_section(content, "## Related", related_line)

    try:
        note = f"{source_doc} -> {target_doc}" + (f": {reason}" if reason else "")
        result = _stage(vault_id, src_rel, new_content, note)
    except Exception as e:  # pragma: no cover - defensive
        return f"apply_wikilink: staging failed for '{source_doc}': {e}"
    return f"apply_wikilink: {result} ({wikilink} proposed{' - ' + reason if reason else ''})"


def remove_wikilink(vault_id: str, source_doc: str, target_doc: str,
                    reason: str = "") -> str:
    """Propose REMOVING a wikilink bullet from source_doc - the counterpart to
    apply_wikilink, so an agent maintaining a link structure can prune it and
    not only grow it.

    Only removes list bullets whose sole content is the link. A link written
    into a sentence is left in place and reported, because deleting it would
    mean rewriting someone's prose.
    """
    from src import md_sections, write_gate
    from src.content_ops import iter_wikilinks, link_targets_doc

    src_rel = source_doc.lstrip("/")
    content = write_gate.read_through(vault_id, src_rel)
    if content is None:
        return f"remove_wikilink: source '{source_doc}' not found on disk."

    present = any(link_targets_doc(t, target_doc) for _m, t, _a, _al, _e
                  in iter_wikilinks(content))
    if not present:
        return f"remove_wikilink: '{source_doc}' does not link to '{target_doc}'; nothing to do."

    lines = content.split("\n")
    bullets, protected = _classify_link_lines(content, target_doc)
    if not bullets:
        # Say WHICH protection applied - an agent told "it's a task" can report
        # that accurately instead of retrying or trying to route around it.
        if "task" in protected.values():
            return (f"remove_wikilink: '{source_doc}' links to '{target_doc}' from a "
                    "TASK item (`- [ ]` / `- [x]`); left unchanged. A task records "
                    "outstanding or completed work, not a filed link - removing it "
                    "would delete something a link list never carried.")
        return (f"remove_wikilink: '{source_doc}' links to '{target_doc}' only inside "
                "prose, not as a plain list bullet; left unchanged. Use "
                "propose_section_edit if that sentence genuinely needs rewriting.")

    # ONE bullet per call, not every bullet naming the target. A page can spell
    # the same link twice, and deleting both when the agent asked to drop a
    # duplicate severed pages from their hub instead of tidying them. Dropping
    # the LAST match leaves the earliest bullet standing, so "remove the
    # duplicate" keeps the original; a genuine prune of a single link is
    # unchanged, and the caller is told what is left so it can call again.
    drop = bullets[-1]
    remaining = len(bullets) - 1
    kept = [ln for i, ln in enumerate(lines) if i != drop]
    new_content = "\n".join(kept)

    # If that emptied the Related section, take the now-pointless heading too.
    related = _related_section(new_content)
    if related is not None and not md_sections.section_body(new_content, related).strip():
        new_content = md_sections.delete_section(new_content, related)

    try:
        note = (f"unlink {source_doc} -> {target_doc}"
                + (f": {reason}" if reason else ""))
        result = _stage(vault_id, src_rel, new_content, note)
    except Exception as e:  # pragma: no cover - defensive
        return f"remove_wikilink: staging failed for '{source_doc}': {e}"
    return (f"remove_wikilink: {result} (1 link line removed"
            + (f"; {remaining} further line(s) on this page still link to "
               f"'{target_doc}' - call again to remove another" if remaining else "")
            + f"{' - ' + reason if reason else ''})")


# ---------------------------------------------------------------------------
# Ledgers (append-only; the durable half of cross-run memory)
# ---------------------------------------------------------------------------

def _ledger_owner() -> str | None:
    """Owned-area path of the caller ("agents/{slug}" / "editors/{slug}").

    Taken from the run context rather than a tool argument, for the same reason
    write_gate does it: identity the model can type is identity the model can
    forge, and a ledger belongs to exactly one owner. Outside a run there is no
    owner, so the tools refuse rather than guessing.
    """
    from src import write_gate
    ctx = write_gate.current_run()
    return ctx[1] if ctx else None


async def remember(vault_id: str, ledger: str, items: list) -> str:
    """Append items to a named append-only ledger (created on first use)."""
    owner = _ledger_owner()
    if not owner:
        return "remember: no active run - ledgers are per-agent and need a run context."
    from src.background_agents import apply_ledger_ops
    notes = await apply_ledger_ops(
        vault_id, owner, [{"ledger": ledger, "items": items}])
    return "remember: " + ("; ".join(notes) if notes else "nothing to record.")


async def forget(vault_id: str, ledger: str) -> str:
    """Delete an entire ledger."""
    owner = _ledger_owner()
    if not owner:
        return "forget: no active run - ledgers are per-agent and need a run context."
    from src.background_agents import apply_ledger_ops
    notes = await apply_ledger_ops(
        vault_id, owner, [{"ledger": ledger, "forget": True}])
    return "forget: " + ("; ".join(notes) if notes else "nothing to forget.")


# Recall window bounds, single-sourced into BOTH the function default and the
# tool schema below (the list_documents pattern), so the model is told the numbers
# the code enforces. The ceiling is the storage cap - asking for more rows than
# a ledger can hold is meaningless.
RECALL_DEFAULT_ROWS = AGENT_LEDGER_RECALL_ROWS
RECALL_MIN_ROWS = 1
RECALL_MAX_ROWS = AGENT_LEDGER_MAX_ITEMS


def recall(vault_id: str, ledger: str = "",
           max_rows: int = RECALL_DEFAULT_ROWS) -> str:
    """Read one of the caller's own ledgers, or list which ones it has.

    Sync, unlike its write-side siblings: a read touches no file and needs no git
    commit. The escape hatch for an injected view that had to elide rows - see
    context_providers.LedgerProvider, which declares the gap this closes.
    """
    owner = _ledger_owner()
    if not owner:
        return "recall: no active run - ledgers are per-agent and need a run context."
    from src.background_agents import read_agent_ledgers
    from src.ledgers import recall_text
    return recall_text(read_agent_ledgers(vault_id, owner), ledger, max_rows)


# Tools whose presence means the owner keeps ledgers - and therefore that the
# ledgers page must be INJECTED for them, whether or not `memory:` is on. A
# ledger write needs only a run context, so an owner granted `remember` with
# memory off recorded rows every run and never saw one: add-only with no read is
# not a memory system. `recall` counts too - an owner granted only recall is a
# read-only consumer of rows an earlier run wrote.
#
# NOT the same set as editor_registry.EDITOR_LEDGER_CAPABILITIES, which lists the
# tools an editor must BROKER to the worker because they write. `recall` must
# never join that one: a read needs no git and runs in-process. Do not merge.
LEDGER_TOOL_NAMES = {"remember", "forget", "recall"}


def uses_ledgers(memory: bool, tool_names) -> bool:
    """Whether the ledgers page should be injected for this owner."""
    return bool(memory) or bool(LEDGER_TOOL_NAMES & set(tool_names or ()))


def implied_capabilities(granted, memory: bool) -> list[str]:
    """Tools that come with a grant without being named in it. Each one is a tool
    the model is TOLD to call by another tool's output, and a tool it was never
    granted is a dead end:
    - `recall` wherever ledgers are in play: it reads the owner's OWN ledgers,
      and the injected view may have had to elide rows;
    - `read_section` with `read_document`: a partial view tells the model to
      read the sections it does not show.
    Resolved where the tool list is built, so the prompt's tool list and the
    native schemas agree."""
    names = set(granted or ())
    out = []
    if "recall" not in names and uses_ledgers(memory, names):
        out.append("recall")
    if "read_document" in names and "read_section" not in names:
        out.append("read_section")
    return out


# ---------------------------------------------------------------------------
# Tool schemas for the generic capabilities
# ---------------------------------------------------------------------------

_PROPOSAL_NOTE = (
    "The change is staged for the human's review inbox (/agents); agents "
    "trusted with act-with-checkpoint mode have it applied immediately with "
    "a checkpoint commit."
)

GENERIC_TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "search_wiki",
        "description": "Semantic + full-text search across this vault. Returns chunk and whole-document matches with scores.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "top_k": {"type": "integer", "description": "How many results.",
                      "default": 8, "minimum": 1, "maximum": 25},
        }, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "find_related",
        "description": "Documents related to a page via wikilinks, shared tags, and embedding similarity.",
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to find relatives of."},
            "top_k": {"type": "integer", "description": "How many results.",
                      "default": 10, "minimum": 1, "maximum": 25},
        }, "required": ["doc_id"]},
    }},
    {"type": "function", "function": {
        "name": "list_documents",
        "description": "List pages in this vault, optionally restricted to a folder and/or a tag.",
        "parameters": {"type": "object", "properties": {
            "path_prefix": {"type": "string", "default": "",
                            "description": "Only pages whose path starts with this folder prefix (e.g. 'Physics/'). Agent-owned pages are hidden unless you name that folder explicitly - pass "
                            f"'{AGENT_OUTPUT_DIR}/agents/<slug>/' to list another agent's reports and logs."},
            "tag": {"type": "string", "default": "",
                    "description": "Only pages carrying this tag."},
            "limit": {"type": "integer",
                      "description": "Max rows returned; the result header still reports the true total when capped.",
                      "default": LIST_DOCS_DEFAULT_LIMIT, "minimum": 1,
                      "maximum": LIST_DOCS_MAX_LIMIT},
            "after": {"type": "string", "default": "",
                      "description": "Pagination cursor: pass the 'after=' value from a previous call's header to fetch the next page of a vault larger than one call can return."},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": "read_document",
        "description": ("Read a document's markdown to inspect it before acting on it. A page "
                        "too long for one read comes back as a PARTIAL VIEW: whole sections, "
                        "headed by a list of every section marked shown or not shown."),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The document path (doc_id) to read."},
            "offset": {"type": "integer", "minimum": 0,
                       "description": "Where to continue a partial view; the view names the value."},
        }, "required": ["doc_id"]},
    }},
    {"type": "function", "function": {
        "name": "get_outline",
        "description": "Get a document's section outline (heading tree) without its full text.",
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The document path (doc_id) to outline."},
        }, "required": ["doc_id"]},
    }},
    {"type": "function", "function": {
        "name": "read_section",
        "description": "Read ONE section's body (heading from get_outline) - the way to read a large page part by part.",
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The document path (doc_id)."},
            "section_heading": {"type": "string", "description": "Heading of the section to read, e.g. 'Overview'. Use '(top)' for the text above the first heading."},
            "section_index": {"type": "integer", "description": "Outline index from get_outline, to disambiguate when several sections share a heading."},
            "offset": {"type": "integer", "minimum": 0,
                       "description": "Where to continue a partial view of a long section; the view names the value."},
        }, "required": ["doc_id", "section_heading"]},
    }},
    {"type": "function", "function": {
        "name": "apply_wikilink",
        "description": ("Propose adding a wikilink from source_doc to target_doc under a "
                        "'## Related' section (idempotent). " + _PROPOSAL_NOTE +
                        " Use ONLY for the most confident missing-link suggestions; "
                        "never for duplicates or uncertain links."),
        "parameters": {"type": "object", "properties": {
            "source_doc": {"type": "string", "description": "doc_id of the page to add the link TO."},
            "target_doc": {"type": "string", "description": "doc_id of the page to link."},
            "reason": {"type": "string", "default": "", "description": "Short reason the link makes sense."},
        }, "required": ["source_doc", "target_doc"]},
    }},
    {"type": "function", "function": {
        "name": "propose_create",
        "description": "Propose a brand-new page with the given content. " + _PROPOSAL_NOTE,
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "Path for the new page (e.g. 'Physics/Quantum Tunneling')."},
            "content": {"type": "string", "description": "Full markdown content of the new page."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "content"]},
    }},
    {"type": "function", "function": {
        "name": "propose_edit",
        "description": ("Propose replacing an existing page's full content. Only for a page "
                        "you have read in full in this run - otherwise it is refused; to "
                        "change part of a page, use a section or passage tool. "
                        + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to edit."},
            "new_content": {"type": "string", "description": "The complete replacement markdown."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "new_content"]},
    }},
    {"type": "function", "function": {
        "name": "propose_replace_text",
        "description": ("Propose replacing ONE exact passage of a page - for small changes, "
                        "especially in long pages or sections. `find` must match the page "
                        "exactly and occur exactly once. " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to edit."},
            "find": {"type": "string", "description": "The exact text to replace, copied from the page."},
            "replace": {"type": "string", "description": "The new text."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "find", "replace"]},
    }},
    {"type": "function", "function": {
        "name": "propose_append",
        "description": "Propose appending a markdown block to the end of an existing page. " + _PROPOSAL_NOTE,
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to append to."},
            "content": {"type": "string", "description": "The markdown block to append."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "content"]},
    }},
    {"type": "function", "function": {
        "name": "propose_delete",
        "description": ("Propose deleting a whole page - the counterpart to propose_create, "
                        "for a page that is obsolete, empty, or merged into another. Links to "
                        "it from other pages are NOT removed; they become unresolved. "
                        + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to delete."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the deletion."},
        }, "required": ["doc_id"]},
    }},
    {"type": "function", "function": {
        "name": "propose_move",
        "description": ("Propose moving or renaming a page. Links to it from other pages are "
                        "rewritten to follow it, so nothing breaks. " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to move."},
            "new_doc_id": {"type": "string", "description": "The page's new path, e.g. 'Archive/Old Notes'."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the move."},
        }, "required": ["doc_id", "new_doc_id"]},
    }},
    {"type": "function", "function": {
        "name": "propose_section_edit",
        "description": ("Propose replacing ONE section's body, keeping its heading and the "
                        "rest of the page untouched. Prefer this over propose_edit whenever "
                        "you are changing part of a page: you send only the new section, and "
                        "the human reviews a small diff. Call get_outline first to see the "
                        "section names. " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to edit."},
            "section_heading": {"type": "string", "description": "Heading of the section to replace, e.g. 'Overview' or '## Overview'. Use '(top)' for the text above the first heading."},
            "new_content": {"type": "string", "description": "The replacement markdown for that section's body. Do NOT repeat the heading line."},
            "section_index": {"type": "integer", "description": "Outline index from get_outline, to disambiguate when several sections share a heading."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "section_heading", "new_content"]},
    }},
    {"type": "function", "function": {
        "name": "propose_section_insert",
        "description": ("Propose adding a NEW section to an existing page, positioned relative "
                        "to a section that is already there (or at the end if you give no "
                        "reference_section). " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to add a section to."},
            "heading": {"type": "string", "description": "Heading for the new section; a bare title becomes a '##' heading."},
            "content": {"type": "string", "description": "Markdown body of the new section."},
            "position": {"type": "string", "default": "after", "description": "'before' or 'after' the reference_section."},
            "reference_section": {"type": "string", "default": "", "description": "Heading of the existing section to position against. Omit to add at the end of the page."},
            "reference_section_index": {"type": "integer", "description": "Outline index of the reference section, to disambiguate duplicate headings."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "heading", "content"]},
    }},
    {"type": "function", "function": {
        "name": "propose_section_delete",
        "description": ("Propose removing a whole section - heading and body - from a page. "
                        "Any deeper sub-sections nested under it go too. " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "doc_id": {"type": "string", "description": "The page to remove a section from."},
            "section_heading": {"type": "string", "description": "Heading of the section to delete."},
            "section_index": {"type": "integer", "description": "Outline index, to disambiguate when several sections share a heading."},
            "note": {"type": "string", "default": "", "description": "Short reviewer-facing reason for the proposal."},
        }, "required": ["doc_id", "section_heading"]},
    }},
    {"type": "function", "function": {
        "name": "remove_wikilink",
        "description": ("Propose removing a wikilink from source_doc - the counterpart to "
                        "apply_wikilink, for pruning a link structure rather than only growing "
                        "it. Only removes list bullets whose sole content is that link; a link "
                        "written into a sentence is reported and left alone. " + _PROPOSAL_NOTE),
        "parameters": {"type": "object", "properties": {
            "source_doc": {"type": "string", "description": "doc_id of the page to remove the link FROM."},
            "target_doc": {"type": "string", "description": "doc_id the link points at."},
            "reason": {"type": "string", "default": "", "description": "Short reason the link should go."},
        }, "required": ["source_doc", "target_doc"]},
    }},
    {"type": "function", "function": {
        "name": "remember",
        "description": (
            "Record items to a named append-only ledger that survives every future run. "
            "Use this for facts you must never lose - topics you have already published, "
            "pages you have already processed. Your memory note is rewritten each run and "
            "cannot be trusted to carry a growing list; a ledger can. Name the ledger "
            "yourself, in plain words describing what it tracks; reuse the same name to "
            "add to it. Rows are deduplicated for you, so re-recording is harmless. "
            "Call this AS SOON AS you decide something, not at the end of the run."),
        "parameters": {"type": "object", "properties": {
            "ledger": {"type": "string", "description":
                       "Ledger name, e.g. 'Topics covered'. Reuse the exact name to append."},
            "items": {"type": "array", "items": {"type": "string"},
                      "description": "One entry per item. Short, one line each."},
        }, "required": ["ledger", "items"]},
    }},
    {"type": "function", "function": {
        "name": "forget",
        "description": (
            "Delete an entire ledger that has served its purpose. Individual rows can "
            "never be removed - only the whole ledger - because deciding a single row no "
            "longer matters is exactly the judgement that goes wrong. Use this when the "
            "work the ledger tracked is finished."),
        "parameters": {"type": "object", "properties": {
            "ledger": {"type": "string", "description": "Name of the ledger to delete."},
        }, "required": ["ledger"]},
    }},
    {"type": "function", "function": {
        "name": "recall",
        "description": (
            "Read the rows of one of your own ledgers. Use this whenever a ledger in "
            "your prompt is marked as only partly shown - those rows exist and you "
            "cannot see them, so check here before concluding something is not "
            "recorded. Call it with no ledger name to list the ledgers you have."),
        "parameters": {"type": "object", "properties": {
            "ledger": {"type": "string", "default": "",
                       "description": "Name of the ledger to read; omit to list the ledgers you have."},
            "max_rows": {"type": "integer",
                         "description": "How many rows to return; a longer ledger keeps its newest rows and says how many it hid.",
                         "default": RECALL_DEFAULT_ROWS,
                         "minimum": RECALL_MIN_ROWS, "maximum": RECALL_MAX_ROWS},
        }, "required": []},
    }},
]

_GENERIC_FNS = {
    "search_wiki": search_wiki,
    "find_related": find_related,
    "list_documents": list_documents,
    "read_document": read_document,
    "get_outline": get_outline,
    "read_section": read_section,
    "apply_wikilink": apply_wikilink,
    "remove_wikilink": remove_wikilink,
    "propose_create": propose_create,
    "propose_edit": propose_edit,
    "propose_replace_text": propose_replace_text,
    "propose_append": propose_append,
    "propose_delete": propose_delete,
    "propose_move": propose_move,
    "propose_section_edit": propose_section_edit,
    "propose_section_insert": propose_section_insert,
    "propose_section_delete": propose_section_delete,
    "remember": remember,
    "forget": forget,
    "recall": recall,
}


# ---------------------------------------------------------------------------
# Registry + dispatcher
# ---------------------------------------------------------------------------

_registry_cache: dict | None = None


def _registry() -> dict:
    """name -> {"def": <ollama tool schema>, "fn": <sync callable(vault_id, **kw)>}."""
    global _registry_cache
    if _registry_cache is None:
        from src import vault_analysis as va
        reg = {}
        for td in va.ANALYSIS_TOOL_DEFINITIONS:
            reg[td["function"]["name"]] = {"def": td, "fn": getattr(va, td["function"]["name"])}
        for td in GENERIC_TOOL_DEFINITIONS:
            name = td["function"]["name"]
            reg[name] = {"def": td, "fn": _GENERIC_FNS[name]}
        _registry_cache = reg
    return _registry_cache


def build_capability_map() -> dict:
    """The agent_registry-facing map: name -> {"def", "execute"} where execute
    follows the background_agents.ExecuteTool contract."""
    return {name: {"def": spec["def"], "execute": execute_capability}
            for name, spec in _registry().items()}


async def execute_capability(name: str, args: dict, vault_id: str,
                             status_callback=None) -> str:
    """Schema-validated dispatch of one capability call (sync work off-loop)."""
    spec = _registry().get(name)
    if spec is None:
        return f"Unknown capability: {name}"
    if status_callback is not None:
        try:
            await status_callback(f"Running {name}…")
        except Exception:
            pass
    kwargs, errors = _validate_args(spec["def"], args or {})
    if errors:
        return f"{name}: " + "; ".join(errors)
    note = ""
    if name in _EXISTING_PAGE_CAPS and kwargs.get("doc_id"):
        kwargs["doc_id"], note = await asyncio.to_thread(
            resolve_existing_doc_id, vault_id, kwargs["doc_id"])
    try:
        # Most capabilities are sync (DB / filesystem) and belong off the loop.
        # A few are natively async - the ledger writers await a git commit - and
        # must be awaited directly rather than handed to a worker thread.
        if asyncio.iscoroutinefunction(spec["fn"]):
            result = await spec["fn"](vault_id, **kwargs)
        else:
            result = await asyncio.to_thread(spec["fn"], vault_id, **kwargs)
    except Exception as e:
        logger.exception("capability %s failed", name)
        return f"{name}: error - {e}"
    return note + (result if isinstance(result, str) else _format_rows(name, result))
