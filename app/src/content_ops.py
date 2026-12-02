# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Document content-management operations that span filesystem + git + the link
graph -- i.e. the things that make "a document" more than a single file.

Currently: move / rename. A move on disk is cheap, but a document also owns RAG
records (chunks, embeddings, edges) and is the target of other documents'
``[[wikilinks]]``. This module handles the parts that must originate *inside*
tzara when its own UI moves a document:

  1. rewrite the inbound ``[[...]]`` text in referring files, and
  2. perform the filesystem rename (+ a git move commit).

It deliberately does NOT touch the RAG database. Mirroring save_document /
delete_document in main.py, the database is reconciled by the file watcher: the
os.rename fires ``on_moved`` -> ``move_document_task`` -> ``reconcile_rename``
(in-place re-key, no re-embed), and each rewritten referrer fires ``on_modified``
-> reindex (rebuilding its edges). Keeping a single DB writer (the worker) avoids
a race between the web process and the task worker.

The watcher path (external moves, e.g. Obsidian) skips step 1 on purpose --
external tools rewrite their own links.
"""

import asyncio
import errno
import logging
import os
import posixpath
import re
import time
from contextvars import ContextVar
from urllib.parse import quote, unquote

from config import (DEFAULT_VAULT, USE_GIT_VERSIONING,
                    vault_abs_root, vault_root)
from src import md_syntax
from src.chunker import _key_segments, resolve_linkpath, shortest_linkpath, wikilink_key
from src.rag_indexer import _get_pg_connection

logger = logging.getLogger("content_ops")

# The vault a content op is acting on. Set by each public op (move/delete/batch) and
# read by the path helpers below. A ContextVar (not a thread-local) because these ops
# are async coroutines -- it is isolated per asyncio task, so concurrent ops in
# different vaults never clobber each other's active vault.
_active_vault: ContextVar[str] = ContextVar("content_ops_vault", default=DEFAULT_VAULT)


def _git_tracker():
    """Per-vault git tracker for the active vault (ensures the separated repo exists)."""
    from src.docversioning import MarkdownGitVersioning
    from src import vault_registry
    v = _active_vault.get()
    vault_registry.init_vault_repo(v)
    return MarkdownGitVersioning(vault_root(v))

# A wikilink or doc-embed: optional leading '!' (embed), then [[ ... ]]. The inner
# group may carry a |display alias and/or a #anchor; we split those out so only the
# target portion is rewritten.
_LINK_RE = re.compile(r"(!?)\[\[([^\]]+)\]\]")


def iter_wikilinks(text: str):
    """Yield one entry per ``[[wikilink]]`` / ``![[embed]]`` in ``text``.

    Each entry is ``(match, target, anchor, alias, is_embed)`` with the same
    decomposition ``_rewrite_text`` performs -- the ``|alias`` and ``#anchor``
    split out, leaving the bare target. ``match`` is the re.Match, so callers can
    use ``.start()``/``.group(0)`` to locate or replace the link in place.

    Exists so link-inspecting code (agent capabilities' add/remove-wikilink)
    shares this module's canonical _LINK_RE instead of growing another one.
    """
    for m in _LINK_RE.finditer(text):
        bang, inner = m.group(1), m.group(2)
        target_part, _, alias = inner.partition("|")
        target, _, anchor = target_part.partition("#")
        yield m, target.strip(), anchor.strip(), alias.strip(), bang == "!"


def link_targets_doc(link_target: str, doc_id: str) -> bool:
    """Whether the wikilink target text points at ``doc_id``.

    Applies resolve_linkpath's matching rule without needing a vault index: a
    leading '/' anchors the match at the vault root (full path equality),
    otherwise the link's segments must be a SUFFIX of the document's. Folding is
    per-segment via chunker._key_segments, so '[[Ceres]]', '[[/World Map/Ceres]]'
    and '[[world_map/ceres]]' all match 'World Map/Ceres.md' while
    '[[Ceres Station]]' does not.

    Unlike resolve_linkpath this cannot break a tie between two same-basename
    documents -- with no candidate pool there is nothing to rank. It answers
    "could this link mean that document", which is the right question for
    idempotency ("don't add a link that may already be here") and for removing a
    link the caller located by name.
    """
    t = (link_target or "").strip().rstrip("/")
    if not t or not doc_id:
        return False
    anchored = t.startswith("/")
    tgt_segs = _key_segments(t.lstrip("/"))
    doc_segs = _key_segments(doc_id.lstrip("/"))
    if not tgt_segs or not doc_segs:
        return False
    if anchored:
        return doc_segs == tgt_segs
    return doc_segs[-len(tgt_segs):] == tgt_segs


def _abs(rel_path: str) -> str:
    """Absolute on-disk path for a vault-relative doc_id (e.g. "notes/p.md"), in the
    active vault (see _active_vault)."""
    return os.path.join(vault_abs_root(_active_vault.get()), rel_path)


def _ensure_md(rel_path: str) -> str:
    return rel_path if rel_path.endswith(".md") else rel_path + ".md"


def _default_page_md() -> str:
    """The active vault's protected start page as a doc_id. Which page that is, is
    per-vault, so it must be resolved against _active_vault rather than read off a
    site-wide constant."""
    from src.vault_registry import vault_default_page
    return _ensure_md(vault_default_page(_active_vault.get()))


def is_default_page(vault_id: str, rel: str) -> bool:
    """Whether ``rel`` is ``vault_id``'s protected start page (never moved/deleted)."""
    from src.vault_registry import vault_default_page
    return _ensure_md(rel).casefold() == _ensure_md(vault_default_page(vault_id)).casefold()


def inbound_referrer_count(vault_id: str, rel: str) -> int:
    """How many OTHER pages link to ``rel`` - what a delete strands and a move
    rewrites. From the edges table, so as current as the last reindex."""
    conn = _get_pg_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT count(DISTINCT source_doc_id) FROM edges "
            "WHERE vault_id = %s AND target_doc_id = %s AND source_doc_id <> %s",
            (vault_id, rel, rel))
        return cur.fetchone()[0]
    finally:
        conn.close()


