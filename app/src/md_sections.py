# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Canonical markdown BODY-STRUCTURE primitives: headings, sections, blocks.

This module is THE home for "where does section X start and end, and how do I
splice it" - the same way WikiDoc's @staticmethod block (wikidoc.py) is THE home
for document I/O. Before it existed the answer was implemented three times, in
three modules, with three regexes, and one of them had silently forgotten to
skip code fences. Anything that needs to find or rewrite a heading section
belongs here; adding a fourth local `^#{1,6}` regex somewhere else is the bug
this module exists to prevent.

Everything here is PURE: str in, str/list out. No filesystem, no database, no
config import, no vault concept. That is deliberate - it is what lets chat.py,
agent_capabilities.py, edit_assist.py and markdown_extensions.py all depend on
it without dragging each other's machinery along. The raw grammar it matches
against (headings, fences, math delimiters) comes from md_syntax, which sits one
level below this module and is equally pure.

Two addressing schemes, matching the two the wiki already exposes to users:
- SECTIONS - `parse_sections` returns character offsets, `lookup_section`
  resolves a heading name (or outline index) to one. Used by chat's section
  tools, the agent `propose_section_*` capabilities, and outline rendering.
- BLOCK REFS - `extract_block_ref` handles Obsidian's `^blockid` trailing
  marker. Used by `![[Page#^id]]` transclusion.

