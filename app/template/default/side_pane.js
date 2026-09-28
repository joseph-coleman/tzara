// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

/* Side pane for the /edit/ view: a second view beside the editor, opened only on
   request. `body.split` lays the form (editor above its buttons) and the pane
   out side by side at full width, split by a draggable divider (edit.html's
   <style>). The pane sits OUTSIDE the form, so nothing rendered in it can
   submit (save) the page.

   The pane shows one of several VIEWS, chosen in its bar. A view renders into
   the pane body and, while "Follow editor" is on, may FOLLOW the cursor, track
   the editor's SCROLL position, and REFRESH after an edit:
     source   the page's `Source:` PDF or image; a PDF follows the cursor's
              source page (the nearest `<!-- page N -->` above it)
     preview  the buffer rendered through /api/markdown/ with its blocks tagged
              by source line (markdown_extensions.mark_source_lines). The tags
              are read into a line -> element map and removed; the preview
              scrolls with the editor (no request) and an edit re-renders.
     revision this page as saved at a commit (/api/revisions, /raw ?revision=)
     page     any file of the vault the browser can show (fileKind), picked
              through the Mod-P palette (TzaraPalette.pickPage); a .canvas is
              the same read-only board as an inline embed (canvas_view.js)
   Revision and page views can show markdown as source instead of rendered.

   A link to a vault file opens in the pane, with Back to return; any other
   link opens in a new tab, since following it in place would leave the
   editor. Mermaid diagrams are drawn (tzaraRenderMermaid, base.html). Jupyter
   cells of THIS page (preview, revision) run in the page's own kernel: the
   pane loads jupyter.js and names the page's /wiki/ path as the kernel's page.
   Another page's cells are shown but not runnable here.

   Leaving the pane open remembers it, with its view and target, for this page
   in localStorage; closing it forgets that. The split is remembered for all
   pages.

   The pure helpers are top-level named functions so app/.test/test_side_pane.js
   can slice them out by name.
*/

// Mirrors md_syntax.SOURCE_PAGE_MARKER_RE.
const SOURCE_PAGE_MARKER = /^[ \t]*<!--[ \t]*page[ \t]+(\d+)[ \t]*-->[ \t]*$/;

// Source page of line `lineNo` (1-based) of a CodeMirror Text: that of the
// nearest marker at or above it, or null when there is none.
function pageAtLine(doc, lineNo) {
  for (let n = lineNo; n >= 1; n--) {
    const m = SOURCE_PAGE_MARKER.exec(doc.line(n).text);
    if (m) return Number(m[1]);
  }
  return null;
}