def _by_stem(paths) -> dict:
    """{wikilink_key(basename stem): [path, ...]} -- the candidate index that
    chunker.resolve_linkpath consumes (the final link segment is always the stem)."""
    idx: dict[str, list] = {}
    for p in paths:
        stem = (p[:-3] if p.endswith(".md") else p).split("/")[-1]
        idx.setdefault(wikilink_key(stem), []).append(p)
    return idx


def _dir(doc_id: str) -> str:
    """Vault-relative folder of a doc_id ('' at the vault root)."""
    return doc_id.rsplit("/", 1)[0] if "/" in doc_id else ""


def _shortest_link(new_id: str, source_dir: str, post_by_stem: dict, had_root: bool) -> str:
    """Shortest link text that resolves to ``new_id`` from ``source_dir`` under the
    post-move vault (see chunker.shortest_linkpath). A link that was written
    absolute stays absolute."""
    if had_root:
        return "/" + (new_id[:-3] if new_id.endswith(".md") else new_id)
    return shortest_linkpath(new_id, source_dir, by_stem=post_by_stem)


def _rewrite_text(text, pre_by_stem, post_by_stem, pre_dir, post_dir, rename_map, moved):
    """Rewrite links in ``text`` that point at a moved item but would stop resolving
    to it after the move; return (new_text, count).

    Obsidian-faithful: a link is touched only when it actually resolves to a moved
    document *and* the same text would no longer resolve there post-move. A bare
    [[Name]] with a unique basename survives any folder move untouched; a path-suffix
    or absolute link that breaks is rewritten to the shortest form that still points
    at the moved document's new location. ``|alias``, ``#anchor`` and the embed ``!``
    are preserved."""
    count = 0

    def _sub(m: re.Match) -> str:
        nonlocal count
        bang, inner = m.group(1), m.group(2)
        target_part, pipe, display = inner.partition("|")
        target, hashsep, anchor = target_part.partition("#")

        resolved_old = resolve_linkpath(target, pre_dir, by_stem=pre_by_stem)
        if resolved_old not in moved:
            return m.group(0)  # doesn't point at anything we're moving
        new_id = rename_map[resolved_old]
        if resolve_linkpath(target, post_dir, by_stem=post_by_stem) == new_id:
            return m.group(0)  # still resolves to the moved doc -- leave it alone

        new_t = _shortest_link(new_id, post_dir, post_by_stem, target.strip().startswith("/"))
        rebuilt = new_t + (hashsep + anchor if hashsep else "") + (pipe + display if pipe else "")
        count += 1
        return f"{bang}[[{rebuilt}]]"

    return _LINK_RE.sub(_sub, text), count


# --- Link rebasing for pasted text --------------------------------------------

# A markdown link or image whose destination is <wrapped> (may hold spaces) or
# bare; `tail` is an optional "title" plus padding. Named groups throughout so it
# composes with the code-span alternative in _rebase_text.
_REBASE_MD_LINK_RE = (r'(?P<mdbang>!?)\[(?P<label>[^\]\n]*)\]\(\s*'
                      r'(?:<(?P<angle>[^>\n]+)>|(?P<bare>[^)\s]+))(?P<tail>[^)\n]*)\)')
_REBASE_WIKI_RE = r'(?P<wbang>!?)\[\[(?P<inner>[^\]\n]+)\]\]'
_STASH_TOKEN_RE = re.compile("\x00(\\d+)\x00")


def _stash_code_and_math(text: str) -> tuple[str, list[str]]:
    """``text`` with fenced blocks and math swapped for opaque tokens: links shown
    inside code or math are markup, not links. Inline code is skipped by the
    caller's regex. Undo with _unstash."""
    saved: list[str] = []

    def keep(s: str) -> str:
        saved.append(s)
        return f"\x00{len(saved) - 1}\x00"

    text = md_syntax.replace_top_level_fences(text, lambda lang, body, block: keep(block))
    for rx in md_syntax._MATH_SPAN_RES:
        text = rx.sub(lambda m: m.group(0) if m.group("code") else keep(m.group(0)), text)
    return text, saved


def _unstash(text: str, saved: list[str]) -> str:
    # A math span can swallow a fence token, so restore until none are left.
    for _ in range(3):
        if "\x00" not in text:
            break
        text = _STASH_TOKEN_RE.sub(lambda m: saved[int(m.group(1))], text)
    return text


def _wiki_href(vault: str, rel: str, fragment: str = "") -> str:
    """Root-absolute /wiki/ URL for a vault-relative file (``.md`` dropped)."""
    link = rel[:-3] if rel.lower().endswith(".md") else rel
    return f"/wiki/{vault}/{quote(link, safe='/')}" + (f"#{fragment}" if fragment else "")


