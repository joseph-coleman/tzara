# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The figure sidecar: what each image extracted from a document means.

Document ingest saves a document's images in a folder beside the page named
after it (`<stem>/`) so the markdown stays clean, but those images are still
part of the document and carry meaning. For each one, the sidecar `<stem>/figures.json`
records the document's own caption and a VLM description written with that
caption as context:

    {"version": 1, "source": "Report.pdf",
     "figures": {"figure-01.png": {"caption": "...", "description": "...",
                                   "page": 3, "model": "...", "described": "..."}}}

The indexer turns each described image into a `figure` chunk at the point where
the page shows it (chunker.chunk's `figure_lookup`). The description is search
surface only - it is never inserted into the page, which shows the document's
caption.

The file lives in the vault, not only in the database: the database is rebuilt
from the vault on reindex, and each description costs a VLM call.
"""

import json
import os
import posixpath
import urllib.parse

SIDECAR_NAME = "figures.json"
SIDECAR_VERSION = 1


def read_sidecar(vault_id: str, folder_rel: str) -> dict:
    """The `figures` map of a folder's sidecar; {} when absent or unreadable."""
    from src.wikidoc import WikiDoc
    try:
        pair = WikiDoc.read_text(vault_id, posixpath.join(folder_rel, SIDECAR_NAME))
    except ValueError:
        return {}
    if pair is None:
        return {}
    try:
        data = json.loads(pair[0])
    except ValueError:
        return {}
    figures = data.get("figures") if isinstance(data, dict) else None
    return figures if isinstance(figures, dict) else {}


def write_sidecar(vault_id: str, folder_rel: str, source: str, figures: dict) -> None:
    """Write (replace) a folder's sidecar. `figures`: file name -> record."""
    from src.wikidoc import WikiDoc
    doc = {"version": SIDECAR_VERSION, "source": source, "figures": figures}
    WikiDoc.write_bytes(vault_id, posixpath.join(folder_rel, SIDECAR_NAME),
                        (json.dumps(doc, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))


def lookup_for(vault_id: str, doc_rel: str):
    """A `figure_lookup` for chunker.chunk: resolves an image link as written in
    the page at `doc_rel` (page-relative, possibly percent-encoded) to its sidecar
    record, or None. Sidecars are read once per folder."""
    base = posixpath.dirname(doc_rel.replace(os.sep, "/"))
    cache: dict[str, dict] = {}

    def lookup(target: str):
        t = urllib.parse.unquote(target.strip("<>"))
        if "://" in t or t.startswith("/"):
            return None
        rel = posixpath.normpath(posixpath.join(base, t))
        if rel.startswith(".."):
            return None
        folder, name = posixpath.split(rel)
        if folder not in cache:
            cache[folder] = read_sidecar(vault_id, folder)
        return cache[folder].get(name)

    return lookup