Code fences, YAML frontmatter and `$$`/`\\[` LaTeX blocks are all skipped when
locating headings, so a `## Heading` inside a ```python block is never mistaken
for document structure.
"""

import re

# Grammar comes from md_syntax rather than being re-derived here - see the module
# docstring on why a local copy is exactly the failure mode this module prevents.
from src.md_syntax import (
    MATH_BLOCK_DOLLAR_LINE_RE,
    MD_HEADER_LINE_RE,
    MD_HEADER_RE,
    fence_info,
)

_MD_HEADER_RE = re.compile(MD_HEADER_RE)

# Aliases for the level-0 "content before the first heading" pseudo-section.
_TOP_ALIASES = {"(content before first heading)", "(top)"}


def fence_line_indices(lines: list[str]) -> set[int]:
    """Indices of lines belonging to a CONFIRMED fenced code block.

    Two rules, both chosen to match what this wiki's renderer actually does
    (python-markdown's `fenced_code`, verified empirically - not inherited from
    a spec, because reinterpreting markdown after the fact would change how
    already-written documents parse):

    1. A fence closes only on the SAME fence character at the SAME length.
       A longer closer does NOT close it. (CommonMark says a longer closer
       should close - python-markdown disagrees, and the renderer wins. This
       also keeps a ```` inside a ``` block from ending it early, which is the
       nesting case that matters here.)
    2. An opener with no matching closer is NOT A FENCE. Its line is ordinary
       text and scanning continues. python-markdown emits no code block at all
       for an unterminated fence, so the rest of the document keeps rendering
       as markdown - a single-pass state machine instead swallows everything
       after it, silently hiding every later heading.

    Rule 2 is why this is two passes: you cannot know an opener was real until
    you find its closer.
    """
    inside: set[int] = set()
    n = len(lines)
    i = 0
    while i < n:
        fc, fchar = fence_info(lines[i])
        if fc < 3:
            i += 1
            continue
        # ``` foo ``` on one line is an inline code span, not a fence opener.
        remainder = lines[i][fc:]
        if fchar == '`' and ('`' * fc) in remainder:
            i += 1
            continue
        close = None
        for j in range(i + 1, n):
            fc2, fchar2 = fence_info(lines[j])
            if fc2 >= 3 and fchar2 == fchar and fc2 == fc:
                close = j
                break
        if close is None:
            i += 1              # unterminated - treat the opener as plain text
        else:
            inside.update(range(i, close + 1))
            i = close + 1
    return inside


# A block-comment delimiter is `%%` alone on a line. Trailing `\r` counts as
# blank: the renderer only ever sees text already normalized by python-markdown's
# normalize_whitespace, but the chunker reads raw file bytes and a good number of
# vault documents are CRLF. Anchoring at column 0 also means an indented
# (4-space) code block's `%%` is never mistaken for a delimiter.
_COMMENT_MARKER_RE = re.compile(r'^%%[ \t\r]*$')


def comment_line_indices(lines: list[str]) -> set[int]:
    """Indices of lines inside an Obsidian `%%` BLOCK comment, markers included.

    Deliberately the same two-pass shape - and the same two rules - as
    `fence_line_indices`, because `%%` and a code fence are the same parsing
    problem: a paired whole-line delimiter you cannot resolve until you have
    looked ahead for the closer.

    1. A `%%` inside a confirmed fenced code block is EXAMPLE TEXT, not a
       delimiter, so a page documenting comment syntax still shows it.
    2. An opener with no matching closer is NOT A COMMENT. Its line is ordinary
       text and scanning continues.

    Rule 2 is the interesting one, and it is a judgement call rather than a spec:
    the alternative (swallow to end-of-document, as a single-pass toggle does) is
    defensible as a safety net for someone whose comment was meant to hide
    something. It loses on feedback. There is no syntax checking in markdown, so
    the rendered page IS the only signal an author gets - and if the renderer and
    the index agree, that page honestly reports what the whole system thinks the
    document says, which the author can then correct in one edit. Swallowing
    silently indexes nothing after a typo'd marker and shows nothing either, so
    the mistake has no symptom to notice. Same conclusion `fence_line_indices`
    reached above for an unterminated fence.

    The INLINE form (`text %%note%% text`) is not handled here - it never spans
    lines, so the renderer's inline pattern and md_syntax.strip_comments
    both cover it with a plain non-greedy regex.
    """
    fenced = fence_line_indices(lines)
    inside: set[int] = set()
    n = len(lines)
    i = 0
    while i < n:
        if i in fenced or not _COMMENT_MARKER_RE.match(lines[i]):
            i += 1
            continue
        close = None
        for j in range(i + 1, n):
            if j not in fenced and _COMMENT_MARKER_RE.match(lines[j]):
                close = j
                break
        if close is None:
            i += 1              # unterminated - treat the opener as plain text
        else:
            inside.update(range(i, close + 1))
            i = close + 1
    return inside


def strip_comment_blocks(body: str) -> str:
    """Remove whole-line `%%` ... `%%` comment blocks from `body`.

    Lines are DELETED rather than blanked, so a comment behaves as though it was
    never typed: blank lines the author put AROUND the block still separate the
    surrounding paragraphs, and a comment tucked between two list items does not
    split the list in half.

    Shared by the renderer (ObsidianCommentExtension's preprocessor) and the RAG
    chunker so the page and the index cannot disagree about what is a comment -
    see `comment_line_indices` on why they must not.
    """
    lines = body.split("\n")
    skip = comment_line_indices(lines)
    if not skip:
        return body
    return "\n".join(line for n, line in enumerate(lines) if n not in skip)


_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])[ \t]")
_DEFINITION_RE = re.compile(r"^:[ \t]")
_HTML_OPEN_RE = re.compile(r"^<([A-Za-z][A-Za-z0-9-]*)(?=[\s>/])|^<!--")
# python-markdown's block-level elements: only these open a raw HTML block.
_HTML_BLOCK_TAGS = frozenset("""
    address article aside blockquote body canvas center colgroup dd details div dl
    dt fieldset figcaption figure footer form group h1 h2 h3 h4 h5 h6 header hgroup
    hr html iframe legend li main map math menu nav noscript object ol option output
    p pre progress script section style summary table tbody td textarea tfoot th
    thead tr ul video
""".split())


def _region_close(lines: list[str], i: int) -> int | None:
    """Last line of the `$$`/`\\[` math block or multi-line raw HTML block that
    line `i` opens, or None: not an opener, or one never closed (which is then
    not a block, as with fence_line_indices)."""
    line = lines[i]
    if re.match(MATH_BLOCK_DOLLAR_LINE_RE, line):
        closes = lambda s: re.match(MATH_BLOCK_DOLLAR_LINE_RE, s)   # noqa: E731
    elif line.strip() == "\\[":
        closes = lambda s: s.strip() == "\\]"   # noqa: E731
    else:
        m = _HTML_OPEN_RE.match(line)
        if not m or (m.group(1) and m.group(1).lower() not in _HTML_BLOCK_TAGS):
            return None
        end = "-->" if m.group(1) is None else f"</{m.group(1).lower()}"
        if end in line[m.end():].lower():
            return None
        closes = lambda s: end in s.lower()   # noqa: E731
    return next((k for k in range(i + 1, len(lines)) if closes(lines[k])), None)


def block_start_lines(document: str) -> list[int]:
    """0-based indices of the lines where a block starts that an HTML block may
    precede, with a blank line between, without changing how the page parses.

    A candidate follows a blank line and lies outside the frontmatter, a code
    fence, a `%%` comment, a `$$`/`\\[` math block and a multi-line raw HTML
    block (their opening line still counts). Excluded, because an element there
    would split what the renderer reads as one thing: an indented line (list
    continuation, indented code), a list item while a list is open, a `>` line
    while a quote is open, and a `: definition` or the next term of an open
    definition list. Checked against every page of a vault by
    app/.test/test_source_lines.py.

    The editor's side pane tags the preview's blocks with their source lines at
    these points (markdown_extensions.mark_source_lines)."""
    lines = document.split("\n")
    start = 0
    if lines and lines[0].rstrip() == "---":
        close = next((j for j in range(1, len(lines)) if lines[j].rstrip() == "---"), None)
        if close is not None:
            start = close + 1
    fenced = fence_line_indices(lines)
    commented = comment_line_indices(lines)

    out: list[int] = []
    prev_blank = True
    list_open = quote_open = dl_open = False
    region_end = -1       # last line of the math / raw HTML block we are inside
    for i in range(start, len(lines)):
        line = lines[i]
        # Inside a multi-line region: nothing starts here, and its blank lines
        # separate nothing.
        if ((i in fenced and i - 1 in fenced) or (i in commented and i - 1 in commented)
                or i <= region_end):
            prev_blank = False
            continue
        if not line.strip():
            prev_blank = True
            continue
        at_start, prev_blank = prev_blank, False

        # List and quote state follow every line, since a list can open with
        # no blank line before it; only a plain line after a blank closes them.
        if line[0] in " \t":
            eligible = False
        elif _LIST_ITEM_RE.match(line):
            eligible = at_start and not list_open
            list_open, quote_open, dl_open = True, False, False
        elif line.startswith(">"):
            eligible = at_start and not quote_open
            quote_open, list_open, dl_open = True, False, False
        elif _DEFINITION_RE.match(line):
            eligible = False        # a `: definition` belongs to the block before it
            dl_open = True
        else:
            # A term (a line over a `: definition`) continues an open
            # definition list across the blank line before it.
            term = i + 1 < len(lines) and bool(_DEFINITION_RE.match(lines[i + 1]))
            eligible = at_start and not (dl_open and term)
            if at_start:
                list_open = quote_open = False
                dl_open = dl_open and term
        if eligible:
            out.append(i)
        # Regions open mid-paragraph too (`\[` straight after a line of text).
        if i not in fenced and i not in commented:
            close = _region_close(lines, i)
            if close is not None:
                region_end = close
    return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def parse_sections(document: str) -> list[dict]:
    """Parse markdown into sections delimited by headings.

    Returns an ordered list of section dicts with keys:
        heading, heading_text, level, content_start, content_end, index

    `content_start` is the offset just AFTER the heading line; use
    `section_start` if you need the offset of the heading itself. A section
    ends at the next heading of equal-or-higher level (i.e. `## A` contains any
    `### B` beneath it), or at end of document.

    Content before the first heading - if any - is returned as a synthetic
    level-0 section named `(top)`, so every byte of the body is addressable.
    """
    sections: list[dict] = []
    lines = document.split('\n')

    in_latex_block = False

    # Skip YAML frontmatter
    content_start_offset = 0  # where content begins (after frontmatter)

    if document.startswith('---\n'):
        close = document.find('\n---', 4)
        if close != -1:
            # Frontmatter ends after the closing --- and its newline
            fm_end = close + 4  # len('\n---')
            if fm_end < len(document) and document[fm_end] == '\n':
                fm_end += 1
            content_start_offset = fm_end

    # Build line start offsets
    line_starts: list[int] = []
    offset = 0
    for line in lines:
        line_starts.append(offset)
        offset += len(line) + 1  # +1 for newline

    # Find all headers (respecting fences and LaTeX)
    headers: list[dict] = []  # {line_idx, offset, level, heading, heading_text}
    fenced = fence_line_indices(lines)

    for i, line in enumerate(lines):
        char_offset = line_starts[i]

        # Skip lines inside frontmatter
        if char_offset < content_start_offset:
            continue

        # Inside a confirmed fenced code block - see fence_line_indices.
        if i in fenced:
            continue

        # LaTeX block tracking
        stripped = line.rstrip()
        if re.match(MATH_BLOCK_DOLLAR_LINE_RE, line):
            in_latex_block = not in_latex_block
            continue
        if stripped == '\\[' and not in_latex_block:
            in_latex_block = True
            continue
        if stripped == '\\]' and in_latex_block:
            in_latex_block = False
            continue

        if in_latex_block:
            continue

        # Header detection
        m = _MD_HEADER_RE.match(line)
        if m:
            level = len(m.group("hashes"))
            heading_text = m.group("text").strip()
            # Strip trailing # marks
            trailing = re.search(r'\s+#+\s*$', heading_text)
            if trailing:
                heading_text = heading_text[:trailing.start()].strip()

            headers.append({
                'line_idx': i,
                'offset': char_offset,
                'level': level,
                'heading': line.rstrip(),
                'heading_text': heading_text,
            })

    # Build sections from headers
    section_idx = 0

    # Content before first header (if any)
    first_header_offset = headers[0]['offset'] if headers else len(document)
    if first_header_offset > content_start_offset:
        sections.append({
            'heading': '(top)',
            'heading_text': '(top)',
            'level': 0,
            'content_start': content_start_offset,
            'content_end': first_header_offset,
            'index': section_idx,
        })
        section_idx += 1

    for hi, hdr in enumerate(headers):
        # Content starts after the heading line + newline
        heading_line_end = hdr['offset'] + len(hdr['heading']) + 1  # +1 newline
        if heading_line_end > len(document):
            heading_line_end = len(document)

        # Content ends at the next heading of equal or higher (lower number)
        # level, or EOF
        content_end = len(document)
        for nhi in range(hi + 1, len(headers)):
            if headers[nhi]['level'] <= hdr['level']:
                content_end = headers[nhi]['offset']
                break

        sections.append({
            'heading': hdr['heading'],
            'heading_text': hdr['heading_text'],
            'level': hdr['level'],
            'content_start': heading_line_end,
            'content_end': content_end,
            'index': section_idx,
        })
        section_idx += 1

    return sections


def lookup_section(sections: list[dict], heading: str,
                   index: int | None = None) -> dict | None:
    """Find a section by heading text or index. Returns a section dict or None.

    Resolution order: exact heading_text -> case-insensitive -> disambiguate
    duplicates by `index` -> bare `index` lookup. Leading/trailing `#` marks in
    `heading` are tolerated, as are the `(top)` aliases for the level-0 section.
    """
    if not sections:
        return None

    # Strip leading/trailing # marks from heading input
    stripped = re.sub(r'^#+\s*', '', heading or '').strip()
    stripped = re.sub(r'\s+#+\s*$', '', stripped).strip()

    # Match aliases for the level-0 "content before first heading" section
    if stripped.lower() in {a.lower() for a in _TOP_ALIASES}:
        for s in sections:
            if s['level'] == 0:
                return s

    # Try exact match on heading_text
    matches = [s for s in sections if s['heading_text'] == stripped]
    if len(matches) == 1:
        return matches[0]

    # Try case-insensitive match
    if not matches:
        lower = stripped.lower()
        matches = [s for s in sections if s['heading_text'].lower() == lower]
        if len(matches) == 1:
            return matches[0]

    # Disambiguate by index
    if len(matches) > 1 and index is not None:
        for s in matches:
            if s['index'] == index:
                return s

    # Direct index lookup as fallback
    if index is not None:
        for s in sections:
            if s['index'] == index:
                return s

    return None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def build_outline(sections: list[dict]) -> str:
    """Indented `[index] heading` outline - the form the chat/agent tools show
    a model so it can address a section by name or number."""
    if not sections:
        return ""
    lines = []
    for s in sections:
        indent = "  " * max(0, s['level'] - 1)
        if s['level'] == 0:
            lines.append(f"[{s['index']}] (content before first heading)")
        else:
            lines.append(f"[{s['index']}] {indent}{s['heading']}")
    return "\n".join(lines)


def describe_sections(sections: list[dict]) -> str:
    """One-line `[0] # Title, [1] ## Overview` summary, for the "section not
    found" message. A small model recovers from a listed alternative far more
    reliably than from a bare error, so every miss should return this."""
    return ", ".join(f"[{s['index']}] {s['heading']}" for s in sections)


# ---------------------------------------------------------------------------
# Splicing
#
# All of these take a section dict from parse_sections() against the SAME
# document string, and return a new document. Offsets are invalidated by any
# edit, so re-parse between successive splices.
#
# Every splice joins its fragments through `_join`, which normalizes the SEAM to
# exactly one blank line. Without it each operation left a scar: insert produced
# two blank lines before the new heading and none after it, delete left the next
# heading jammed against the previous paragraph, and replace dropped the blank
# line under the heading it preserved. Markdown still rendered, but the source
# degraded a little on every agent edit - which is the whole thing these tools
# exist not to do.
# ---------------------------------------------------------------------------

def _join(before: str, after: str) -> str:
    """Concatenate two document fragments with exactly one blank line between.

    An empty side is returned as-is, so joining at the very start or end of a
    document never introduces leading/trailing blank lines.
    """
    if not before.strip():
        return after.lstrip("\n")
    if not after.strip():
        return before
    return before.rstrip("\n") + "\n\n" + after.lstrip("\n")


def _end_document(text: str) -> str:
    """Documents end with exactly one newline (and an empty one stays empty)."""
    return text.rstrip("\n") + "\n" if text.strip() else ""

def section_start(document: str, section: dict) -> int:
    """Offset of the section's HEADING line (vs. `content_start`, which is the
    offset just after it). The level-0 `(top)` section has no heading, so its
    start is its content_start."""
    if section['level'] == 0:
        return section['content_start']
    # The heading line plus its newline precede content_start.
    return section['content_start'] - (len(section['heading']) + 1)


def nest_headings(text: str, parent_level: int) -> str:
    """`text` with its headings pushed down so the shallowest sits at
    `parent_level + 1`, relative depths kept (capped at 6) - for placing a
    document under a heading of `parent_level` without its own headings
    reading as siblings of that one."""
    heads = [s for s in parse_sections(text) if s['level'] > 0]
    if not heads:
        return text
    shift = parent_level + 1 - min(s['level'] for s in heads)
    if shift <= 0:
        return text
    out = text
    for s in reversed(heads):       # back to front: earlier offsets stay valid
        at = text.rfind('\n', 0, s['content_start'] - 1) + 1
        out = out[:at] + '#' * min(6, s['level'] + shift) + out[at + s['level']:]
    return out


def section_at(document: str, offset: int) -> dict | None:
    """The innermost section containing `offset`, its heading line included - a
    caret on `## Overview` is in the Overview section, and one inside a `###`
    under it is in that subsection. Text above the first heading is the `(top)`
    section. None when `offset` falls in the frontmatter."""
    best = None
    n = len(document)
    for s in parse_sections(document):
        start, end = section_start(document, s), s['content_end']
        if start <= offset < end or (offset == end == n and start <= offset):
            if best is None or s['level'] > best['level']:
                best = s
    return best


def section_body(document: str, section: dict) -> str:
    """The section's content, excluding its heading line."""
    return document[section['content_start']:section['content_end']]