def _md_label(text: str) -> str:
    """Link text with the characters that would end it early escaped (the
    markdownLink counterpart in edit_paste.js)."""
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _rebase_text(text, from_dir, to_dir, by_stem, *, from_doc=None, other_vault=None,
                 keep_anchors=frozenset()):
    """Rewrite the links in ``text`` written on a page in ``from_dir`` so they still
    reach the same files from a page in ``to_dir``; return (new_text, count).

    ``by_stem`` indexes the SOURCE vault. ``from_doc`` is the source page's doc_id
    (targets of ``[[#H]]`` / ``(#h)``), or None for an unsaved page. ``other_vault``
    is the source vault's slug when the destination is in a different vault:
    wikilinks can't cross vaults, so links become root-absolute ``/wiki/`` URLs.
    Anchor-only links whose anchor is in ``keep_anchors`` (_anchor_key form) are
    left alone: their heading travels with the text.

    Wikilinks follow _rewrite_text's rule (rewritten only when the same text would
    resolve elsewhere from ``to_dir``). Relative markdown links/images are
    folder-relative, so their path is recomputed. Targets that don't resolve
    (planned pages, already-broken links) are left as written."""
    from config import IMAGE_FILE_TYPES
    from src.markdown_extensions import _ABSOLUTE_URL_RE, normalize_anchor

    def wikilink(m):
        bang, inner = m.group("wbang"), m.group("inner")
        target_part, pipe, alias = inner.partition("|")
        target, hashsep, anchor = target_part.partition("#")
        t = target.strip()
        if not t and hashsep and _anchor_key(anchor) in keep_anchors:
            return None
        resolved = resolve_linkpath(t, from_dir, by_stem=by_stem) if t else from_doc
        if resolved is None:
            return None
        if other_vault is None:
            if t and resolve_linkpath(t, to_dir, by_stem=by_stem) == resolved:
                return None
            new_t = _shortest_link(resolved, to_dir, by_stem, t.startswith("/"))
            return f"{bang}[[{new_t}{hashsep}{anchor}{pipe}{alias}]]"
        a = anchor.strip()
        frag = (a if a.startswith("^") else normalize_anchor(a)) if hashsep else ""
        href = _wiki_href(other_vault, resolved, frag)
        base = resolved.rsplit("/", 1)[-1]
        if bang and base.rsplit(".", 1)[-1].lower() in IMAGE_FILE_TYPES:
            return f"![{_md_label(base)}]({href})"
        # Doc and file embeds can't transclude across vaults: a plain link instead.
        stem = base[:-3] if base.lower().endswith(".md") else base
        label = alias.strip() or ((t or stem) + (f"#{a}" if hashsep else ""))
        return f"[{_md_label(label)}]({href})"

    def md_link(m):
        group = "angle" if m.group("angle") is not None else "bare"
        dest = m.group(group)
        path, hashsep, frag = dest.partition("#")
        if not path:
            if not hashsep or from_doc is None or _anchor_key(unquote(frag)) in keep_anchors:
                return None
            target = from_doc  # (#heading) addressed the page it was written on
        else:
            if _ABSOLUTE_URL_RE.match(path) or "?" in path:
                return None
            target = posixpath.normpath(posixpath.join(from_dir, unquote(path)))
            if target == ".." or target.startswith("../"):
                return None
            key = target[:-3] if target.lower().endswith(".md") else target
            if resolve_linkpath("/" + key, "", by_stem=by_stem) is None:
                return None
        if other_vault is not None:
            new = _wiki_href(other_vault, target)
        else:
            new = posixpath.relpath(target, to_dir or ".")
            if group == "bare" and ("%" in path or " " in new):
                new = quote(new, safe="/")
        new_dest = new + (hashsep + frag if hashsep else "")
        if new_dest == dest:
            return None
        s, off = m.group(0), m.start()
        a, b = m.span(group)
        return s[:a - off] + new_dest + s[b - off:]

    body, saved = _stash_code_and_math(text)
    rx = re.compile(rf"(?P<code>{md_syntax.CODE_SPAN_RE})|{_REBASE_WIKI_RE}|{_REBASE_MD_LINK_RE}",
                    re.DOTALL)
    count = 0

    def _sub(m):
        nonlocal count
        if m.group("code") is not None:
            return m.group(0)
        new = wikilink(m) if m.group("inner") is not None else md_link(m)
        if new is None or new == m.group(0):
            return m.group(0)
        count += 1
        return new

    out = rx.sub(_sub, body)
    if not count:
        return text, 0
    return _unstash(out, saved), count


def rebase_links(text: str, from_vault: str, from_source: str,
                 to_vault: str, to_source: str) -> tuple[str, int]:
    """``text`` copied from page ``from_source`` (vault-relative, extension-less) in
    ``from_vault``, with its links rewritten for pasting into ``to_source`` in
    ``to_vault``. Returns (text, links_rewritten); the text is returned unchanged
    when nothing needed rewriting. See _rebase_text."""
    from src import vault_index
    from_source, to_source = from_source.strip("/"), to_source.strip("/")
    if from_vault == to_vault and from_source == to_source:
        return text, 0
    _, by_stem = vault_index.get_index(from_vault)
    from_doc = resolve_linkpath("/" + from_source, "", by_stem=by_stem) if from_source else None
    return _rebase_text(text, _dir(from_source), _dir(to_source), by_stem, from_doc=from_doc,
                        other_vault=None if from_vault == to_vault else from_vault)


# --- Moving a section to another page -----------------------------------------

class SectionMoveError(ValueError):
    """A section move that can't be done; the message is shown to the user."""


def _anchor_key(anchor: str) -> str:
    """How an anchor is compared: a `^blockid` as written, a heading by its slug."""
    from src.markdown_extensions import normalize_anchor
    a = anchor.strip()
    return a if a.startswith("^") else normalize_anchor(a)


def moved_anchors(document: str, section: dict) -> set[str]:
    """Anchor keys (see _anchor_key) that leave with ``section``: its headings and
    its subsections' whose slug FIRST appears inside it (a link resolves to the first
    heading with its slug, so an earlier duplicate keeps the links), plus the
    ``^blockid`` markers inside it."""
    from src import md_sections
    start, end = md_sections.section_start(document, section), section["content_end"]
    first: dict[str, int] = {}
    for s in md_sections.parse_sections(document):
        if s["level"] > 0:
            first.setdefault(_anchor_key(s["heading_text"]), md_sections.section_start(document, s))
    moved = {key for key, at in first.items() if start <= at < end}
    moved |= {"^" + b for b in md_sections.block_ids(document[start:end])}
    return moved


