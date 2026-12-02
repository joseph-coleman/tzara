# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

import hashlib
import logging
import os
import re
import shutil
from copy import deepcopy
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

logger = logging.getLogger("wikidoc")

from config import (  # DIRECTORY_AS_MD_FILE_LINK,; HIDE_DOT_DIRECTORY,
    ATTACHMENT_FILE_TYPES,
    DEFAULT_ENCODING,
    DEFAULT_VAULT,
    DEFAULT_WIKI_PAGE,
    DOCUMENT_FILE_TYPES,
    RESERVED_FILE_TYPES,
    RESERVED_PATHS,
    TEMPLATE,
    SPACE_CONVERSION_ORDER,
    is_template,
    vault_abs_root,
    vault_root,
)
from src import timefmt
from src.chunker import normalize_separators, separator_rank, wikilink_key
from src.frontmatter import (
    AUTOTAGS_KEY,
    METADATA_UPDATED_KEY,
    METADATA_UPDATED_LABEL,
    metadata_generation_enabled,
    UPDATED_ANCHORS,
    UPDATED_KEY,
    UPDATED_LABEL,
)
from src.vault_registry import vault_default_page, vault_timestamps_enabled

# Every extension some route serves or resolves; anything else after a dot is
# part of the name (see parse_url_path).
_KNOWN_FILE_TYPES = frozenset(
    DOCUMENT_FILE_TYPES + ATTACHMENT_FILE_TYPES + RESERVED_FILE_TYPES
)