def section_slice(document: str, section: dict) -> str:
    """The whole section INCLUDING its heading line."""
    return document[section_start(document, section):section['content_end']]


def replace_section(document: str, section: dict, new_body: str) -> str:
    """Replace a section's body, preserving its heading line.

    The body is re-seated with one blank line under the heading and one before
    whatever follows, so a caller may pass bare text without worrying about
    surrounding whitespace. An empty body leaves the heading in place.
    """
    head = document[:section['content_start']]     # ends with the heading line
    tail = document[section['content_end']:]
    return _end_document(_join(_join(head, new_body.strip()), tail))


def replace_text_once(document: str, find: str, replace: str) -> tuple[str, str]:
    """(new_document, error). Replace ONE exact occurrence of `find`.

    The small-edit primitive: the model emits only the passage that changes, so an
    edit to a large section is not bounded by the reply length. Exactly-once is
    required so an ambiguous `find` never edits the wrong place.
    """
    if not find:
        return document, "`find` is empty; give the exact text to replace."
    count = document.count(find)
    if count == 0:
        return document, ("the `find` text was not found. It must match the document "
                          "exactly, including whitespace and punctuation; read the "
                          "passage again and copy it.")
    if count > 1:
        return document, (f"the `find` text occurs {count} times; include more "
                          "surrounding text so it matches exactly once.")
    return document.replace(find, replace, 1), ""