def retarget_section_links(text, text_dir, implicit_doc, src_doc, dest_doc, moved, by_stem):
    """Point links at a moved section's anchors to its new page; return
    (new_text, count).

    ``text`` lives on page ``implicit_doc`` in ``text_dir``, which is what
    anchor-only links (``[[#H]]``, ``(#h)``) name. A link changes only when it
    resolves to ``src_doc`` AND its anchor is in ``moved`` (see moved_anchors); it
    then names ``dest_doc`` (anchor-only when that is the page the text is on).
    Code and math are left alone, as in _rebase_text."""
    from src.markdown_extensions import _ABSOLUTE_URL_RE

    def wikilink(m):
        bang, inner = m.group("wbang"), m.group("inner")
        target_part, pipe, alias = inner.partition("|")
        target, hashsep, anchor = target_part.partition("#")
        if not hashsep or _anchor_key(anchor) not in moved:
            return None
        t = target.strip()
        resolved = resolve_linkpath(t, text_dir, by_stem=by_stem) if t else implicit_doc
        if resolved != src_doc:
            return None
        new_t = "" if dest_doc == implicit_doc else _shortest_link(
            dest_doc, text_dir, by_stem, t.startswith("/"))
        return f"{bang}[[{new_t}#{anchor}{pipe}{alias}]]"

    def md_link(m):
        group = "angle" if m.group("angle") is not None else "bare"
        dest = m.group(group)
        path, hashsep, frag = dest.partition("#")
        if not hashsep or _anchor_key(unquote(frag)) not in moved:
            return None
        if not path:
            target = implicit_doc
        else:
            if _ABSOLUTE_URL_RE.match(path) or "?" in path:
                return None
            joined = posixpath.normpath(posixpath.join(text_dir, unquote(path)))
            key = joined[:-3] if joined.lower().endswith(".md") else joined
            target = resolve_linkpath("/" + key, "", by_stem=by_stem)
        if target != src_doc:
            return None
        if dest_doc == implicit_doc:
            new = ""
        else:
            new = posixpath.relpath(dest_doc, text_dir or ".")
            if group == "bare" and ("%" in path or " " in new):
                new = quote(new, safe="/")
        s, off = m.group(0), m.start()
        a, b = m.span(group)
        return s[:a - off] + f"{new}#{frag}" + s[b - off:]

    body, saved = _stash_code_and_math(text)
    rx = re.compile(rf"(?P<code>{md_syntax.CODE_SPAN_RE})|{_REBASE_WIKI_RE}|{_REBASE_MD_LINK_RE}",
                    re.DOTALL)
    count = 0

    def _sub(m):
        nonlocal count
        if m.group("code") is not None:
            return m.group(0)
        new = wikilink(m) if m.group("inner") is not None else md_link(m)
        if new is None or new == m.group(0):
            return m.group(0)
        count += 1
        return new

    out = rx.sub(_sub, body)
    if not count:
        return text, 0
    return _unstash(out, saved), count


def plan_section_move(buffer: str, cursor: int, src_doc: str, dest_doc: str, by_stem: dict,
                      dest_text: str | None = None,
                      referrer_texts: dict[str, str] | None = None) -> dict:
    """The texts a section move produces, without writing anything.

    The section at ``cursor`` in ``buffer`` (page ``src_doc``, as in the editor)
    goes to the end of ``dest_doc`` (``dest_text``, or a new page when None), and a
    ``![[Dest#Heading]]`` transclusion takes its place. Its links are rebased for the
    new folder, and links to its headings and blocks - in the moved text, the rest of
    the source, the destination and ``referrer_texts`` ({doc_id: text}) - follow it.
    ``by_stem`` indexes the vault as it will be, the destination included.

    Returns {heading, source_text, dest_text, referrers: {doc_id: text} (changed
    ones only), links_updated}. Raises SectionMoveError."""
    from src import md_sections
    from src.markdown_extensions import normalize_anchor

    section = md_sections.section_at(buffer, cursor)
    if section is None or section["level"] == 0:
        raise SectionMoveError("Put the caret in a section with a heading to move it.")
    if dest_doc == src_doc:
        raise SectionMoveError("The destination is this page.")
    heading = section["heading_text"]
    if dest_text is not None and any(
            s["level"] > 0 and normalize_anchor(s["heading_text"]) == normalize_anchor(heading)
            for s in md_sections.parse_sections(dest_text)):
        raise SectionMoveError(f'{dest_doc} already has a heading "{heading}", so links to '
                               "this section could not tell the two apart.")

    moved = moved_anchors(buffer, section)
    src_dir, dest_dir = _dir(src_doc), _dir(dest_doc)

    def retarget(text, text_dir, page):
        return retarget_section_links(text, text_dir, page, src_doc, dest_doc, moved, by_stem)

    # The section, rebased for its new folder; its links to headings moving with it
    # stay anchor-only, links to the rest of the source name the source.
    moved_text, n1 = _rebase_text(md_sections.section_slice(buffer, section), src_dir,
                                  dest_dir, by_stem, from_doc=src_doc, keep_anchors=moved)
    moved_text, n2 = retarget(moved_text, dest_dir, dest_doc)

    anchor = heading if not any(c in heading for c in "[]|#") else normalize_anchor(heading)
    stub = f"![[{_shortest_link(dest_doc, src_dir, by_stem, False)}#{anchor}]]"
    source_text, n3 = retarget(md_sections.replace_whole_section(buffer, section, stub),
                               src_dir, src_doc)

    n4 = 0
    if dest_text is None:
        new_dest = md_sections.append_text("", moved_text)
    else:
        retargeted, n4 = retarget(dest_text, dest_dir, dest_doc)
        new_dest = md_sections.append_text(retargeted, moved_text)

    referrers: dict[str, str] = {}
    n5 = 0
    for rel, text in (referrer_texts or {}).items():
        if rel in (src_doc, dest_doc):
            continue
        new_text, n = retarget(text, _dir(rel), rel)
        if n:
            referrers[rel] = new_text
            n5 += n

    return {"heading": heading, "source_text": source_text, "dest_text": new_dest,
            "referrers": referrers, "links_updated": n1 + n2 + n3 + n4 + n5}


def anchored_referrers(vault_id: str, doc_id: str) -> list[str]:
    """Pages with a ``#anchor`` link or embed to ``doc_id`` (edges table, so as
    current as the last reindex)."""
    conn = _get_pg_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT source_doc_id FROM edges WHERE vault_id = %s "
            "AND target_doc_id = %s AND position('#' in target_title) > 0",
            (vault_id, doc_id))
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def write_referrers(vault_id: str, texts: dict[str, str]) -> list[str]:
    """Write link-rewritten pages the way the move rewriter does: as a system
    consequence (no document.modified), keeping each page's own line endings. The
    watcher reindexes and commits them. Returns the doc_ids written."""
    from src.events import mark_writer
    from src.wikidoc import WikiDoc
    written = []
    for rel, text in texts.items():
        pair = WikiDoc.read_text(vault_id, rel)
        if pair is None:
            logger.warning("write_referrers: page missing on disk: %s", rel)
            continue
        mark_writer(vault_id, rel, "system")
        WikiDoc.write_text(vault_id, rel, text, eol=pair[1])
        written.append(rel)
    return written


