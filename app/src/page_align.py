# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Recover source page boundaries for markdown that was not read off its pages.

An arXiv paper converts from the author's LaTeX, so its markdown has no idea where
the PDF's pages break. This aligns the markdown's prose against the PDF's per-page
text layer and inserts a source page marker (md_syntax.source_page_marker) where
each page's text begins - the same markers the page-by-page OCR path writes.

Both sides are reduced to a stream of ASCII letters (NFKD, lowercased, [a-z]
only). That erases what differs between a LaTeX-typeset PDF and pandoc's markdown
- word spacing (pdfTeX can drop it), end-of-line hyphenation, ligatures,
punctuation, digits (page, line and citation numbers) - and keeps the words both
agree on. Math is dropped from the markdown first; in the PDF it is glyph soup
that simply fails to match.

A page is located by probing: short letter windows across the page are searched
for in the markdown after the previous page's position, and the longest chain of
hits advancing through both texts is the page's body text; the page starts where
that chain does. Floats (figures, tables, their captions) are kept out of the
markdown stream: LaTeX typesets them wherever they fit, often pages away from
where the source defines them, so matching them would pull a page's start to the
wrong place. A page with no body text of its own is placed by a caption on it.

A marker goes before the first markdown block that starts at or after the page
start, so a paragraph that runs across a page break stays with the page it began
on. Floats, and blocks that cannot take a marker without changing how the page
renders (list items, indented continuations), pass it to the next block. A page that cannot be
located gets no marker.

Pure: str in, str out.
"""

import re
import unicodedata

from src.md_sections import fence_line_indices
from src.md_syntax import (
    MATH_BLOCK_BRACKET_RE,
    MATH_BLOCK_DOLLAR_RE,
    MATH_INLINE_DOUBLEDOLLAR_RE,
    MATH_SPAN_PATTERNS,
    SOURCE_PAGE_MARKER_RE,
    source_page_marker,
)

PROBE_LEN = 30          # letters per probe; ~6 words, rarely repeated in a paper
PROBE_STEP = 20         # letters between probe starts
MAX_SKIP = 400          # markdown-only letters allowed between two chained probes
MIN_RUN = 3             # probes in the shortest chain that locates a page

_DISPLAY = (MATH_BLOCK_DOLLAR_RE, MATH_BLOCK_BRACKET_RE, MATH_INLINE_DOUBLEDOLLAR_RE)
_NOT_PROSE = re.compile(
    r"!\[[^\]]*\]\([^)]*\)"         # image
    r"|\]\([^)]*\)"                 # link target (the label stays)
    r"|\[\^[^\]]*\]"                # footnote reference
    r"|<[^>]*>"                     # html tag / comment
)
_NO_MARKER_BEFORE = re.compile(r"^(?:[ \t]|(?:[-*+]|\d{1,9}[.)])[ \t])")
# Table rows, table captions (pandoc's `: caption`), raw HTML tables.
_TABLE_START = re.compile(r"^(?:\||\+[-=]|: |<table\b)", re.I)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def letters(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).lower()
    return re.sub(r"[^a-z]+", "", text)


def _prose_letters(markdown: str) -> str:
    for pat, flags in MATH_SPAN_PATTERNS:
        markdown = re.sub(pat, " ", markdown, flags=flags | re.S if pat in _DISPLAY else flags)
    return letters(_NOT_PROSE.sub(" ", markdown))


def blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(first, last) line index of every block: a run of non-blank lines, with a
    fenced code block kept whole across its blank lines."""
    fenced = fence_line_indices(lines)
    out, i, n = [], 0, len(lines)
    while i < n:
        if not lines[i].strip() and i not in fenced:
            i += 1
            continue
        j = i
        while j + 1 < n and (lines[j + 1].strip() or j + 1 in fenced):
            j += 1
        out.append((i, j))
        i = j + 1
    return out


def float_blocks(lines: list[str], spans: list[tuple[int, int]]) -> set[int]:
    """Indices of blocks that are floats in the PDF: tables and their captions,
    images, and the caption paragraph pandoc writes right after an image. LaTeX
    typesets these wherever they fit, often pages after the text around their
    definition, so their position in the markdown says nothing about the page."""
    out = set()
    for b, (first, last) in enumerate(spans):
        text = "\n".join(lines[first:last + 1])
        if _TABLE_START.match(lines[first]) or _IMAGE.search(text):
            out.add(b)
        elif b - 1 in out and _IMAGE.search("\n".join(lines[spans[b - 1][0]:spans[b - 1][1] + 1])):
            out.add(b)
    return out