class WikiDoc:
    """A wiki document as defined by a URL

    Static Methods:
    parse_url_path
    markdown_page_name
    wikilink_page_check
    markdown_file_exists

    ----
    maybe splt some stuff into wikidoc helper functions?

    WikiDoc init, load
        - detect if file exists
        - load content? or do that lazily?
        -

    I should be able to create a doc that doesn't exist
    and then SET data and then save it.

    Setting data should allow me to edit a doc.

    """

    def __init__(self, url_path=None, file_path=None, vault=DEFAULT_VAULT):
        # The vault this document lives in. It is an orthogonal axis to the URL path:
        # the same vault-relative path can exist in many vaults. Construct WikiDoc with
        # a vault-STRIPPED action path (e.g. "/wiki/notes/foo.md") plus vault=, so
        # parse_url_path and all internal WikiDoc("/temp/...") callers stay unchanged.
        self._vault = vault or DEFAULT_VAULT
        self.__loaded = False
        if url_path:
            self.__url_path = url_path
            self.load_document(url_path)

        if file_path:
            # TODO load document by file path to markdown file
            ...

    def load_document(self, url_path):
        """Loads a document given a URL path"""

        assert (
            not self.__loaded
        ), f"Cannot load {url_path} again since path was already specified on instantiation."

        self.__url_path = url_path
        self.url_pieces = WikiDoc.parse_url_path(
            url_path, default_page=vault_default_page(self._vault)
        )

        self._path = self.url_pieces["path"]
        self._path_list = self.url_pieces["path_list"]
        self._file_name = self.url_pieces["file_name"]
        self._file_ext = self.url_pieces["file_ext"]
        self._file_name_no_ext = self.url_pieces["file_name_no_ext"]
        self._is_default_page_name = self.url_pieces["is_default_page_name"]

        _ = self.exists()

        self.__loaded = True

    @staticmethod
    def _test_existence(path=None, url_pieces=None, vault=DEFAULT_VAULT):
        """What calls this?"""
        _url_pieces = None
        if path:
            _url_pieces = WikiDoc.parse_url_path(path)
        if url_pieces:
            _url_pieces = deepcopy(url_pieces)
        if not _url_pieces:
            return False, None, None

        file_name = _url_pieces["file_name"]
        # file_path = _url_pieces["file_path"]
        path_list = _url_pieces["path_list"]
        file_ext = _url_pieces["file_ext"]
        file_path = ""

        if file_name == "favicon.ico":
            file_path = os.path.join(os.getcwd(), file_name)
            if Path(file_path).exists():
                # print("faveico !! !! !!")
                return True, file_path, file_name

        if path_list[0] == "template":
            path_list.pop(0)
            # The second segment NAMES the theme (base.html emits the active one).
            # Validated against the real theme folders, so an unknown or absent
            # segment -- "/template/theme.css", or a path from an older cached page
            # -- degrades to the site-wide TEMPLATE, exactly as before this segment
            # carried meaning. Themes are per-VAULT, so the name has to travel in the
            # URL: a stylesheet is fetched on its own, with no vault context, and two
            # vaults sharing one asset URL would share one browser cache entry.
            seg = path_list.pop(0) if path_list else None
            theme = seg if is_template(seg) else TEMPLATE

            if file_ext in RESERVED_FILE_TYPES:
                # Try the requested theme first
                template_path = os.path.join("template", theme)
                file_path = os.path.join(
                    os.getcwd(), template_path, *path_list, file_name
                )
                try:
                    WikiDoc.validate_path(
                        file_path, os.path.join(os.getcwd(), template_path)
                    )
                    resolved = WikiDoc._resolve_case_insensitive(file_path)
                    if resolved:
                        return True, resolved, file_name
                except ValueError:
                    pass

                # Fall back to default theme
                if theme != "default":
                    default_path = os.path.join("template", "default")
                    file_path = os.path.join(
                        os.getcwd(), default_path, *path_list, file_name
                    )
                    try:
                        WikiDoc.validate_path(
                            file_path, os.path.join(os.getcwd(), default_path)
                        )
                        resolved = WikiDoc._resolve_case_insensitive(file_path)
                        if resolved:
                            return True, resolved, file_name
                    except ValueError:
                        pass

                return False, file_path, file_name

        ## /wiki/* or everything else.
        # All SPACE_CONVERSION_ORDER chars are interchangeable: resolution folds
        # them (and case) so [[Game Ideas]] finds Game_Ideas.md, and even a
        # mixed-separator "My_File Copy.md" resolves. See _resolve_name_in_dir.
        stem = _url_pieces["file_name_no_ext"]
        wiki_base = vault_abs_root(vault)
        wiki_dir = os.path.join(wiki_base, *path_list)

        if file_ext == "":
            allowed_exts = {".md"}  # bare (extension-less) URL -> markdown page
        elif file_ext in DOCUMENT_FILE_TYPES:
            # First-class vault DOCUMENT (md, canvas, ...) -- viewed/edited as a page.
            # Sourced from the single DOCUMENT_FILE_TYPES list so a new document type
            # can't be resolvable in one place but forgotten here (the gap that made
            # .canvas render an EMPTY canvas). Resolve by exact extension.
            allowed_exts = {"." + file_ext}
        elif file_ext in ATTACHMENT_FILE_TYPES:
            # A vault attachment (Obsidian model): user content dropped next to a
            # page. Resolve by exact extension so it can be served as a static asset
            # and referenced from cell code. The allowlist (ATTACHMENT_FILE_TYPES) is
            # the safety boundary -- unknown/active types are never served off disk.
            allowed_exts = {"." + file_ext}
        else:
            return False, "", file_name

        # Default (non-existent) path, used for the not-found return.
        file_path = os.path.join(wiki_dir, file_name) + (".md" if file_ext == "" else "")

        try:
            WikiDoc.validate_path(wiki_dir, wiki_base)
        except ValueError:
            return False, file_path, file_name

        resolved = WikiDoc._resolve_name_in_dir(wiki_dir, stem, allowed_exts)
        if resolved:
            resolved_stem, resolved_ext = os.path.splitext(os.path.basename(resolved))
            # Keep the resolved name's ext-presence matching file_ext, so it stays
            # consistent with _file_ext for _encode() (markdown) or used verbatim.
            resolved_name = resolved_stem + (resolved_ext if file_ext != "" else "")
            return True, resolved, resolved_name

        # Not found. For a brand-new markdown file, normalize the basename to the
        # preferred separator so [[New Idea]] / [[My File Copy]] create New_Idea.md
        # / My_File_Copy.md rather than verbatim or mixed-separator names. Only the
        # basename is touched; path_list (folders) is left as-is so save()'s
        # makedirs and the file write stay in sync.
        if file_ext in ("", "md") and stem and SPACE_CONVERSION_ORDER:
            new_stem = normalize_separators(stem, SPACE_CONVERSION_ORDER[0])
            new_name = new_stem + (".md" if file_ext == "md" else "")
            new_path = os.path.join(wiki_dir, new_stem) + ".md"
            return False, new_path, new_name

        return False, file_path, file_name

    # Set by _canonicalize_path_list when the URL's folder segments did not match
    # their on-disk names. Callers use it to redirect to the canonical URL.
    _path_canonicalized = False

    def _canonicalize_path_list(self):
        """Pin this doc's folder segments to their real on-disk names, in place.

        Runs before _test_existence so every path _encode() later derives -- the
        filesystem path, the doc_id, the display URL -- names the directories git
        actually tracks. Without it a mis-cased URL still reads and writes (the
        vault bind mount is case-insensitive) but is invisible to git's
        case-sensitive pathspecs, and `save_version` dies on an empty commit.

        Skips /template/* and favicon, which _test_existence resolves against the
        install tree rather than the vault root.
        """
        path_list = self._path_list
        if not path_list or not any(path_list):
            return
        if path_list[0] == "template" or self._file_name == "favicon.ico":
            return
        folded = WikiDoc._resolve_dirs_in_root(vault_abs_root(self._vault), path_list)
        if folded == list(path_list):
            return
        self._path_canonicalized = True
        self._path_list = folded
        self._path = "/".join(folded)
        self.url_pieces["path_list"] = folded
        self.url_pieces["path"] = self._path

    def path_was_canonicalized(self):
        """True when the requested URL's folders differed in case/separator from disk."""
        return self._path_canonicalized

    def exists(self):
        if not self.url_pieces:
            return False

        # if hasattr(self, "_exists"):
        #     return self._exists

        self._canonicalize_path_list()

        self._exists, self._file_path, self._file_name = WikiDoc._test_existence(
            url_pieces=self.url_pieces, vault=self._vault
        )

        if self._exists:
            return self._file_path

        return False

    # @staticmethod
    # def file_exists(path):
    #     return "filepath"  # if exists

    def extension(self):
        if hasattr(self, "_file_ext"):
            return self._file_ext
        return None

    # def file_name(self):
    #     if hasattr(self, "_file_name"):
    #         return self._file_name
    #     return None

    def vault(self):
        return self._vault

    def _encode(self, *, with_prefix: bool, with_extension: bool):
        """Single source of truth for assembling a markdown doc's FILESYSTEM path.

        with_prefix=True  -> prepends the vault's working-tree root ("vaults/{vault}")
        with_extension=True -> ensures the result ends with ".md"
        Returns None if the doc isn't loaded or isn't a markdown file.

        NOTE: this builds *filesystem* paths. For a user-facing URL use
        ``display_url_path`` (which uses the "/wiki/{vault}/..." namespace), since the
        on-disk directory ("vaults/{vault}") and the URL prefix ("/wiki/{vault}") are
        no longer the same string under multi-vault.
        """
        if not self.__loaded or self._file_ext not in ("", "md"):
            return None
        prefix = [vault_root(self._vault)] if with_prefix else []
        parts = prefix + list(self._path_list) + [self._file_name]
        out = os.path.join(*parts) if parts else ""
        if with_extension and self._file_ext == "":
            out += ".md"
        elif not with_extension and self._file_ext == "md":
            out = out[:-3]
        return out

    def normalized_url_path(self):
        """Filesystem path under the vault root, e.g. 'vaults/main/notes/foo.md'.

        Despite the legacy name this is the canonical internal *filesystem* identifier
        (version-tracker paths, generate-task file_path args). The vault-relative
        doc_id is relative_file_path(); the vault itself is a separate axis (vault()).
        """
        return self._encode(with_prefix=True, with_extension=True)

    def relative_file_path(self):
        return self._encode(with_prefix=False, with_extension=True)

    def relative_display_path(self):
        """Vault-relative, extension-less path, e.g. 'notes/foo' (no vault, no '.md').

        The user-facing "path relative to the vault" form: display_url_path() minus
        its leading 'wiki/{vault}/'. Used to prefill the move/rename prompt so the
        value the user edits is exactly what /api/move expects as a vault-relative
        destination (paired with an explicit ``vault`` field).
        """
        return self._encode(with_prefix=False, with_extension=False)

    def display_url_path(self):
        """User-facing URL path with no `.md` extension, e.g. 'wiki/{vault}/notes/foo'.

        Use this for redirects, links, and any other string the user will see in the
        address bar or as a clickable href. Action-first: the vault follows the verb,
        so a vault may be named anything without colliding with a route. This form is
        also what edit/save forms round-trip as ``document_name`` (re-parsed by
        ``from_url_with_vault``).
        """
        rel = self._encode(with_prefix=False, with_extension=False)
        if rel is None:
            return None
        return f"wiki/{self._vault}/{rel}"

    @staticmethod
    def from_url_with_vault(url, default_vault=DEFAULT_VAULT):
        """Build a WikiDoc from a *vaulted* URL/identifier like
        '/wiki/{vault}/notes/foo.md', 'wiki/{vault}/notes/foo', or
        '/{vault}/notes/foo.canvas'.

        Strips an optional leading action verb (wiki/edit/save/...), takes the next
        segment as the vault, and parses the remainder as the document path. Used for
        form round-trips (save/delete document_name, canvas doc_name) and any handler
        that receives a full user-facing path rather than separate route params. The
        vault is NOT validated here -- callers should check vault_registry.vault_exists.
        """
        cleaned = unquote(url or "").replace("\\", "/")
        while ".." in cleaned:
            cleaned = cleaned.replace("..", "")
        parts = [p for p in cleaned.split("/") if p]
        if parts and parts[0] in RESERVED_PATHS:
            parts.pop(0)
        vault = parts.pop(0) if parts else default_vault
        rest = "/".join(parts)
        return WikiDoc("/wiki/" + rest, vault=vault)

    def is_default(self):
        if not hasattr(self, "_is_default_page_name"):
            return True

        return self._is_default_page_name

    def path(self):
        if hasattr(self, "_path"):
            return self._path
        return None

    def path_list(self):
        if hasattr(self, "_path_list"):
            return self._path_list
        return []

    # @property
    def file_path(self):
        if hasattr(self, "_file_path"):
            return self._file_path
        return False

    # @property
    def file_name(self):
        """Returns file name even if file does not exist"""
        if hasattr(self, "_file_name"):
            return self._file_name
        return None

    def file_name_no_ext(self):
        """Returns file name without md extension"""
        if hasattr(self, "_file_name_no_ext"):
            return self._file_name_no_ext
        return None

    def refresh_content(self):
        if hasattr(self, "_content"):
            del self._content

        return self.get_content(data_type=self._data_type)

    def get_content(self, data_type="text"):
        if hasattr(self, "_content"):
            # print("CACHED content")
            # print("@#@#@# --> ")
            # print("has attribute self content")
            # print(self._content)
            return self._content
        self._content = None
        self._data_type = None
        if not hasattr(self, "_exists"):
            # print("##$$##$$# not hasatrib exits")
            if not self.exists():
                return self._content  # or raise or assert?
                assert (
                    self.exists()
                ), "Trying to read the contents of a file that does not exist."

        if hasattr(self, "_exists") and self._exists:
            if data_type == "text":
                # print("Reading file as text ", self._file_path)
                # Canonical read: newline='' preserves CRLF; shared with the
                # (vault, rel) read_text primitive via _read_raw.
                self._content = WikiDoc._read_raw(self._file_path)
                self._data_type = "text"
            if data_type == "binary":
                # print("Reading file as binary ", self._file_path)
                with open(self._file_path, "rb") as file:
                    self._content = file.read()
                    self._data_type = "binary"
        else:
            # print("->->->->->->->  file doesn't exist?")
            # print(self.url_pieces)
            # print("what should the default be?")
            self._content = ""
            self._data_type = "text"

        return self._content

    def set_content(self, content, data_type="text"):
        self._content = content
        self._data_type = data_type

    def save(self, content=None, data_type=None, overwrite_default=False):

        path_list = self._path_list

        WikiDoc.validate_path(self._file_path, vault_abs_root(self._vault))

        os.makedirs(os.path.join(vault_root(self._vault), *path_list), exist_ok=True)

        if not content:
            updated_content = self._content
        else:
            updated_content = content

        if not data_type:
            data_type = self._data_type

        if self.is_default() and not overwrite_default:
            assert False, f"Cannot overwrite default page {self._file_path}"

        if data_type == "text":
            # EOL-preserving write. The editor/canvas post content with browser
            # line endings (typically LF); without this, saving a page that was
            # CRLF on disk (Windows/Obsidian) flattens the whole file to LF and
            # churns every line in git. Detect the existing file's EOL, normalize
            # the incoming content to LF, then re-apply - the same guarantee
            # commit()/write_text give the (vault, rel) callers. New files default
            # to LF. Shares the single low-level open via _read_raw/_write_raw.
            eol = "\n"
            previous = None
            if os.path.isfile(self._file_path):
                existing = WikiDoc._read_raw(self._file_path)
                eol = "\r\n" if "\r\n" in existing else "\n"
                previous = existing.replace("\r\n", "\n")
            lf = updated_content.replace("\r\n", "\n")
            # Stamp between normalize and re-apply, so the timestamp rides the same
            # EOL preservation as the rest of the write. relative_file_path() is
            # markdown-only and returns None otherwise, which is exactly the gate we
            # want: a .canvas auto-save is JSON, and posts far too often to date-stamp.
            lf = WikiDoc.stamp_updated(
                lf, self._vault, self.relative_file_path() or "", previous=previous)
            out = lf.replace("\n", "\r\n") if eol == "\r\n" else lf
            WikiDoc._write_raw(self._file_path, out)
        elif data_type == "binary":
            with open(
                self._file_path,
                "wb",
            ) as file:
                file.write(updated_content)
        else:
            assert (
                False
            ), f"Unknown save data type is not binary or text, it is {data_type}"

    def delete(self, delete_default=False):

        # # This is bad code.
        # self.exists()
        # if self._exists:
        #     file_path = self._file_path
        #     if len(file_path) > 0:  # is this ever going to be zero?
        #         if Path(file_path).exists():  # double check?
        #             os.remove(file_path)
        #             return True

        # this implementation forces us to look only in /wiki/ for files to delete.

        path_list = self._path_list
        file_name = self._file_name
        file_ext = self._file_ext

        file_path = ""
        if file_ext == "":
            file_name = file_name + ".md"
            file_ext = "md"

        file_path = os.path.join(vault_root(self._vault), *path_list, file_name)

        # prevent us from deleting the default page by mistake.
        if self.is_default() and not delete_default:
            return False

        try:
            WikiDoc.validate_path(file_path, vault_root(self._vault))
        except ValueError:
            return False

        if len(file_path) > 0:
            if Path(file_path).exists():
                os.remove(file_path)
                return True
        return False

    # @staticmethod
    # def create_url_path(path, filename):
    #     # TODO
    #     return path + "/" + filename

    # -----------------------------------------------------------------------
    # Canonical (vault, rel) document I/O primitives.
    #
    # These are THE home for document reads/writes/commits - every caller
    # routes through them so the safeguards (EOL preservation, DEFAULT_ENCODING,
    # xmlcharrefreplace, traversal validation, checkpoint-before-mutate, git
    # attribution, watcher debounce) can never be shed by a new code path.
    # They are @staticmethod because callers hold bare (vault, rel) tuples, not
    # constructed WikiDoc instances (same shape as markdown_file_exists). See
    # FILE_OPS_DRIFT_REMEDIATION_PLAN.md. `commit` is synchronous (blocking git
    # subprocess + sync redis); async callers wrap it in asyncio.to_thread.
    # -----------------------------------------------------------------------

    @staticmethod
    def _norm_rel(rel: str) -> str:
        return rel.lstrip("/").replace("\\", "/")

    @staticmethod
    def safe_rel(rel: str) -> str:
        """Normalize a vault-relative path (strip leading '/', backslashes -> '/')
        and reject traversal ('..' segments). The single rel-path validator -
        supersedes write_gate._validate_rel_path."""
        rel = WikiDoc._norm_rel(rel)
        if not rel or ".." in rel.split("/"):
            raise ValueError(f"illegal vault path {rel!r}")
        return rel

    @staticmethod
    def _abs_checked(vault_id: str, rel: str) -> str:
        """Absolute on-disk path for a vault-relative doc path, traversal-checked."""
        rel = WikiDoc.safe_rel(rel)
        base = vault_abs_root(vault_id)
        abs_path = os.path.join(base, rel)
        WikiDoc.validate_path(abs_path, base)  # defense in depth
        return abs_path

    @staticmethod
    def _read_raw(abs_path: str) -> str:
        """The ONE document read open(): newline='' (no translation, CRLF
        survives) under DEFAULT_ENCODING."""
        with open(abs_path, "r", encoding=DEFAULT_ENCODING, newline="") as f:
            return f.read()

    @staticmethod
    def _write_raw(abs_path: str, out: str, errors: str = "xmlcharrefreplace") -> None:
        """The ONE document write open(): newline='' (verbatim, `out` already
        carries its intended EOL) under DEFAULT_ENCODING + errors policy."""
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding=DEFAULT_ENCODING, newline="",
                  errors=errors) as f:
            f.write(out)

    @staticmethod
    def read_text(vault_id: str, rel: str) -> tuple[str, str] | None:
        """Read a vault document. Returns (content_LF, eol) or None if absent.
        `content_LF` is normalized to '\\n'; `eol` is the file's detected line
        ending ('\\r\\n' or '\\n') - pass it back to write_text/commit to restore
        it. Reading via newline='' is what makes CRLF survive to here."""
        abs_path = WikiDoc._abs_checked(vault_id, rel)
        if not os.path.isfile(abs_path):
            return None
        raw = WikiDoc._read_raw(abs_path)
        eol = "\r\n" if "\r\n" in raw else "\n"
        return raw.replace("\r\n", "\n"), eol

    # Frontmatter keys the metadata task owns when GenerateMetadata is on. A write to
    # them is not an edit the user needs to reconcile, so the stale-save hash ignores
    # them (see content_hash) and a save re-applies the disk values (adopt_machine_fields).
    _MACHINE_KEYS = {AUTOTAGS_KEY: "AutoTags", "summary": "Summary",
                     METADATA_UPDATED_KEY: METADATA_UPDATED_LABEL}

    @staticmethod
    def _drop_machine_keys(lf: str) -> str:
        """LF text with the machine-owned frontmatter entries (and the block-list items
        of a multi-line value) removed. Text without a frontmatter block is unchanged."""
        span = WikiDoc._frontmatter_span(lf)
        if span is None:
            return lf
        start, close = span
        kept, skipping = [], False
        for line in lf[start:close].split("\n"):
            if skipping and re.match(r"^\s+-\s+", line):
                continue
            skipping = line.partition(":")[0].strip().lower() in WikiDoc._MACHINE_KEYS
            if not skipping:
                kept.append(line)
        return lf[:start] + "\n".join(kept) + lf[close:]

    @staticmethod
    def content_hash(text: str) -> str:
        """sha256 of LF-normalized document text - the identity a stale-write check
        compares, so a CRLF file and its LF browser round-trip hash the same.

        Machine-owned metadata (AutoTags/Summary/MetadataUpdated) is excluded while the
        page has GenerateMetadata on, so the background task rewriting them is not seen
        as a competing edit. With it off those keys are the user's and stay in the hash."""
        lf = text.replace("\r\n", "\n")
        if metadata_generation_enabled(WikiDoc.parse_frontmatter(lf)):
            lf = WikiDoc._drop_machine_keys(lf)
        return hashlib.sha256(lf.encode("utf-8")).hexdigest()

    @staticmethod
    def adopt_machine_fields(incoming: str, disk: str) -> str:
        """`incoming` (an editor save) with the machine-owned metadata taken from `disk`,
        so a save that passed the metadata-blind hash check does not roll back tags or a
        summary written since the editor opened. No-op unless both sides have
        GenerateMetadata on. Returns LF text."""
        incoming = incoming.replace("\r\n", "\n")
        disk = disk.replace("\r\n", "\n")
        disk_fm = WikiDoc.parse_frontmatter(disk)
        if not (metadata_generation_enabled(disk_fm)
                and metadata_generation_enabled(WikiDoc.parse_frontmatter(incoming))):
            return incoming
        for key, label in WikiDoc._MACHINE_KEYS.items():
            value = disk_fm.get(key)
            if value:
                incoming = WikiDoc.set_frontmatter_field(
                    incoming, label, value, drop_block_list=True)
        return incoming

    @staticmethod
    def disk_hash(vault_id: str, rel: str) -> str:
        """content_hash of a vault document as it is on disk now; "" if absent."""
        found = WikiDoc.read_text(vault_id, rel)
        return WikiDoc.content_hash(found[0]) if found else ""

    @staticmethod
    def read_text_at(abs_path: str) -> str:
        """LF-normalized content of a file at an ABSOLUTE path - for callers that
        hold a filesystem path rather than a (vault, rel) pair (RAG indexer,
        agent-file loader, bulk metadata scans). Uses the canonical low-level read
        (DEFAULT_ENCODING, newline=''); normalized to '\\n' because every consumer
        (frontmatter parsing, chunking, LLM input) assumes LF."""
        return WikiDoc._read_raw(abs_path).replace("\r\n", "\n")

    @staticmethod
    def _tracker(vault_id: str):
        """Git tracker for a vault. Lazy import: docversioning pulls in git
        subprocess plumbing that most WikiDoc callers never need."""
        from src.docversioning import MarkdownGitVersioning
        return MarkdownGitVersioning(vault_abs_root(vault_id))

    @staticmethod
    def read_text_at_revision(vault_id: str, rel: str, commit_sha: str) -> str | None:
        """LF-normalized content of a vault document as of a git commit, or None
        when the path did not exist at that commit (or the sha is unknown).

        The read-side counterpart to `commit` - the canonical way for anything in
        src/ to see history instead of the working tree. Returns a bare str, not
        read_text's (content, eol) pair: the historic blob's EOL is never
        replayed, because `commit` re-derives EOL from the file on disk.
        """
        from config import USE_GIT_VERSIONING
        if not (USE_GIT_VERSIONING and commit_sha):
            return None
        try:
            abs_path = WikiDoc._abs_checked(vault_id, rel)
            raw = WikiDoc._tracker(vault_id).get_file_at_commit(
                file_path=abs_path, commit_sha=commit_sha)
        except (FileNotFoundError, ValueError):
            return None
        return raw.replace("\r\n", "\n")

    @staticmethod
    def revision_info(vault_id: str, rel: str, commit_sha: str) -> dict:
        """Describe a revision of a document: short_sha, date_str, message and
        commits_since (commits touching `rel` between it and HEAD).

        Best-effort - returns {} when git can't answer, because callers use this
        for labels and warnings that must never break the operation they annotate.
        """
        from config import USE_GIT_VERSIONING
        if not (USE_GIT_VERSIONING and commit_sha):
            return {}
        try:
            abs_path = WikiDoc._abs_checked(vault_id, rel)
            return WikiDoc._tracker(vault_id).revision_info(abs_path, commit_sha)
        except (ValueError, OSError):
            return {}

    @staticmethod
    def write_text(vault_id: str, rel: str, content: str, *, eol: str = "\n",
                   errors: str = "xmlcharrefreplace") -> None:
        """Physical write of a vault document (no git, no debounce). `content`
        is normalized to LF first, then `eol` is applied, so an accidental
        '\\r\\n' in input can never become '\\r\\r\\n'."""
        abs_path = WikiDoc._abs_checked(vault_id, rel)
        lf = content.replace("\r\n", "\n")
        out = lf.replace("\n", "\r\n") if eol == "\r\n" else lf
        WikiDoc._write_raw(abs_path, out, errors=errors)

    @staticmethod
    def debounce_key(vault_id: str, rel: str) -> str:
        """The single git:debounce Redis key format. Shared by the setter
        (set_debounce) and the worker-side reader (task_definitions._git_debounced)
        so the two can never desync on the key shape."""
        return f"git:debounce:{vault_id}:{WikiDoc._norm_rel(rel)}"

    @staticmethod
    def write_bytes(vault_id: str, rel: str, data: bytes) -> None:
        """Traversal-checked binary write (attachments, chart PNGs, data files) -
        the binary sibling of write_text. safe_rel validation via _abs_checked, so
        an agent- or user-supplied path can't escape the vault. No git/debounce:
        binary attachments are RAG-excluded and versioned by the caller if at all."""
        abs_path = WikiDoc._abs_checked(vault_id, rel)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "wb") as f:
            f.write(data)

    @staticmethod
    def read_bytes(vault_id: str, rel: str, max_bytes: int | None = None) -> bytes | None:
        """Traversal-checked binary read, the sibling of write_bytes. None when the
        file is absent. With `max_bytes`, a larger file raises ValueError before
        any of it is read."""
        abs_path = WikiDoc._abs_checked(vault_id, rel)
        if not os.path.isfile(abs_path):
            return None
        if max_bytes is not None and os.path.getsize(abs_path) > max_bytes:
            raise ValueError(f"file exceeds {max_bytes} bytes")
        with open(abs_path, "rb") as f:
            return f.read()

    @staticmethod
    def set_debounce(vault_id: str, rel: str) -> None:
        """Set the git:debounce key. A write we just committed is ours; the file
        watcher must skip its own duplicate git commit (it still reindexes -
        wanted). 10s TTL matches the async reader the watcher chain uses."""
        WikiDoc.set_debounce_many(vault_id, [rel])

    @staticmethod
    def set_debounce_many(vault_id: str, rels: list[str]) -> None:
        """set_debounce for many paths over ONE Redis connection. A batch delete
        would otherwise pay a connect/close round trip per file."""
        if not rels:
            return
        from src.task_broker import get_sync_redis
        try:
            r = get_sync_redis()
            try:
                pipe = r.pipeline()
                for rel in rels:
                    pipe.set(WikiDoc.debounce_key(vault_id, rel), "1", ex=10)
                pipe.execute()
            finally:
                r.close()
        except Exception:
            pass

    @staticmethod
    def commit(vault_id: str, rel: str, content: str, *, message: str | None = None,
               checkpoint: bool = True, errors: str = "xmlcharrefreplace") -> None:
        """Versioned document mutation: checkpoint-before-mutate (commit the
        pre-image so the write is cleanly revertable - skipped for brand-new
        files) -> EOL-preserving write -> attributed git commit -> watcher
        debounce. The single entry point for mutating a vault document.

        EOL is read from the existing file here, so callers never thread it.
        Synchronous (git subprocess); async callers wrap in asyncio.to_thread.
        """
        from config import USE_GIT_VERSIONING
        pair = WikiDoc.read_text(vault_id, rel)
        eol = pair[1] if pair else "\n"
        existed = pair is not None
        rel_n = WikiDoc._norm_rel(rel)
        content = WikiDoc.stamp_updated(
            content.replace("\r\n", "\n"), vault_id, rel_n,
            previous=pair[0] if pair else None)

        # Set the watcher's git:debounce FIRST - before ANY git op, including the
        # checkpoint commit below. A prior write to this file (e.g. its creation)
        # may already have an in-flight watcher git task; setting the key up front
        # makes that task (and the one the write below triggers) skip, so neither
        # races our save_version on the repo index lock (intermittent `git add`
        # exit 128). 10s TTL >> the fast checkpoint+write+commit that follows.
        WikiDoc.set_debounce(vault_id, rel_n)

        vt = None
        if USE_GIT_VERSIONING:
            from src import vault_registry
            from src.docversioning import MarkdownGitVersioning
            vault_registry.init_vault_repo(vault_id)
            vt = MarkdownGitVersioning(vault_abs_root(vault_id))
            abs_path = os.path.join(vault_abs_root(vault_id), rel_n)
            if checkpoint and existed:
                vt.save_version(abs_path, message=f"checkpoint before write: {rel_n}")

        WikiDoc.write_text(vault_id, rel, content, eol=eol, errors=errors)

        if vt is not None:
            abs_path = os.path.join(vault_abs_root(vault_id), rel_n)
            vt.save_version(abs_path, message=message)

    @staticmethod
    def delete_file(vault_id: str, rel: str, *, message: str | None = None,
                    checkpoint: bool = True) -> None:
        """Delete one vault document. The single-path case of delete_files."""
        WikiDoc.delete_files(vault_id, [rel], message=message, checkpoint=checkpoint)

    @staticmethod
    def delete_files(vault_id: str, rels: list[str], *, message: str | None = None,
                     checkpoint: bool = True) -> list[str]:
        """Delete vault documents: watcher debounce -> one checkpoint-before-delete
        commit (so the removal is cleanly revertable) -> os.remove each -> one
        attributed git removal. Returns the paths actually removed.

        Batched down to a fixed TWO commits regardless of how many files, because a
        commit costs what the repo costs, not what the change costs. Per-file commits
        made a folder delete scale as (files x repo).

        The debounce is set BEFORE any git op for the reason WikiDoc.commit documents:
        the watcher's own git task for these paths must skip rather than race our
        commits on the repo index lock. It is re-armed afterwards so its TTL also
        covers the deletion events the removals themselves raise.

        Git operations are best-effort: a git failure logs but never blocks the
        removals (a delete must not be held hostage by versioning; the watcher
        reconciles the DB regardless). Absent files are skipped.
        """
        from config import USE_GIT_VERSIONING
        targets = []  # [(abs_path, normalized vault-relative path)]
        for rel in rels:
            abs_path = WikiDoc._abs_checked(vault_id, rel)
            if os.path.isfile(abs_path):
                targets.append((abs_path, WikiDoc._norm_rel(rel)))
        if not targets:
            return []
        abs_paths = [a for a, _ in targets]
        rel_names = [r for _, r in targets]
        label = rel_names[0] if len(targets) == 1 else f"{len(targets)} files"

        WikiDoc.set_debounce_many(vault_id, rel_names)

        vt = None
        if USE_GIT_VERSIONING:
            try:
                from src import vault_registry
                from src.docversioning import MarkdownGitVersioning
                vault_registry.init_vault_repo(vault_id)
                vt = MarkdownGitVersioning(vault_abs_root(vault_id))
                if checkpoint:
                    vt.checkpoint_paths(
                        abs_paths, message=f"checkpoint before delete: {label}")
            except Exception:
                logger.exception("delete_files: checkpoint/tracker failed %s:%s",
                                 vault_id, label)
                vt = None

        for abs_path in abs_paths:
            os.remove(abs_path)

        if vt is not None:
            try:
                vt.remove_files(abs_paths, message=message or f"Delete {label}")
            except Exception:
                logger.exception("delete_files: git remove failed %s:%s", vault_id, label)

        WikiDoc.set_debounce_many(vault_id, rel_names)
        return rel_names

    @staticmethod
    def copy_file(vault_id: str, src_rel: str, dest_rel: str, *,
                  message: str | None = None) -> None:
        """Copy a vault file to a new vault-relative path: byte-for-byte write ->
        attributed git commit of the new path -> watcher debounce.

        Verbatim on purpose - no EOL normalization and no `Updated:` stamp, so a
        copy is a faithful snapshot of its source (a CRLF page stays CRLF, an
        agent's output keeps the timestamps it was written with). That is why this
        does not route through `commit`, whose job is the opposite: stamping a
        document someone just edited.

        Both paths are traversal-checked; the destination's folder is created. The
        git commit is best-effort (a git hiccup never blocks the copy) and the RAG
        database is reconciled by the file watcher's on_created.
        """
        from config import USE_GIT_VERSIONING
        src_abs = WikiDoc._abs_checked(vault_id, src_rel)
        dest_abs = WikiDoc._abs_checked(vault_id, dest_rel)
        dest_n = WikiDoc._norm_rel(dest_rel)
        if not os.path.isfile(src_abs):
            raise FileNotFoundError(src_rel)

        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
        shutil.copyfile(src_abs, dest_abs)
        WikiDoc.set_debounce(vault_id, dest_n)

        if USE_GIT_VERSIONING:
            try:
                from src import vault_registry
                vault_registry.init_vault_repo(vault_id)
                WikiDoc._tracker(vault_id).add_file(
                    dest_abs, message=message or f"Copy {WikiDoc._norm_rel(src_rel)} to {dest_n}")
            except Exception:
                logger.exception("copy_file: git add failed %s:%s", vault_id, dest_n)

    @staticmethod
    def validate_path(file_path: str, base_dir: str) -> Path:
        """Resolve file_path and verify it's inside base_dir.

        Raises ValueError if the path would escape the base directory.
        Returns the resolved Path.
        """
        base = Path(base_dir).resolve()
        resolved = Path(file_path).resolve()
        if not resolved.is_relative_to(base):
            raise ValueError(f"Path {file_path} escapes base directory {base_dir}")
        return resolved

    @staticmethod
    def _resolve_case_insensitive(file_path):
        """Find a file using case-insensitive filename matching.

        Checks the exact path first.  If that fails, scans the parent
        directory for a name that matches when lowercased.  This bridges
        the gap between case-insensitive Windows filesystems and the
        case-sensitive Linux filesystem inside Docker.

        Returns the actual path on disk if found, otherwise None.
        """
        if not file_path:
            return None
        p = Path(file_path)
        if p.exists():
            return file_path
        parent = p.parent
        if not parent.is_dir():
            return None
        target_lower = p.name.lower()
        for entry in parent.iterdir():
            if entry.name.lower() == target_lower:
                return str(entry)
        return None

    @staticmethod
    def _resolve_dirs_in_root(root, path_list):
        """Fold each directory segment of path_list onto its real on-disk name.

        Only the basename was ever resolved against disk; folder segments arrived
        verbatim from the URL. On a case-insensitive bind mount a mis-cased folder
        still reads and writes, but git pathspecs are case-SENSITIVE -- the index
        holds the true-case path, so `git add` stages nothing and `git commit`
        exits 1. Folding here keeps every path _encode() derives (filesystem path,
        doc_id, display URL) pinned to the names git actually tracks.

        Folds per-segment through wikilink_key, so case AND SPACE_CONVERSION_ORDER
        separators fold exactly as they do for the filename (_resolve_name_in_dir);
        ties break on separator_rank then an exact-case match. The first segment
        with no on-disk match is kept verbatim along with every segment after it,
        so save()'s makedirs can still create a new folder.

        Returns a new list; never mutates the input.
        """
        out = []
        cur = root
        folding = True
        for seg in path_list:
            if not seg:
                out.append(seg)
                continue
            match = None
            if folding:
                target_key = wikilink_key(seg)
                candidates = []
                try:
                    # os.scandir, not Path.iterdir: DirEntry.is_dir() answers from
                    # the directory read's cached type, while Path.is_dir() stats
                    # every sibling -- ~1.5ms vs ~55ms per segment on the vault's
                    # 9p/NTFS mount, on a call made for every page view.
                    with os.scandir(cur) as entries:
                        for entry in entries:
                            if not entry.is_dir():
                                continue
                            if wikilink_key(entry.name) == target_key:
                                exact = 0 if entry.name == seg else 1
                                candidates.append(
                                    (separator_rank(entry.name), exact, entry.name))
                except OSError:
                    candidates = []
                if candidates:
                    candidates.sort()
                    match = candidates[0][2]
            if match is None:
                # Unmatched segment -> a folder yet to be created. Stop folding so
                # the rest of the path stays exactly as the caller asked for it.
                folding = False
                match = seg
            out.append(match)
            cur = os.path.join(cur, match)
        return out

    @staticmethod
    def _resolve_name_in_dir(dir_path, stem, allowed_exts=None):
        """Find the on-disk file matching a wikilink target inside dir_path.

        All SPACE_CONVERSION_ORDER characters are treated as one interchangeable
        "space" (via chunker.wikilink_key) and matching is case-insensitive, so
        [[Game Ideas]], [[Game_Ideas]] and a file "Game Ideas.md" all resolve to
        the same file -- and a mixed-separator file like "My_File Copy.md"
        resolves too. When several files share a canonical key, separator_rank
        (then an exact-case match) breaks the tie, honoring SPACE_CONVERSION_ORDER
        precedence. `allowed_exts` is a set of lowercased extensions (with the
        leading dot) to accept; None accepts any extension.

        Returns the actual path on disk, or None. This generalizes
        _resolve_case_insensitive: folding separators as well as case.

        Filter order is deliberate: extension and key are pure string tests on the
        dirent NAME, so they cost nothing, while is_file() may cost a stat. Testing
        names first leaves the type check to the handful of entries that already
        match -- typically one -- instead of every sibling. Paired with os.scandir
        (whose DirEntry answers from the type cached by the directory read, unlike
        Path.iterdir()), this is the difference between ~1 and ~N stat syscalls at
        ~0.9ms each on the vault's 9p/NTFS mount, on the hot path of every page view.
        """
        if not stem or not os.path.isdir(dir_path):
            return None
        target_key = wikilink_key(stem)
        matches = []
        try:
            with os.scandir(dir_path) as entries:
                for entry in entries:
                    entry_stem, entry_ext = os.path.splitext(entry.name)
                    if allowed_exts is not None and entry_ext.lower() not in allowed_exts:
                        continue
                    if wikilink_key(entry_stem) != target_key:
                        continue
                    if not entry.is_file():
                        continue
                    exact = 0 if entry_stem == stem else 1
                    matches.append((separator_rank(entry_stem), exact, entry.name))
        except OSError:
            return None
        if not matches:
            return None
        matches.sort()
        return os.path.join(dir_path, matches[0][2])

    @staticmethod
    def _frontmatter_span(content: str) -> tuple[int, int] | None:
        """(first YAML char, index of the closing `\\n---`), or None if absent.

        Accepts BOTH `---\\n` and `---\\r\\n` openers. Vault files are routinely CRLF
        and `_read_raw` preserves line endings by design, so a parser that only
        knows the LF opener silently reports "this document has no frontmatter" for
        every CRLF page - taking `Index: False` and friends with it.
        """
        if not content:
            return None
        for opener in ("---\n", "---\r\n"):
            if content.startswith(opener):
                close = content.find("\n---", len(opener))
                return None if close == -1 else (len(opener), close)
        return None

    @staticmethod
    def parse_frontmatter(content: str) -> dict[str, str]:
        """Parse YAML frontmatter delimited by --- into a dict.

        Returns empty dict for content without frontmatter.
        Supports YAML list values (inline [a, b] and block - item)
        which are normalized to comma-separated strings.
        """
        span = WikiDoc._frontmatter_span(content)
        if span is None:
            return {}
        start, close = span
        result = {}
        # Any trailing \r from a CRLF document is removed by the strip() calls below
        # (and by the block-list rule's own strip), so lines split on \n is enough.
        lines = content[start:close].split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]
            if ":" in line:
                key, _, value = line.partition(":")
                key = key.strip().lower()
                value = value.strip()

                # YAML inline list: [a, b, c]
                if value.startswith("[") and value.endswith("]"):
                    value = value[1:-1].strip()

                # YAML block list: empty value followed by "  - item" lines
                elif value == "":
                    list_items = []
                    while i + 1 < len(lines):
                        m = re.match(r"^\s+-\s+(.+)", lines[i + 1])
                        if m:
                            list_items.append(m.group(1).strip())
                            i += 1
                        else:
                            break
                    if list_items:
                        value = ", ".join(list_items)

                result[key] = value
            i += 1
        return result

    # ---- frontmatter field mutation -------------------------------------
    #
    # ONE find-or-insert loop, four callers. AutoTags/Summary (the metadata task's
    # fields) and Updated/MetadataUpdated (the timestamps) all want the same thing:
    # replace a scalar line inside the --- block, or add it if absent. They were two
    # near-identical copies before the timestamps arrived; a third and fourth copy is
    # how the copies start disagreeing.
    #
    # `Tags:` is deliberately not reachable from here - it is yours, and nothing in
    # Tzara rewrites it. That split is what lets the frontmatter stay valid YAML (the
    # old scheme marked your tags with a `!` prefix, which is YAML's tag sigil and
    # made the whole block unparseable to other tools).

    @staticmethod
    def set_frontmatter_field(content: str, label: str, value: str, *,
                              after: tuple = (), drop_block_list: bool = False) -> str:
        """Replace (or insert) a scalar `label: value` line in the --- block.

        Returns content UNCHANGED when there is no frontmatter block. That is the
        documented contract for every writer here - "no block means no writes" - and it
        is what makes deleting the frontmatter a per-page opt-out from tags, summaries
        and timestamps alike.

        `label` is the authored spelling for a NEW line; an existing line is matched
        case-insensitively and keeps its position (not its spelling).

        `after` names keys to insert BELOW when the field is new, in priority order, so
        `Updated:` lands under `Created:` rather than at the bottom of the block. Falls
        back to appending.

        `drop_block_list` removes the "  - item" lines that follow the replaced key. A
        block-list value spills onto them, and without this the replacement scalar would
        sit above orphaned list entries.

        LF-only by contract (the `---\n` test): callers read via read_text, which
        normalizes to LF and hands back the file's real EOL to replay on write.
        """
        if not content.startswith("---\n"):
            return content

        close = content.find("\n---", 4)
        if close == -1:
            return content

        lines = content[4:close].split("\n")
        body = content[close + 4:]

        folded = label.strip().lower()
        idx = None
        for i, line in enumerate(lines):
            key = line.partition(":")[0].strip().lower()
            if key == folded:
                idx = i
                break

        if idx is not None:
            if drop_block_list:
                end_idx = idx + 1
                while end_idx < len(lines) and re.match(r"^\s+-\s+(.+)", lines[end_idx]):
                    end_idx += 1
                del lines[idx + 1:end_idx]
            lines[idx] = f"{label}: {value}"
        else:
            lines.insert(WikiDoc._insert_position(lines, after), f"{label}: {value}")

        return "---\n" + "\n".join(lines) + "\n---" + body

    @staticmethod
    def _insert_position(lines: list, after: tuple) -> int:
        """Index for a new frontmatter line: just below the first key named in `after`,
        else the end of the block."""
        for anchor in after:
            for i, line in enumerate(lines):
                if line.partition(":")[0].strip().lower() == anchor:
                    return i + 1
        return len(lines)

    @staticmethod
    def update_tags_in_content(content: str, new_auto_tags: list[str]) -> str:
        """Find or insert the AutoTags: line in frontmatter, replace its value."""
        return WikiDoc.set_frontmatter_field(
            content, "AutoTags", ", ".join(new_auto_tags), drop_block_list=True)

    @staticmethod
    def update_summary_in_content(content: str, summary: str) -> str:
        """Find or insert a Summary: line in frontmatter, collapsed to one line."""
        return WikiDoc.set_frontmatter_field(
            content, "Summary", " ".join(summary.split()))

    # ---- timestamps ------------------------------------------------------
    #
    # Which writes stamp is decided by WHICH SEAM they go through, not by a flag:
    # save() and commit() stamp, the write_text() primitive does not. That is not an
    # accident of layering, it is the policy - the metadata task, the agent-owned
    # _dada pages and content_ops' link rewriting all bottom out at write_text, and
    # none of them should move a document's Updated date. A batch move rewriting
    # [[links]] in forty files is not forty edits.

    @staticmethod
    def _stamps_wanted(vault_id: str, rel: str) -> bool:
        """Whether to stamp this write: markdown, in a vault that wants timestamps."""
        return rel.lower().endswith(".md") and vault_timestamps_enabled(vault_id)

    @staticmethod
    def _without_key(content: str, key: str) -> str:
        """`content` with any frontmatter line for `key` removed - the comparison form
        for the no-op guard, so a re-save differing only in its own stamp is a no-op."""
        span = WikiDoc._frontmatter_span(content)
        if span is None:
            return content
        start, close = span
        kept = [line for line in content[start:close].split("\n")
                if line.partition(":")[0].strip().lower() != key]
        return content[:start] + "\n".join(kept) + content[close:]

    @staticmethod
    def stamp_updated(content: str, vault_id: str, rel: str, previous=None) -> str:
        """Refresh `Updated:` on a content write. LF content in, LF content out.

        `previous` is the document's current on-disk text (LF). When the write changes
        nothing but the stamp itself, the OLD stamp is carried forward rather than
        refreshed - otherwise opening and re-saving a page you did not edit would churn
        the date and, with versioning on, the git history with it. Both call sites have
        already read the file for EOL detection, so this costs no extra I/O.

        Carrying the old value forward is not the same as returning `content` untouched.
        A caller that builds its text programmatically (write_gate, chat) need not echo
        the stamp back, and leaving such a write alone would silently DELETE a stamp the
        page already had. Preserving is the only idempotent answer.
        """
        if not WikiDoc._stamps_wanted(vault_id, rel):
            return content
        if previous is not None and (WikiDoc._without_key(content, UPDATED_KEY)
                                     == WikiDoc._without_key(previous, UPDATED_KEY)):
            carried = WikiDoc.parse_frontmatter(previous).get(UPDATED_KEY)
            if not carried:
                return content
            return WikiDoc.set_frontmatter_field(
                content, UPDATED_LABEL, carried, after=UPDATED_ANCHORS)
        return WikiDoc.set_frontmatter_field(
            content, UPDATED_LABEL, timefmt.iso_local(), after=UPDATED_ANCHORS)

    @staticmethod
    def stamp_metadata_updated(content: str, vault_id: str, rel: str) -> str:
        """Refresh `MetadataUpdated:` - the metadata task's own stamp, kept separate
        from `Updated` so a bulk regenerate cannot flatten every page's edit date.

        Call it only once the generated tags/summary have been found to DIFFER: the
        caller writes and git-commits on `updated != content`, so stamping ahead of that
        test would make every run rewrite and commit every page.
        """
        if not WikiDoc._stamps_wanted(vault_id, rel):
            return content
        return WikiDoc.set_frontmatter_field(
            content, METADATA_UPDATED_LABEL, timefmt.iso_local(),
            after=(UPDATED_KEY,) + UPDATED_ANCHORS)

    @staticmethod
    def strip_frontmatter(content: str) -> str:
        """Return document body with frontmatter removed.

        The body is a SLICE of the original, so its line endings survive intact -
        see _frontmatter_span on why the delimiters must tolerate CRLF.
        """
        span = WikiDoc._frontmatter_span(content)
        if span is None:
            return content
        return content[span[1] + 4 :]

    @staticmethod
    def parse_url_path(path: str, default_page: str = DEFAULT_WIKI_PAGE,
                       strip_reserved: bool = True):
        """Helper to break url into some commonly used component.

        Input a URL path or file path and outputs a dictionary
        of usefull variations.

        Example Input:
        /wiki/notes/personal/birthdays.md

        Example Returns:
        {
            'path': 'notes/personal',
            'path_list': ['notes', 'personal'],
            'file_name': 'birthdays.md',
            'file_ext': 'md',
            'file_name_no_ext': 'birthdays',
            'is_default_page_name': False
        }

        ``strip_reserved`` drops a leading action verb (RESERVED_PATHS: wiki, edit,
        search, ...), which is right for a URL but WRONG for a vault-relative path:
        a vault may legitimately contain a folder named "wiki" or "search", and
        stripping it yields a path that does not exist on disk. Pass False whenever
        the input is already vault-relative (index enumeration, file-manager
        payloads, resolved wikilink targets).
        """
        is_default_page_name = False

        path = unquote(path)
        while ".." in path:
            path = path.replace("..", "")
        while "\\" in path:
            path = path.replace("\\", "/")
        while "//" in path:
            path = path.replace("//", "/")
        path_split = path.split("/")
        path_split = [each for each in path_split if each]

        if strip_reserved and path_split and path_split[0] in RESERVED_PATHS:
            path_split.pop(0)

        if path_split:
            file_name = path_split.pop()
            if len(path_split) == 0:
                path_split = [""]
            file_name_parts = file_name.split(".")
            # A suffix is an extension only if it names a type Tzara knows, so a
            # page whose NAME has a dot ("1706.03762v7", "v1.2 notes") stays a
            # bare markdown page URL rather than an unknown file type.
            if (len(file_name_parts) > 1
                    and file_name_parts[-1].lower() not in _KNOWN_FILE_TYPES):
                file_ext = ""
                file_name_no_ext = file_name
            elif len(file_name_parts) > 1:
                if file_name_parts[0]:
                    file_ext = file_name_parts.pop().lower()
                    file_name_no_ext = file_name[: -1 - len(file_ext)]
                else:
                    # could be .hidden.md  ['', 'hidden', 'md']
                    # or .hidden  ['', 'hidden']
                    if len(file_name_parts) == 2:
                        file_ext = ""
                        file_name_no_ext = file_name
                    else:
                        file_ext = file_name_parts.pop().lower()
                        file_name_no_ext = ".".join(file_name_parts)
            else:
                file_ext = ""
                file_name_no_ext = file_name
        else:
            # Empty path -> the start page. Which page that is, is per-vault
            # (vault_registry.vault_default_page); the caller supplies it, so this
            # parser stays vault-agnostic for its handful of vault-less callers.
            path_split = [""]
            file_name = default_page
            file_ext = ""
            file_name_no_ext = default_page
            is_default_page_name = True

        response = {
            "path": "/".join(path_split),
            "path_list": path_split,
            "file_name": file_name,
            "file_ext": file_ext,
            "file_name_no_ext": file_name_no_ext,
            "is_default_page_name": is_default_page_name,
        }
        return response

    @staticmethod
    def markdown_page_name(url_pieces):
        """helper for cleaner urls to file.md files"""
        path = url_pieces["path"]
        path_list = url_pieces["path_list"]
        file_name = url_pieces["file_name"]
        file_ext = url_pieces["file_ext"]
        file_name_base = url_pieces["file_name_no_ext"]

        if file_ext == "":
            page_name = file_name_base
        elif file_ext == "md":
            page_name = file_name_base
        else:
            page_name = file_name

        return page_name

    @staticmethod
    def resolve_wikilink(target, source_dir, vault=DEFAULT_VAULT):
        """Resolve a wikilink target to a real vault file, Obsidian-style.

        Called by the renderer (MarkdownDocTransform -> WikiLinkExtension) as the
        resolve_callback. ``target`` is the link's page part (anchor/alias already
        stripped); ``source_dir`` is the current document's folder, used to break
        ties by proximity. Resolution is scoped to ``vault`` so a link never crosses a
        vault boundary. Returns the target's vault-relative path (with .md) or None.
        The renderer binds ``vault`` via functools.partial from the document's vault."""
        from src.vault_index import resolve

        return resolve(target, source_dir, vault)

    @staticmethod
    def wikilink_page_check(resolved_name, vault=DEFAULT_VAULT):
        """
        check if a wiki link points to an actual document

        Called by MardownDocTransform.get_content -> WikiLinkExtension. ``vault`` scopes
        the existence check so a link only resolves within its own vault.
        """

        path = PurePosixPath(resolved_name)
        parts = []
        for part in path.parts:
            if part == "..":
                if parts and parts[-1] != "..":
                    parts.pop()
                else:
                    parts.append(part)
            elif part == "/":
                pass
            elif part != ".":
                parts.append(part)
        resolved_path = "/".join(parts)

        # resolved_path = path.resolve()
        # Already vault-relative: a leading "wiki"/"search"/... is a real folder here.
        url_pieces = WikiDoc.parse_url_path(resolved_path, strip_reserved=False)
        file_exists = WikiDoc.markdown_file_exists(url_pieces, any_type=True, vault=vault)

        if not file_exists:
            return False
        return True

    @staticmethod
    def markdown_file_exists(url_pieces, any_type=False, vault=DEFAULT_VAULT):
        """Determines if a markdown url exists as a file.

        Resolution folds SPACE_CONVERSION_ORDER separators and case (see
        _resolve_name_in_dir), so it shares one code path with _test_existence.
        Returns the on-disk path if found, else False.
        """
        path_list = url_pieces["path_list"]
        file_ext = url_pieces["file_ext"]
        stem = url_pieces["file_name_no_ext"]

        if file_ext in ("", "md"):
            allowed_exts = {".md"}
        elif any_type:
            # match the requested extension if given, else any extension
            allowed_exts = {"." + file_ext} if file_ext else None
        else:
            return False

        # Fold the folder segments the same way exists() does, so both existence
        # paths agree on a mis-cased or mixed-separator directory.
        path_list = WikiDoc._resolve_dirs_in_root(vault_abs_root(vault), path_list)
        wiki_dir = os.path.join(vault_root(vault), *path_list)
        resolved = WikiDoc._resolve_name_in_dir(wiki_dir, stem, allowed_exts)
        return resolved if resolved else False