def _rewrite_inbound_links_sync(rename_map: dict[str, str]) -> list[str]:
    """Rewrite inbound link text in every file that references a moved item.

    ``rename_map`` is {old_id: new_id}; several entries (a folder move) are rewritten
    in a single pass per referrer. Resolution is Obsidian-style and shared with the
    renderer (chunker.resolve_linkpath), so a link is rewritten exactly when it would
    otherwise break. Candidate file lists are taken before and after the move -- the
    rename hasn't touched disk yet, so the current scan is the pre-move state and
    applying ``rename_map`` to it gives the post-move state (all file types, so asset
    embeds resolve too). Markdown referrers are discovered via the ``edges`` table;
    asset referrers via ``asset_refs``. Returns the referrer doc_ids whose content
    changed.
    """
    old_ids = list(rename_map)
    moved = set(old_ids)

    pre_paths = _walk_vault_files(_vault_root())
    post_paths = [rename_map.get(p, p) for p in pre_paths]
    pre_by_stem = _by_stem(pre_paths)
    post_by_stem = _by_stem(post_paths)

    vault = _active_vault.get()
    conn = _get_pg_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT source_doc_id FROM edges "
            "WHERE vault_id = %s AND target_doc_id = ANY(%s)",
            (vault, old_ids),
        )
        referrers = {r[0] for r in cur.fetchall()}
        # Asset embeds: resolve each stored embed target from its referrer's folder
        # and include the referrer if it points at a moved asset.
        cur.execute("SELECT DISTINCT asset_name, doc_id FROM asset_refs WHERE vault_id = %s",
                    (vault,))
        for asset_name, doc_id in cur.fetchall():
            if resolve_linkpath(asset_name, _dir(doc_id), by_stem=pre_by_stem) in moved:
                referrers.add(doc_id)
    finally:
        conn.close()

    from src.events import mark_writer
    from src.wikidoc import WikiDoc
    changed: list[str] = []
    for ref_id in referrers:
        pair = WikiDoc.read_text(vault, ref_id)  # (content_LF, eol) | None
        if pair is None:
            logger.warning("rewrite_inbound_links: referrer missing on disk: %s", ref_id)
            continue
        text, eol = pair
        ref_new = rename_map.get(ref_id, ref_id)  # a referrer can itself be moving
        new_text, n = _rewrite_text(
            text, pre_by_stem, post_by_stem, _dir(ref_id), _dir(ref_new), rename_map, moved
        )
        if n and new_text != text:
            # A link rewrite is a consequence of the move, not an edit anyone
            # made to this page: no document.modified for it.
            mark_writer(vault, ref_id, "system")
            # Canonical write preserves the referrer's own EOL - a CRLF page whose
            # link text changed must not get rewritten to LF (that was the churn).
            WikiDoc.write_text(vault, ref_id, new_text, eol=eol)
            changed.append(ref_id)
            logger.info("rewrite_inbound_links: updated %d link(s) in %s", n, ref_id)
    return changed


def _apply_renames_sync(rename_map: dict[str, str], *, message: str | None = None,
                        writer: tuple[str, str, int] | None = None) -> list[str]:
    """The single move engine shared by ``move_document_sync`` (rename, human or
    agent) and ``batch_move_op`` (move-into-folder).

    Rewrites inbound ``[[links]]``/``![[embeds]]`` once for the whole batch, then
    moves each file on disk with a debounced git move commit. Callers own all
    validation and any pre/post steps (collision checks, empty-dir pruning); this
    primitive assumes ``rename_map`` is already resolved and safe. Returns the
    referrer doc_ids whose link text changed. The RAG database is reconciled by the
    file watcher (see module docstring) -- this never touches the DB.

    ``message`` overrides the git move commit message (agent attribution);
    ``writer`` = (actor, cause_run_id, depth) attributes the move for document
    events - omit it for a human move. Synchronous; run it in a thread.
    """
    referrers = _rewrite_inbound_links_sync(rename_map)

    from src.wikidoc import WikiDoc
    vault = _active_vault.get()
    vt = _git_tracker() if USE_GIT_VERSIONING else None
    vroot = vault_root(vault)

    for src_rel, dest_rel in rename_map.items():
        if writer is not None:
            from src.events import mark_writer
            mark_writer(vault, dest_rel, writer[0], cause_run_id=writer[1], depth=writer[2])
        dest_abs = _abs(dest_rel)
        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
        os.rename(_abs(src_rel), dest_abs)

        if vt is not None:
            try:
                vt.move_file(os.path.join(vroot, src_rel), os.path.join(vroot, dest_rel),
                             message=message)
                WikiDoc.set_debounce(vault, dest_rel)
            except Exception as e:  # git issues shouldn't fail the user's move
                logger.error("apply_renames: git move commit failed: %s", e)

    return referrers


async def _apply_renames(rename_map: dict[str, str]) -> list[str]:
    """Async wrapper over _apply_renames_sync (the ContextVar travels with to_thread)."""
    return await asyncio.to_thread(_apply_renames_sync, rename_map)


def move_document_sync(src_rel: str, dest_rel: str, vault_id: str = DEFAULT_VAULT, *,
                       message: str | None = None,
                       writer: tuple[str, str, int] | None = None) -> dict:
    """Move/rename a document from ``src_rel`` to ``dest_rel`` (vault-relative) within
    ``vault_id``. Synchronous - the form the write gate's promotion and agent
    capabilities (both already off the event loop) call directly.

    Rewrites inbound wikilink text in referring files, moves the file on disk, and
    records a git move commit. The RAG database is reconciled by the file watcher
    (see module docstring). Returns a status dict. ``message``/``writer`` as in
    _apply_renames_sync.
    """
    _active_vault.set(vault_id)
    src_rel = _ensure_md(src_rel)
    dest_rel = _ensure_md(dest_rel)

    # --- validation -------------------------------------------------------
    if src_rel == dest_rel:
        return {"status": "noop", "reason": "source and destination are the same"}
    if src_rel == _default_page_md():
        return {"status": "refused", "reason": "cannot move the default page"}

    if not os.path.isfile(_abs(src_rel)):
        return {"status": "error", "reason": f"source not found: {src_rel}"}
    if os.path.exists(_abs(dest_rel)):
        return {"status": "error", "reason": f"destination already exists: {dest_rel}"}

    # Rewrite inbound links + move on disk + git commit, all via the shared engine.
    # The watcher reconciles the RAG DB and commits the referrer edits.
    referrers = _apply_renames_sync({src_rel: dest_rel}, message=message, writer=writer)

    logger.info(
        "move_document_op: %s -> %s (%d referrer file(s) updated)",
        src_rel, dest_rel, len(referrers),
    )
    return {
        "status": "ok",
        "src": src_rel,
        "dest": dest_rel,
        "referrers_updated": referrers,
    }