def delete_section(document: str, section: dict) -> str:
    """Remove a section entirely - heading line and body.

    The gap closes to a single blank line, so the following heading keeps its
    separation from the preceding paragraph.
    """
    head = document[:section_start(document, section)]
    tail = document[section['content_end']:]
    return _end_document(_join(head, tail))


def replace_whole_section(document: str, section: dict, text: str) -> str:
    """Replace a section entirely - heading line and body - with `text`, seamed
    by one blank line on each side (see _join)."""
    head = document[:section_start(document, section)]
    tail = document[section['content_end']:]
    return _end_document(_join(_join(head, text.strip()), tail))


def append_text(document: str, text: str) -> str:
    """`text` added at the end of `document`, one blank line between them."""
    return _end_document(_join(document, text.strip()))


def insert_section(document: str, heading: str, body: str, *,
                   reference: dict | None = None,
                   position: str = "after") -> str:
    """Insert a new `heading` + `body` section.

    `reference` is a section dict from the same document; `position` is
    "before" or "after" it. With no reference the section is appended at EOF.
    A bare `heading` (no leading `#`) is promoted to `##`.

    The new section is separated from its neighbours by exactly one blank line
    on each side, wherever it lands.
    """
    if not heading.startswith('#'):
        heading = f"## {heading}"

    block = _join(heading, body.strip())

    if reference is None:
        insert_pos = len(document)
    elif position == "before":
        insert_pos = section_start(document, reference)
    else:
        insert_pos = reference['content_end']

    head, tail = document[:insert_pos], document[insert_pos:]
    return _end_document(_join(_join(head, block), tail))