// Index into ascending `lines` of the last entry <= `line`, or -1: which tagged
// preview block a source line falls in.
function blockIndexAt(lines, line) {
  let lo = 0, hi = lines.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (lines[mid] <= line) { found = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  return found;
}

// Map offset `y` in one document to the other: `from` and `to` are the tops of
// the same blocks in each, ascending, and `y` is interpolated linearly between
// the pair it falls in. Monotonic, so the two sides never scroll apart.
function mapOffset(y, from, to) {
  const k = blockIndexAt(from, y);
  if (k < 0) return to[0];
  if (k >= from.length - 1) return to[to.length - 1];
  const span = from[k + 1] - from[k];
  const t = span > 0 ? (y - from[k]) / span : 0;
  return to[k] + t * (to[k + 1] - to[k]);
}

// A vault-relative path as a URL path: each segment encoded, slashes kept.
function encodePath(path) {
  return path.split("/").map(encodeURIComponent).join("/");
}

// How the pane shows a vault file, by extension, or null when a browser can't
// (office formats, parquet). Images and tables mirror config.IMAGE_FILE_TYPES /
// PREVIEW_EMBED_FILE_TYPES.
const FILE_KINDS = {
  md: "markdown", canvas: "canvas", pdf: "pdf", csv: "table", tsv: "table",
  txt: "text", json: "text",
  png: "image", jpg: "image", jpeg: "image", gif: "image", svg: "image", webp: "image",
  bmp: "image",
};
const UNSHOWN_FILES = /\.(docx|pptx|odt|epub|rtf|xlsx|xls|parquet)$/i;
function fileKind(path) {
  const m = /\.([^./]+)$/.exec(path);
  return (m && FILE_KINDS[m[1].toLowerCase()]) || null;
}

// The vault file a link in the pane points at, as {path, hash}, when the pane
// can show it: a /wiki/ or /raw/ URL in `vault`. A /wiki/ path without a
// showable extension is a page ("1706.03762v7" -> "1706.03762v7.md").
function paneTarget(href, base, vault) {
  let url;
  try { url = new URL(href, base); } catch (e) { return null; }
  if (url.origin !== new URL(base).origin) return null;
  const m = /^\/(wiki|raw)\/([^/]+)\/(.+)$/.exec(url.pathname);
  if (!m || decodeURIComponent(m[2]) !== vault) return null;
  let path = m[3].split("/").map(decodeURIComponent).join("/");
  if (!fileKind(path)) {
    if (m[1] === "raw" || UNSHOWN_FILES.test(path)) return null;
    path += ".md";
  }
  return { path, hash: decodeURIComponent(url.hash.slice(1)) };
}

// The editor's share of the width, from a pointer x over the split, kept
// within [0.2, 0.8] so neither side collapses.
function splitFraction(x, left, width) {
  if (!(width > 0)) return 0.5;
  return Math.min(0.8, Math.max(0.2, (x - left) / width));
}

// URL of page `page` of a PDF, in the form both browsers' viewers read.
function pdfPageUrl(url, page) {
  return url + "#page=" + page + "&view=FitH";
}

// Whether the PDF viewer in `frame` jumps when only its src's #page changes.
// Firefox's pdf.js viewer does, and runs cross-origin to the page, so reading
// its location throws. Chrome's viewer is same-origin and ignores every
// fragment-only navigation, so it needs a fresh load for each page.
function followsFragment(frame) {
  try {
    void frame.contentWindow.location.href;
    return false;
  } catch (e) {
    return true;
  }
}

(function () {
  // How long the cursor rests on a new page before the viewer follows. A fresh
  // load (Chrome) flashes the frame, so it waits out a cursor passing through.
  const FOLLOW_DELAY_MS = { jump: 150, reload: 600, scroll: 60 };
  // Pause in typing before the preview renders again.
  const REFRESH_DELAY_MS = 800;
  const SOURCE_LINE_SELECTOR = ".tz-src-line";   // markdown_extensions.SOURCE_LINE_CLASS
  // Clearance kept around the cursor's block when it is scrolled into view.
  const CURSOR_MARGIN_PX = 24;
  const SPLIT_KEY = "tzara:side-pane-split";
  const SPLIT_STEP = 0.02;      // arrow-key step of the divider

  function create({ button, pane, divider, sourceUrl, sourceKind, vault, pagePath,
                    renderPreview, jupyterScript }) {
    const split = pane.parentElement;
    const bar = pane.querySelector(".side-pane-bar");
    const select = bar.querySelector("select");
    const backButton = bar.querySelector(".side-pane-back");
    const follow = bar.querySelector(".side-pane-follow");
    const followBox = follow.querySelector("input");
    const pageLabel = bar.querySelector(".side-pane-page");
    const revisionSelect = bar.querySelector(".side-pane-revision");
    const docButton = bar.querySelector(".side-pane-doc");
    const markdownToggle = bar.querySelector(".side-pane-markdown");
    const markdownBox = markdownToggle.querySelector("input");
    const body = pane.querySelector(".side-pane-body");
    // Per page: whether the pane was left open, on which view and target.
    const stateKey = "tzara:side-pane:" + vault + ":" + pagePath;
    let view = null;            // the view on show while the pane is open
    let open = false;
    let editorView = null;
    let shownPage = null;       // source page the PDF viewer was last sent to
    let timer = null;
    let refreshTimer = null;
    let renderSeq = 0;          // drops a render overtaken by a newer one
    let blockLines = [];        // preview: source line of each tagged block, ascending
    let blockEls = [];          // preview: the element each of those lines starts
    let revisionCursor;         // revision: undefined = none loaded, null = all loaded
    let wantedRevision = null;  // revision: the sha to select once the list loads
    let shownRevision = null;   // revision: the sha on show
    let docPath = null;         // page: the vault file on show, with its extension
    let pendingHash = null;     // page: the anchor to scroll to once rendered
    let pendingScroll = null;   // any view: the scroll position Back restores
    let backStack = [];         // where Back returns to: {view, docPath, revision, scroll}
    let sourceView = null;      // the read-only CodeMirror showing markdown source
    let boardView = null;       // the read-only TzaraCanvas showing a .canvas
    let embeddedBoards = [];    // boards of ![[x.canvas]] embeds in rendered markdown
    let jupyterLoading = null;

    function cursorPage() {
      if (!editorView) return null;
      const state = editorView.state;
      return pageAtLine(state.doc, state.doc.lineAt(state.selection.main.head).number);
    }

    function setPageLabel(page) {
      pageLabel.textContent = page ? "p. " + page : "";
    }

    // Replace the pane's content, releasing a source view or board it held.
    function setBody(...nodes) {
      if (sourceView) {
        sourceView.destroy();
        sourceView = null;
      }
      if (boardView) {
        boardView.destroy();
        boardView = null;
      }
      for (const b of embeddedBoards) b.destroy();
      embeddedBoards = [];
      body.replaceChildren(...nodes);
    }

    // A .canvas as a read-only, pan/zoom board.
    async function showBoard(path) {
      const mount = document.createElement("div");
      mount.className = "canvas-embed-mount side-pane-canvas";
      setBody(mount);
      try {
        const board = await window.tzaraMountCanvas(mount, rawUrl(path), vault);
        if (mount.isConnected) boardView = board;
        else board.destroy();          // the pane moved on while it loaded
      } catch (e) {
        if (mount.isConnected) showNote("Could not load the canvas \u201c" + path + "\u201d.");
      }
    }

    function frame() {
      return body.querySelector("iframe");
    }

    function pdfFrame(url, page) {
      const f = document.createElement("iframe");
      f.className = "side-pane-frame";
      f.title = "PDF document";
      f.src = pdfPageUrl(url, page);
      return f;
    }

    function image(url) {
      const img = document.createElement("img");
      img.className = "side-pane-image";
      img.alt = "";
      img.src = url;
      return img;
    }

    function goToPage(page) {
      const f = frame();
      if (!f || page === shownPage) return;
      if (followsFragment(f)) f.src = pdfPageUrl(sourceUrl, page);
      else f.replaceWith(pdfFrame(sourceUrl, page));
      shownPage = page;
      setPageLabel(page);
    }

    function showNote(text) {
      const p = document.createElement("p");
      p.className = "side-pane-note";
      p.textContent = text;
      setBody(p);
    }

    // Links open in a new tab, since followed in place they would leave the
    // editor; a click on one to a vault file is taken over (onBodyClick) and
    // opens it in the pane instead. In-page anchors (footnotes, #page-N) stay.
    function retargetLinks(root) {
      for (const a of root.querySelectorAll("a[href]")) {
        if (a.getAttribute("href").startsWith("#")) continue;
        a.target = "_blank";
        a.rel = "noopener";
      }
    }

    // Load jupyter.js once, as this page's kernel client.
    function loadJupyter() {
      if (window.runJupyterCode || jupyterLoading) return;
      window.TZARA_KERNEL_PAGE = "/wiki/" + vault + "/" + encodePath(pagePath);
      jupyterLoading = new Promise((resolve) => {
        const s = document.createElement("script");
        s.src = jupyterScript;
        s.onload = s.onerror = resolve;
        document.head.append(s);
      });
    }

    // Cells of this page run in its kernel; another page's cannot run here.
    function setUpCells(root, runnable) {
      const cells = root.querySelectorAll(".jupyter-cell");
      if (!cells.length) return;
      if (runnable) {
        loadJupyter();
        return;
      }
      for (const b of root.querySelectorAll(".jupyter-button-wrapper button")) {
        b.disabled = true;
        b.title = "Open this page to run its cells";
      }
    }

    // ![[Board.canvas]] embeds, hydrated as the page view does (base.html).
    function mountEmbeddedBoards(root) {
      for (const mount of root.querySelectorAll(".canvas-embed-mount[data-canvas-src]")) {
        window.tzaraMountCanvas(mount, mount.getAttribute("data-canvas-src"), vault)
          .then((board) => {
            if (mount.isConnected) embeddedBoards.push(board);
            else board.destroy();
          })
          .catch(() => { mount.textContent = "Could not load canvas."; });
      }
    }

    // What every rendered view does once its content is in place.
    function finishRender(out, runnable) {
      retargetLinks(out);
      setUpCells(out, runnable);
      mountEmbeddedBoards(out);
      if (window.tzaraRenderMermaid) {
        window.tzaraRenderMermaid(out).then(() => {
          if (view === "preview" && followBox.checked) syncPreview(false);
        }).catch((e) => console.warn("side pane: mermaid", e));
      }
    }

    // Render the buffer into a detached element, then swap it in, so the pane
    // keeps showing the old preview until the new one is ready.
    async function renderPreviewInto() {
      const seq = ++renderSeq;
      const out = document.createElement("div");
      out.className = "side-pane-preview";
      await renderPreview(out, { sourceLines: true });
      if (seq !== renderSeq || view !== "preview" || !open) return false;
      const lines = [], els = [];
      for (const tag of out.querySelectorAll(SOURCE_LINE_SELECTOR)) {
        let el = tag.nextElementSibling;
        while (el && el.matches(SOURCE_LINE_SELECTOR)) el = el.nextElementSibling;
        if (el) { lines.push(Number(tag.dataset.line)); els.push(el); }
      }
      out.querySelectorAll(SOURCE_LINE_SELECTOR).forEach((tag) => tag.remove());
      blockLines = lines;
      blockEls = els;
      setBody(out);
      finishRender(out, true);
      return true;
    }

    // Render another document's markdown as page `documentName` (undefined:
    // this page) into the pane, keeping the old content until it is ready.
    async function renderDocument(markdown, documentName, forView, runnable) {
      const seq = ++renderSeq;
      const out = document.createElement("div");
      out.className = "side-pane-preview";
      await renderPreview(out, { markdown, documentName });
      if (seq !== renderSeq || view !== forView || !open) return;
      setBody(out);
      finishRender(out, runnable);
      landScroll();
    }

    // Markdown or text as a read-only editor: highlighted, wrapped, numbered.
    function showSource(text, lang) {
      const cm = window.CMEditor;
      const host = document.createElement("div");
      host.className = "side-pane-markdown-view";
      setBody(host);
      const dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
      sourceView = new cm.EditorView({
        parent: host,
        state: cm.EditorState.create({
          doc: text,
          extensions: [
            cm.lineNumbers(),
            cm.EditorView.lineWrapping,
            cm.EditorState.readOnly.of(true),
            cm.EditorView.editable.of(false),
            lang === "markdown" ? cm.markdown({ codeLanguages: cm.languages }) : [],
            cm.syntaxHighlighting(cm.defaultHighlightStyle, { fallback: true }),
            dark ? cm.oneDark : [],
            cm.EditorView.theme({
              "&": { height: "100%" },
              ".cm-scroller": { overflow: "auto" },
              ".cm-content, .cm-gutters": { fontFamily: "'Courier New', Courier, monospace" },
            }),
          ],
        }),
      });
      landScroll();
    }

    // After a render: the anchor a link named, else where Back left off.
    function landScroll() {
      const scroller = sourceView ? sourceView.scrollDOM : body;
      if (pendingHash) {
        const el = body.querySelector("#" + CSS.escape(pendingHash));
        if (el) {
          if (el.matches("details")) el.open = true;
          el.scrollIntoView({ block: "start" });
        }
      } else {
        scroller.scrollTop = pendingScroll || 0;
      }
      pendingHash = null;
      pendingScroll = null;
    }

    // Raw text of a vault file, at a revision when given; null when missing.
    async function fetchRaw(path, revision) {
      const qs = revision ? "?revision=" + encodeURIComponent(revision) : "";
      const resp = await fetch(rawUrl(path) + qs);
      return resp.ok ? resp.text() : null;
    }

    function rawUrl(path) {
      return "/raw/" + vault + "/" + encodePath(path);
    }

    // Append the next batch of this page's commits to the revision picker; an
    // "Older revisions" entry (value "") loads the batch after it.
    async function loadRevisions() {
      const qs = revisionCursor ? "?cursor=" + encodeURIComponent(revisionCursor) : "";
      const resp = await fetch("/api/revisions/" + vault + "/" + encodePath(pagePath) + qs);
      const data = resp.ok ? await resp.json() : { commits: [], next_cursor: null };
      for (const o of [...revisionSelect.options]) if (!o.value) o.remove();
      for (const c of data.commits) {
        const o = new Option(c.date_str + " · " + c.message, c.sha);
        o.title = c.short_sha + " by " + c.author;
        revisionSelect.add(o);
      }
      revisionCursor = data.next_cursor;
      if (revisionCursor) revisionSelect.add(new Option("Older revisions…", ""));
    }

    async function showRevision() {
      const sha = revisionSelect.value;
      if (!sha) return;
      shownRevision = sha;
      const text = await fetchRaw(pagePath, sha);
      if (view !== "revision") return;
      if (text === null) showNote("This revision could not be loaded.");
      else if (markdownBox.checked) showSource(text, "markdown");
      else await renderDocument(text, undefined, "revision", true);
    }

    function updateDocButton() {
      docButton.textContent = docPath ? docPath.slice(docPath.lastIndexOf("/") + 1)
                                      : "Choose a page…";
      docButton.title = (docPath ? docPath + " — " : "")
                        + "Choose a page or file (the Mod-P palette)";
    }

    // Show `docPath` in the page view, as its kind allows.
    async function showDoc() {
      updateDocButton();
      markdownToggle.hidden = fileKind(docPath || "") !== "markdown";
      if (!docPath) {
        showNote("Choose a page or file with the button above.");
        return;
      }
      const kind = fileKind(docPath);
      const url = rawUrl(docPath);
      const asPage = "wiki/" + vault + "/" + docPath.replace(/\.[^./]+$/, "");
      if (kind === "canvas") {
        await showBoard(docPath);
      } else if (kind === "pdf") {
        setBody(pdfFrame(url, 1));
      } else if (kind === "image") {
        setBody(image(url));
      } else if (kind === "table") {
        // Tzara's own CSV/TSV embed card, rendered as the file's own page.
        await renderDocument("![[" + docPath.slice(docPath.lastIndexOf("/") + 1) + "]]",
                             asPage, "page", false);
      } else {
        const text = await fetchRaw(docPath);
        if (view !== "page") return;
        if (text === null) showNote("No file “" + docPath + "” in this vault.");
        else if (kind === "text" || markdownBox.checked) showSource(text, kind);
        else await renderDocument(text, asPage, "page", docPath === pagePath + ".md");
      }
    }

    function pickDoc() {
      if (!window.TzaraPalette) return;
      window.TzaraPalette.pickPage({
        placeholder: "Show in the side pane…",
        accept: (path) => fileKind(path) !== null,
        onPick: (path) => navigate({ path, hash: "" }),
      });
    }

    // Where Back returns to from here.
    function snapshot() {
      const scroller = sourceView ? sourceView.scrollDOM : body;
      return { view, docPath, revision: shownRevision, scroll: scroller.scrollTop };
    }

    function pushBack() {
      if (view) backStack.push(snapshot());
      backButton.hidden = !backStack.length;
    }

    // Open a vault file in the page view, remembering where we were.
    function navigate(target) {
      pushBack();
      docPath = target.path;
      pendingHash = target.hash || null;
      show("page");
    }

    function goBack() {
      const prev = backStack.pop();
      backButton.hidden = !backStack.length;
      if (!prev) return;
      docPath = prev.docPath;
      wantedRevision = prev.revision;
      pendingScroll = prev.scroll;
      show(prev.view);
    }

    function onBodyClick(e) {
      if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      const a = e.target.closest("a[href]");
      if (!a || a.getAttribute("href").startsWith("#")) return;
      const target = paneTarget(a.getAttribute("href"), document.baseURI, vault);
      if (!target) return;           // leaves in a new tab (retargetLinks)
      e.preventDefault();
      navigate(target);
    }

    function saveState() {
      try {
        if (!open) {
          localStorage.removeItem(stateKey);
          return;
        }
        localStorage.setItem(stateKey, JSON.stringify({
          view,
          revision: revisionSelect.value || wantedRevision || null,
          page: docPath,
        }));
      } catch (e) { /* storage unavailable: the pane just isn't remembered */ }
    }

    // Reopen the pane as it was left on this page, if it was left open.
    function restore() {
      let state = null;
      try { state = JSON.parse(localStorage.getItem(stateKey)); } catch (e) { /* none */ }
      if (!state || ![...select.options].some((o) => o.value === state.view)) return;
      docPath = state.page || null;
      if (docPath && !fileKind(docPath)) docPath += ".md";
      wantedRevision = state.revision || null;
      view = state.view;
      setOpen(true);
    }

    function applySplit(fraction) {
      split.style.setProperty("--side-pane-left", fraction + "fr");
      split.style.setProperty("--side-pane-right", (1 - fraction) + "fr");
    }

    function saveSplit(fraction) {
      try { localStorage.setItem(SPLIT_KEY, String(fraction)); } catch (e) { /* not kept */ }
    }

    function currentSplit() {
      const v = parseFloat(split.style.getPropertyValue("--side-pane-left"));
      return v > 0 ? v : 0.5;
    }

    // Top of `el` in the pane's scrolled content.
    function paneTop(el) {
      return el.getBoundingClientRect().top - body.getBoundingClientRect().top + body.scrollTop;
    }

    // Keep the preview in step with the editor (as VS Code does): what is at
    // the top of the editor is at the top of the preview, interpolated between
    // the tagged blocks, so the preview moves only when the editor scrolls, and
    // the same way. After a cursor move (`showCursor`) the cursor's block is
    // then brought into view if it is out of sight; not after a plain scroll,
    // which would snap back to a cursor the reader has scrolled away from.
    function syncPreview(showCursor) {
      if (!editorView || !blockEls.length) return;
      const doc = editorView.state.doc;
      const edTops = [0], pvTops = [0];
      blockLines.forEach((line, k) => {
        edTops.push(editorView.lineBlockAt(doc.line(line).from).top);
        pvTops.push(paneTop(blockEls[k]));
      });
      edTops.push(editorView.contentHeight);
      pvTops.push(body.scrollHeight);
      const y = Math.max(0, editorView.scrollDOM.getBoundingClientRect().top
                            - editorView.documentTop);
      let top = mapOffset(y, edTops, pvTops);
      if (showCursor) {
        const k = blockIndexAt(blockLines, doc.lineAt(editorView.state.selection.main.head).number);
        if (k >= 0) {
          const t = pvTops[k + 1];
          const h = Math.min(blockEls[k].offsetHeight, body.clientHeight / 2);
          if (t < top) top = t - CURSOR_MARGIN_PX;
          else if (t + h > top + body.clientHeight) top = t + h - body.clientHeight + CURSOR_MARGIN_PX;
        }
      }
      body.scrollTo({ top: Math.max(0, top) });
    }

    const VIEWS = {
      source: {
        follows: sourceKind === "pdf",
        followDelay() {
          const f = frame();
          return f && followsFragment(f) ? FOLLOW_DELAY_MS.jump : FOLLOW_DELAY_MS.reload;
        },
        render() {
          if (sourceKind === "pdf") {
            shownPage = cursorPage() || 1;
            setBody(pdfFrame(sourceUrl, shownPage));
            setPageLabel(shownPage);
          } else {
            setBody(image(sourceUrl));
          }
        },
        follow() {
          goToPage(cursorPage() || 1);
        },
      },
      preview: {
        follows: true,
        followDelay: () => FOLLOW_DELAY_MS.scroll,
        async render() {
          blockLines = [];
          blockEls = [];
          setBody();
          if (await renderPreviewInto() && followBox.checked) syncPreview(true);
        },
        follow() {
          syncPreview(true);
        },
        scrolled() {
          syncPreview(false);
        },
        async refresh() {
          if (await renderPreviewInto()) syncPreview(true);
        },
      },
      // This page as saved at a commit. Its lines differ from the buffer's, so
      // it does not follow the editor.
      revision: {
        follows: false,
        async render() {
          if (revisionCursor === undefined) {
            showNote("Loading revisions…");
            await loadRevisions();
          }
          if (wantedRevision && [...revisionSelect.options].some((o) => o.value === wantedRevision)) {
            revisionSelect.value = wantedRevision;
          }
          wantedRevision = null;
          if (revisionSelect.value) await showRevision();
          else showNote("This page has no saved revisions.");
        },
      },
      // Any file of this vault the pane can show, for reference while writing.
      page: {
        follows: false,
        render: showDoc,
      },
    };

    function show(name) {
      if (!VIEWS[name]) return;
      clearTimeout(timer);
      clearTimeout(refreshTimer);
      view = name;
      select.value = name;
      follow.hidden = !VIEWS[name].follows;
      revisionSelect.hidden = name !== "revision";
      docButton.hidden = name !== "page";
      markdownToggle.hidden = name !== "revision"
                              && !(name === "page" && fileKind(docPath || "") === "markdown");
      setPageLabel(null);
      shownPage = null;
      VIEWS[name].render();
      saveState();
    }

    function setOpen(on) {
      open = on;
      pane.hidden = !on;
      divider.hidden = !on;
      document.body.classList.toggle("split", on);
      button.setAttribute("aria-pressed", String(on));
      button.dataset.command = on ? "Hide side pane" : "Show side pane";
      if (on) {
        show(view || select.value);
        split.scrollIntoView({ block: "start" });
      } else {
        clearTimeout(timer);
        clearTimeout(refreshTimer);
        setBody();                // unload the viewer
        backStack = [];
        backButton.hidden = true;
        saveState();
      }
      if (editorView) {
        editorView.requestMeasure();
        editorView.focus();
      }
    }

    button.addEventListener("click", () => setOpen(!open));
    select.addEventListener("change", () => {
      const next = select.value;
      pushBack();
      show(next);
      if (next === "page" && !docPath) pickDoc();
    });
    backButton.addEventListener("click", goBack);
    docButton.addEventListener("click", pickDoc);
    markdownBox.addEventListener("change", () => {
      if (open && VIEWS[view]) VIEWS[view].render();
    });
    revisionSelect.addEventListener("change", async () => {
      if (!revisionSelect.value) {            // "Older revisions"
        await loadRevisions();
        revisionSelect.value = shownRevision || "";
        return;
      }
      await showRevision();
      saveState();
    });
    body.addEventListener("click", onBodyClick);
    // Turning following back on catches up: edits made meanwhile re-render.
    followBox.addEventListener("change", () => {
      if (!followBox.checked || !open) return;
      const v = VIEWS[view];
      if (v.refresh) v.refresh();
      else if (v.follow) v.follow();
    });
    pane.querySelector(".side-pane-close").addEventListener("click", () => setOpen(false));

    // The divider: drag (pointer capture keeps the drag over the PDF frame),
    // arrow keys, double-click to reset. The split is kept for every page.
    divider.tabIndex = 0;
    divider.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      divider.setPointerCapture(e.pointerId);
      divider.classList.add("dragging");
    });
    divider.addEventListener("pointermove", (e) => {
      if (!divider.hasPointerCapture(e.pointerId)) return;
      const r = split.getBoundingClientRect();
      applySplit(splitFraction(e.clientX, r.left, r.width));
    });
    const endDrag = (e) => {
      if (!divider.hasPointerCapture(e.pointerId)) return;
      divider.releasePointerCapture(e.pointerId);
      divider.classList.remove("dragging");
      saveSplit(currentSplit());
    };
    divider.addEventListener("pointerup", endDrag);
    divider.addEventListener("pointercancel", endDrag);
    divider.addEventListener("dblclick", () => {
      applySplit(0.5);
      saveSplit(0.5);
    });
    divider.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      const step = e.key === "ArrowLeft" ? -SPLIT_STEP : SPLIT_STEP;
      const f = Math.min(0.8, Math.max(0.2, currentSplit() + step));
      applySplit(f);
      saveSplit(f);
    });
    try {
      const saved = parseFloat(localStorage.getItem(SPLIT_KEY));
      if (saved >= 0.2 && saved <= 0.8) applySplit(saved);
    } catch (e) { /* default split */ }

    const extension = window.CMEditor.EditorView.updateListener.of((update) => {
      if (!open || !followBox.checked) return;
      const v = VIEWS[view];
      if (update.docChanged && v.refresh) {
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(() => v.refresh(), REFRESH_DELAY_MS);
      }
      // A view that refreshes on edit follows after the refresh: until then its
      // line -> element map describes the text before the edit.
      const moved = update.selectionSet || update.docChanged;
      if (v.follows && moved && !(update.docChanged && v.refresh)) {
        clearTimeout(timer);
        timer = setTimeout(() => v.follow(), v.followDelay());
      }
    });

    return {
      extension,
      bind(cm) {
        editorView = cm;
        // Views that track the editor's scroll position, once per frame.
        let pending = 0;
        cm.scrollDOM.addEventListener("scroll", () => {
          if (pending || !open || !followBox.checked || !VIEWS[view].scrolled) return;
          pending = requestAnimationFrame(() => {
            pending = 0;
            if (open && VIEWS[view].scrolled) VIEWS[view].scrolled();
          });
        }, { passive: true });
        restore();
      },
      isOpen: () => open,
      show,
    };
  }

  window.SidePane = { create };
})();