async def move_document_op(src_rel: str, dest_rel: str, vault_id: str = DEFAULT_VAULT) -> dict:
    """Async form of move_document_sync, for the /api/move route."""
    return await asyncio.to_thread(move_document_sync, src_rel, dest_rel, vault_id)


# ---------------------------------------------------------------------------
# Batch move (multiple files / whole folders into a destination folder)
# ---------------------------------------------------------------------------

def _vault_root() -> str:
    return vault_abs_root(_active_vault.get())


def _rel_from_path(path: str) -> str:
    """Normalize a vault-relative path for any file type, extension preserved.
    Folder paths come back as e.g. ``"Projects/Sub"``.

    Callers (the /index file manager, the batch APIs) send paths that are already
    vault-relative, so no action verb is stripped: a first segment of ``wiki/`` is a
    real folder of that name, not a URL prefix."""
    from src.wikidoc import WikiDoc

    d = WikiDoc.parse_url_path(path, strip_reserved=False)
    if d["is_default_page_name"]:
        return ""  # bare root
    parts = [p for p in d["path_list"] if p] + [d["file_name"]]
    return "/".join(parts)


def _walk_vault_files(abs_dir: str) -> list[str]:
    """Every regular file under ``abs_dir`` as vault-relative paths."""
    root_abs = _vault_root()
    out: list[str] = []
    for cur_root, _dirs, files in os.walk(abs_dir):
        for fn in files:
            rel = os.path.relpath(os.path.join(cur_root, fn), root_abs)
            out.append(rel.replace(os.sep, "/"))
    return out


# rmdir of a GENUINELY-EMPTY dir can transiently fail with EACCES/EBUSY on the
# Docker bind-mount over the Windows drive: the file watcher's inotify watch (or
# another container sharing the mount) momentarily holds the directory. The dir
# is empty, so this is transient contention, not a logic error -- a bounded retry
# is the correct fix (was an intermittent "folder not pruned" flake).
_RMDIR_TRANSIENT = {errno.EACCES, errno.EBUSY, errno.ENOTEMPTY, errno.EPERM}


def _rmdir_if_empty(abs_dir: str, attempts: int = 6, backoff: float = 0.05) -> bool:
    """Remove abs_dir if empty, retrying briefly on transient FS contention.
    Returns True if removed (or already gone), False if genuinely non-empty or
    the failure persisted."""
    for i in range(attempts):
        try:
            if not os.path.isdir(abs_dir):
                return True
            if os.listdir(abs_dir):
                return False  # genuinely non-empty -> nothing to prune
            os.rmdir(abs_dir)
            return True
        except OSError as e:
            if e.errno in _RMDIR_TRANSIENT and i < attempts - 1:
                time.sleep(backoff)
                continue
            logger.warning("prune_empty_dirs: could not remove %s: %s", abs_dir, e)
            return False
    return False


def _prune_empty_dirs(rel_dirs: set[str]) -> None:
    """Clean up directories emptied by a folder move.

    For each moved source folder: remove any empty subdirectories left behind
    (bottom-up, so a fully-emptied subtree collapses), then remove now-empty
    ancestors up the chain. Stops at the first non-empty directory.
    """
    for rel in rel_dirs:
        abs_dir = _abs(rel)
        if os.path.isdir(abs_dir):
            for root, _dirs, _files in os.walk(abs_dir, topdown=False):
                _rmdir_if_empty(root)

        rel = os.path.dirname(rel)
        while rel:
            abs_dir = _abs(rel)
            if os.path.isdir(abs_dir) and not os.listdir(abs_dir):
                if not _rmdir_if_empty(abs_dir):
                    break
                rel = os.path.dirname(rel)
            else:
                break


def _prune_nested_items(items: list[str], rels: list[str]) -> list[str]:
    """Drop selections that sit inside another selected folder.

    The folder entry already carries them (preserving structure). Keeping them
    would re-process the same source with its own immediate dir as the keep-root,
    flattening it into the destination and overwriting the folder's
    structure-preserving entry.
    """
    return [
        raw
        for raw, rel in zip(items, rels)
        if not (rel and any(rel != p and rel.startswith(p + "/") for p in rels if p))
    ]


async def _resolve_item_files(item_rel: str) -> tuple[list[str], bool] | None:
    """Expand one index selection into the concrete files it stands for.

    Returns ``(files, is_dir)``, or None when nothing is there. A folder yields its
    whole subtree plus the sibling folder-note (``<name>.md`` next to ``<name>/``),
    so the folder entry as the index shows it travels as one unit. An extensionless
    markdown doc id resolves to its ``.md`` file.
    """
    abs_item = _abs(item_rel)
    if await asyncio.to_thread(os.path.isdir, abs_item):
        files = await asyncio.to_thread(_walk_vault_files, abs_item)
        sibling_md = _ensure_md(item_rel)
        if await asyncio.to_thread(os.path.isfile, _abs(sibling_md)):
            files.append(sibling_md)
        return files, True
    if await asyncio.to_thread(os.path.isfile, abs_item):
        return [item_rel], False
    if await asyncio.to_thread(os.path.isfile, _abs(_ensure_md(item_rel))):
        return [_ensure_md(item_rel)], False
    return None