# ---------------------------------------------------------------------------
# Block references (`^blockid`)
# ---------------------------------------------------------------------------

def iter_unfenced_lines(body: str):
    """Yield `(line_no, line)` for lines NOT inside a code fence.

    Line-oriented counterpart to parse_sections' fence tracking, for callers
    that walk raw lines rather than character offsets.
    """
    lines = body.split("\n")
    fenced = fence_line_indices(lines)
    for n, line in enumerate(lines):
        if n not in fenced:
            yield n, line


# A trailing ` ^blockid` marker: Obsidian's block-reference ids.
_BLOCK_ID_RE = re.compile(r"\s\^([A-Za-z0-9-]+)\s*$")


def block_ids(body: str) -> list[str]:
    """The `^blockid` markers in `body` (outside fences), in order, without `^`."""
    return [m.group(1) for _, line in iter_unfenced_lines(body)
            if (m := _BLOCK_ID_RE.search(line))]


def extract_block_ref(body: str, block_id: str) -> str | None:
    """Slice out the block ending with a trailing `` ^block_id`` marker.

    A block is the run of contiguous non-blank lines ending at the marker; the
    marker itself is stripped from the returned text. A heading is its own
    block, so the walk-back never absorbs the heading above. Returns None if
    the marker is absent.
    """
    marker = re.compile(r"\s*\^" + re.escape(block_id) + r"\s*$")
    heading_re = re.compile(MD_HEADER_LINE_RE)
    lines = body.split("\n")
    for n, line in iter_unfenced_lines(body):
        if marker.search(line):
            start = n
            while (
                start > 0
                and lines[start - 1].strip()
                and not heading_re.match(lines[start - 1])
            ):
                start -= 1
            block = lines[start:n + 1]
            block[-1] = marker.sub("", block[-1])
            return "\n".join(block).rstrip()
    return None