def locate_page(stream: str, page: str, cursor: int) -> int | None:
    """Offset in `stream` (>= cursor) where `page`'s body text begins, or None."""
    hits = []                                   # (page offset, stream offset)
    for off in range(0, len(page) - PROBE_LEN + 1, PROBE_STEP):
        at = stream.find(page[off:off + PROBE_LEN], cursor)
        if at >= 0:
            hits.append((off, at))
    # The body text is the longest chain of hits advancing through both texts,
    # never jumping further ahead in the markdown than MAX_SKIP letters beyond
    # the page gap (room for a float or footnote the source placed in between).
    # A float's caption forms a short chain of its own, wherever it was defined.
    best = [1] * len(hits)
    back = [-1] * len(hits)
    for i, (oi, ai) in enumerate(hits):
        for j in range(i):
            oj, aj = hits[j]
            if aj < ai <= aj + (oi - oj) + MAX_SKIP and best[j] + 1 > best[i]:
                best[i], back[i] = best[j] + 1, j
    if not hits or max(best) < MIN_RUN:
        return None
    i = best.index(max(best))
    while back[i] >= 0:
        i = back[i]
    off, at = hits[i]
    # Probes start every PROBE_STEP letters; walk back to where the texts part.
    while off > 0 and at > cursor and page[off - 1] == stream[at - 1]:
        off, at = off - 1, at - 1
    return at


def mark_source_pages(body: str, page_texts: list[str]) -> tuple[str, dict]:
    """`body` with a marker before the first block of each located page. Page 1's
    marker always opens the body. Returns (body, stats)."""
    lines = body.split("\n")
    spans = blocks(lines)
    if not spans or not page_texts:
        return body, {"pages": len(page_texts), "pages_marked": 0}

    def text_of(b):
        return "\n".join(lines[spans[b][0]:spans[b][1] + 1])

    floats = float_blocks(lines, spans)
    starts, stream = [], ""
    for b in range(len(spans)):
        starts.append(len(stream))
        if b not in floats:
            stream += _prose_letters(text_of(b))
    eligible = [b not in floats and not _NO_MARKER_BEFORE.match(lines[first])
                for b, (first, _last) in enumerate(spans)]

    page_line = {1: spans[0][0]}                # page -> line its marker precedes
    cursor, missed = 0, []
    for n, text in enumerate(page_texts[1:], start=2):
        pos = locate_page(stream, letters(text), cursor)
        b = None
        if pos is not None:
            b = next((i for i, s in enumerate(starts) if s >= pos and eligible[i]), None)
        if pos is None or b is None:
            missed.append(n)
            continue
        cursor = pos
        page_line[n] = spans[b][0]

    # A page with no body text of its own (all figures or tables) is found by a
    # caption on it, between its neighbors' markers; the marker goes before the
    # float, or before the image a figure caption belongs to.
    for n in list(missed):
        lo = max(line for p, line in page_line.items() if p < n)
        hi = min((line for p, line in page_line.items() if p > n), default=len(lines))
        page = letters(page_texts[n - 1])
        for b in sorted(floats):
            probe = _prose_letters(text_of(b))[:PROBE_LEN]
            if not (lo <= spans[b][0] <= hi and len(probe) == PROBE_LEN and probe in page):
                continue
            if b - 1 in floats and _IMAGE.search(text_of(b - 1)) and spans[b - 1][0] >= lo:
                b -= 1
            page_line[n] = spans[b][0]
            missed.remove(n)
            break

    at_line: dict[int, list[int]] = {}
    for p, line in sorted(page_line.items()):
        at_line.setdefault(line, []).append(p)
    out = []
    for i, line in enumerate(lines):
        for p in at_line.get(i, ()):
            if out and out[-1].strip():
                out.append("")
            out += [source_page_marker(p), ""]
        out.append(line)
    stats: dict = {"pages": len(page_texts), "pages_marked": len(page_line)}
    if missed:
        stats["pages_unlocated"] = missed
    return "\n".join(out), stats


def caption_page(caption: str, page_letters: list[str]) -> int | None:
    """1-based page whose text holds `caption`, or None. For figures, whose place
    in the markdown is where the source defined them, not where they print."""
    probe = _prose_letters(caption)[:PROBE_LEN]
    if len(probe) < PROBE_LEN:
        return None
    return next((n for n, t in enumerate(page_letters, start=1) if probe in t), None)


def page_before(markdown: str, offset: int) -> int | None:
    """Page of the last source page marker before `offset`, or None."""
    last = None
    for m in re.finditer(SOURCE_PAGE_MARKER_RE, markdown[:offset], re.MULTILINE):
        last = int(m.group(1))
    return last