async def batch_move_op(items: list[str], destination: str, vault_id: str = DEFAULT_VAULT) -> dict:
    """Move a set of files and/or whole folders into ``destination`` (a folder), within
    ``vault_id``.

    Folders are expanded to every contained file, preserving sub-tree structure
    under ``destination/<folder name>/...``. Inbound ``[[links]]`` and
    ``![[embeds]]`` across the whole batch are rewritten in a single pass, then
    each file is moved on disk with its own git commit (the watcher reconciles the
    RAG DB; non-markdown files are re-keyed only via their referrers' reindex).

    Returns ``{status, moved: [{src, dest}], skipped: [{src, reason}],
    referrers_updated: [...]}``.
    """
    _active_vault.set(vault_id)
    dest_dir = _rel_from_path(destination)
    default_md = _default_page_md()

    rename_map: dict[str, str] = {}
    skipped: list[dict] = []
    claimed: dict[str, str] = {}          # dest_rel -> src_rel (collision guard)
    source_dirs: set[str] = set()         # folder items, for empty-dir pruning

    def _skip(src: str, reason: str):
        skipped.append({"src": src, "reason": reason})

    rels = [_rel_from_path(r) for r in items]
    for raw in _prune_nested_items(items, rels):
        item_rel = _rel_from_path(raw)
        if not item_rel:
            _skip(raw, "invalid path")
            continue

        found = await _resolve_item_files(item_rel)
        if found is None:
            _skip(item_rel, "not found")
            continue
        files, is_dir = found
        if is_dir:
            # Refuse moving a folder into itself or a descendant.
            if dest_dir == item_rel or dest_dir.startswith(item_rel + "/"):
                _skip(item_rel, "cannot move a folder into itself")
                continue
            source_dirs.add(item_rel)

        # Preserve everything from the item's parent downward, so a file keeps its
        # basename and a folder keeps its own name + internal structure.
        parent = os.path.dirname(item_rel)
        for f in files:
            keep = os.path.relpath(f, parent) if parent else f
            keep = keep.replace(os.sep, "/")
            dest_rel = "/".join(p for p in (dest_dir, keep) if p)

            if f == default_md:
                _skip(f, "cannot move the default page")
                continue
            if dest_rel == f:
                _skip(f, "already in destination")
                continue
            if dest_rel in claimed:
                _skip(f, f"destination collides with {claimed[dest_rel]}")
                continue
            if await asyncio.to_thread(os.path.exists, _abs(dest_rel)):
                _skip(f, f"destination already exists: {dest_rel}")
                continue
            claimed[dest_rel] = f
            rename_map[f] = dest_rel

    if not rename_map:
        return {"status": "noop", "moved": [], "skipped": skipped,
                "referrers_updated": []}

    # --- 1+2. rewrite inbound links + move every file via the shared engine
    referrers = await _apply_renames(rename_map)
    moved = [{"src": s, "dest": d} for s, d in rename_map.items()]

    # --- 3. prune source folders left empty by the move -------------------
    if source_dirs:
        await asyncio.to_thread(_prune_empty_dirs, source_dirs)

    logger.info(
        "batch_move_op: moved %d file(s) into %s (%d skipped, %d referrer(s) updated)",
        len(moved), dest_dir or "<root>", len(skipped), len(referrers),
    )
    return {
        "status": "ok",
        "moved": moved,
        "skipped": skipped,
        "referrers_updated": referrers,
    }


# ---------------------------------------------------------------------------
# Delete (single document / batch of files + folders)
# ---------------------------------------------------------------------------

async def _apply_deletes(rels: list[str]) -> None:
    """The single delete engine shared by ``delete_document_op`` and
    ``batch_delete_op``.

    Removes the files on disk and records a debounced git removal. Callers own
    validation, default-page guarding, and empty-dir pruning. Unlike the move
    engine, this deliberately does NOT rewrite inbound links (see
    ``delete_document_op``). The RAG database is reconciled by the file watcher.
    """
    # Canonical delete: checkpoint-before-delete -> os.remove -> git removal ->
    # debounce, with git best-effort (a git hiccup never blocks the removal). The
    # whole set goes in ONE call so it costs one pair of commits, not one pair each.
    from src.wikidoc import WikiDoc
    vault = _active_vault.get()
    await asyncio.to_thread(WikiDoc.delete_files, vault, rels)


async def delete_document_op(rel: str, vault_id: str = DEFAULT_VAULT) -> dict:
    """Delete a single file (vault-relative ``doc_id``) from disk + git, in ``vault_id``.

    Inbound links are intentionally left untouched: a ``[[link]]`` to a removed
    page should degrade to an unresolved/ghost edge (so the page can be recreated
    or the dangling reference surfaced), not silently vanish from other documents.
    The RAG database is reconciled by the file watcher (``on_deleted``). Returns a
    status dict.
    """
    _active_vault.set(vault_id)
    if _ensure_md(rel) == _default_page_md():
        return {"status": "refused", "reason": "cannot delete the default page"}
    if not await asyncio.to_thread(os.path.isfile, _abs(rel)):
        return {"status": "error", "reason": f"not found: {rel}"}

    await _apply_deletes([rel])
    logger.info("delete_document_op: %s", rel)
    return {"status": "ok", "deleted": [rel]}


async def batch_delete_op(items: list[str], vault_id: str = DEFAULT_VAULT) -> dict:
    """Delete a set of files and/or whole folders within ``vault_id``.

    Folders are expanded to every contained file (assets included) and empty source
    folders are pruned afterward. Like ``delete_document_op``, inbound links are
    intentionally left to become ghost edges. Returns ``{status, deleted: [...],
    skipped: [{src, reason}]}``.
    """
    _active_vault.set(vault_id)
    default_md = _default_page_md()
    to_delete: list[str] = []
    skipped: list[dict] = []
    source_dirs: set[str] = set()

    def _skip(src: str, reason: str):
        skipped.append({"src": src, "reason": reason})

    for raw in items:
        item_rel = _rel_from_path(raw)
        if not item_rel:
            _skip(raw, "invalid path")
            continue
        abs_item = _abs(item_rel)

        if await asyncio.to_thread(os.path.isdir, abs_item):
            files = await asyncio.to_thread(_walk_vault_files, abs_item)
            source_dirs.add(item_rel)
        elif await asyncio.to_thread(os.path.isfile, abs_item):
            files = [item_rel]
        elif await asyncio.to_thread(os.path.isfile, _abs(_ensure_md(item_rel))):
            files = [_ensure_md(item_rel)]  # extensionless markdown doc id
        else:
            _skip(item_rel, "not found")
            continue

        for f in files:
            if f == default_md:
                _skip(f, "cannot delete the default page")
                continue
            to_delete.append(f)

    if not to_delete:
        return {"status": "noop", "deleted": [], "skipped": skipped}

    await _apply_deletes(to_delete)

    if source_dirs:
        await asyncio.to_thread(_prune_empty_dirs, source_dirs)

    logger.info(
        "batch_delete_op: deleted %d file(s) (%d skipped)",
        len(to_delete), len(skipped),
    )
    return {"status": "ok", "deleted": to_delete, "skipped": skipped}


# ---------------------------------------------------------------------------
# Copy (duplicate files + folders into a destination folder)
# ---------------------------------------------------------------------------

_COPY_SUFFIX = " copy"


def _split_name(name: str) -> tuple[str, str]:
    """Filename -> (stem, extension-with-dot); ('notes', '') when there is none."""
    stem, dot, ext = name.rpartition(".")
    return (stem, "." + ext) if dot and stem else (name, "")


def _dest_taken(rel: str, claimed: set[str]) -> bool:
    """Is this destination already spoken for -- on disk, or by an earlier item in
    the same batch?"""
    return rel in claimed or os.path.exists(_abs(rel))


def _free_dest(dest_dir: str, stem: str, ext: str, claimed: set[str],
               pair_md: bool = False) -> str:
    """First unused ``dest_dir/<stem><suffix><ext>``: the bare name, then
    ``<stem> copy``, ``<stem> copy 2``, ... A copy lands beside what it duplicates,
    so unlike a move a taken name is a suffix to find, not a reason to refuse.

    ``pair_md`` (a folder) also reserves the sibling folder-note name, so ``A/`` and
    ``A.md`` stay paired rather than the note landing on some other folder's copy.
    """
    n = 0
    while True:
        suffix = "" if n == 0 else (_COPY_SUFFIX if n == 1 else f"{_COPY_SUFFIX} {n}")
        base = "/".join(p for p in (dest_dir, stem + suffix) if p)
        if not _dest_taken(base + ext, claimed) and not (
                pair_md and _dest_taken(base + ".md", claimed)):
            return base + ext
        n += 1


def _named_dest(raw: str, src_ext: str) -> tuple[str, str]:
    """A user-typed copy name -> (stem, ext), keeping the source's extension.

    The extension is appended when the typed name lacks it, so "APOD 2026-09-16"
    becomes a .md page and a dot inside a name ("Report v1.2") is not mistaken for
    one. Only the last path segment is honored -- this names a file, it does not
    choose a folder (the picker does that).
    """
    name = raw.rsplit("/", 1)[-1].strip()
    if src_ext and name.lower().endswith(src_ext.lower()):
        return name[: -len(src_ext)], src_ext
    return name, src_ext


async def batch_copy_op(items: list[str], destination: str, vault_id: str = DEFAULT_VAULT,
                        new_name: str = "") -> dict:
    """Copy a set of files and/or whole folders into ``destination`` (a folder),
    within ``vault_id``.

    The counterpart to ``batch_move_op``, with three deliberate differences:

      * nothing is rewritten -- the originals stay put, so existing ``[[links]]``
        still mean the original document and the copy is simply a new page;
      * a taken name gets a `` copy`` / `` copy 2`` suffix instead of being skipped,
        so duplicating inside the same folder works;
      * ``new_name`` (single selection only) renames the copy as it lands -- the
        point of the operation when lifting an agent's output out of its run folder,
        where the next run would otherwise overwrite it.

    Each file is copied verbatim via ``WikiDoc.copy_file`` (no stamps, no EOL
    rewrite) with its own git commit; the watcher indexes the new paths. Folders
    keep their internal structure under one destination folder name.

    Returns ``{status, copied: [{src, dest}], skipped: [{src, reason}]}``.
    """
    _active_vault.set(vault_id)
    dest_dir = _rel_from_path(destination)
    new_name = (new_name or "").strip().strip("/")

    copy_map: dict[str, str] = {}
    skipped: list[dict] = []
    claimed: set[str] = set()

    def _skip(src: str, reason: str):
        skipped.append({"src": src, "reason": reason})

    rels = [_rel_from_path(r) for r in items]
    kept = _prune_nested_items(items, rels)
    if new_name and len(kept) != 1:
        return {"status": "error", "reason": "a name applies to a single item only",
                "copied": [], "skipped": []}

    for raw in kept:
        item_rel = _rel_from_path(raw)
        if not item_rel:
            _skip(raw, "invalid path")
            continue

        found = await _resolve_item_files(item_rel)
        if found is None:
            _skip(item_rel, "not found")
            continue
        files, is_dir = found
        if is_dir and (dest_dir == item_rel or dest_dir.startswith(item_rel + "/")):
            _skip(item_rel, "cannot copy a folder into itself")
            continue

        # Name the landing spot ONCE per item, then hang the item's files off it.
        # Suffixing per file instead would scatter a folder's contents into an
        # existing folder of the same name rather than making a second folder.
        base = (item_rel if is_dir else files[0]).rsplit("/", 1)[-1]
        stem, ext = (base, "") if is_dir else _split_name(base)
        if new_name:
            stem, ext = _named_dest(new_name, ext)
            dest_root = "/".join(p for p in (dest_dir, stem + ext) if p)
            # An explicitly typed name is never silently suffixed: say it's taken.
            if await asyncio.to_thread(_dest_taken, dest_root, claimed):
                _skip(item_rel, f"destination already exists: {dest_root}")
                continue
        else:
            dest_root = await asyncio.to_thread(
                _free_dest, dest_dir, stem, ext, claimed, is_dir)

        sibling_md = _ensure_md(item_rel)
        for f in files:
            if not is_dir:
                dest_rel = dest_root
            elif f == sibling_md:
                dest_rel = dest_root + ".md"   # folder note follows its folder's name
            else:
                inner = os.path.relpath(f, item_rel).replace(os.sep, "/")
                dest_rel = dest_root + "/" + inner
            if await asyncio.to_thread(_dest_taken, dest_rel, claimed):
                _skip(f, f"destination already exists: {dest_rel}")
                continue
            claimed.add(dest_rel)
            copy_map[f] = dest_rel

    if not copy_map:
        return {"status": "noop", "copied": [], "skipped": skipped}

    from src.wikidoc import WikiDoc
    copied: list[dict] = []
    for src_rel, dest_rel in copy_map.items():
        try:
            await asyncio.to_thread(WikiDoc.copy_file, vault_id, src_rel, dest_rel)
        except Exception as e:
            logger.exception("batch_copy_op: copy failed: %s -> %s", src_rel, dest_rel)
            _skip(src_rel, f"copy failed: {e}")
            continue
        copied.append({"src": src_rel, "dest": dest_rel})

    logger.info(
        "batch_copy_op: copied %d file(s) into %s (%d skipped)",
        len(copied), dest_dir or "<root>", len(skipped),
    )
    return {"status": "ok", "copied": copied, "skipped": skipped}
