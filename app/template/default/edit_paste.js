// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

/* Paste handling for the /edit/ CodeMirror editor.

     Ctrl+V        URL    [url](url), or [selection](url); no fetch
                          a URL of this wiki: [[link]] (/api/link-for-url)
                   copied text from another page of this wiki: links rebased
                          for this page (/api/edit/rebase-links)
                   image  upload.js queue, embed at the cursor
     Ctrl+Shift+V  text   POST /api/edit/assist smart_paste: a URL becomes
                          [Title](url) + page summary, other text is reformatted;
                          streams as the usual accept/reject proposal
                          (a URL of this wiki is linked as on Ctrl+V; text copied
                          from another page is rebased before it is sent)
                   image  /api/edit/describe-image, then upload (below)
     Ctrl+C / X    CodeMirror's own copy; the selection and its page are also
                   recorded (COPY_RECORD_KEY) so a later paste can rebase links
     "/" menu      kinds registered with EditAssist.registerKind: smart_paste is
                   the Ctrl+Shift+V path via navigator.clipboard; describe_image
                   and transcribe_image put a description, or the image's text as
                   markdown, under an existing embed on the caret's line

   Ctrl+Shift+V only arms: the native paste event delivers the clipboard without
   a permission prompt. Under "paste as plain text" an image-only clipboard fires
   no paste event (or one without files), so SMART_PASTE_FALLBACK_MS after the
   keydown the clipboard is read directly; a paste event for that same keypress
   arriving later is swallowed.

   Images are described before upload: a downscaled copy goes to the model, then
   the original bytes are uploaded under the model's name, so no embed is ever
   renamed. Status and errors are a decoration at the tracked paste point.

   A clipboard carrying any text is treated as text (Word puts an image AND the
   text on it). Pasted images get timestamped names; the server de-duplicates
   (no_overwrite).

   Pure helpers are top-level named functions so app/.test can slice them out.
*/

// Clipboard image MIME -> attachment extension. Restricted to formats the
// server's attachment allowlist accepts, so a paste can't queue a doomed upload.
const PASTE_IMAGE_EXT = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/gif": "gif",
  "image/webp": "webp",
  "image/bmp": "bmp",
  "image/svg+xml": "svg",
};

// Formats sent to the model as-is: doc_ingest.DESCRIBABLE_EXT, the server's gate.
// downscaleForModel re-encodes anything else (BMP, ...) as PNG.
const DESCRIBABLE_MIMES = ["image/png", "image/jpeg", "image/gif", "image/webp"];

// Longest side of the copy sent to the model. Plenty to read a screenshot.
const DESCRIBE_MAX_PX = 1600;

// pasted-YYYYMMDD-HHMMSS.<ext> in local time; null for an unsupported MIME.
function pastedImageName(mime, when) {
  const ext = PASTE_IMAGE_EXT[mime];
  if (!ext) return null;
  const p = (n) => String(n).padStart(2, "0");
  const stamp = `${when.getFullYear()}${p(when.getMonth() + 1)}${p(when.getDate())}`
    + `-${p(when.getHours())}${p(when.getMinutes())}${p(when.getSeconds())}`;
  return `pasted-${stamp}.${ext}`;
}

// A renamed File for an image blob/file, flagged to keep any same-named file.
function pastedImageFile(blob, when) {
  const name = pastedImageName(blob.type, when);
  if (!name) return null;
  const renamed = new File([blob], name, { type: blob.type });
  renamed.noOverwrite = true;
  return renamed;
}

// The pasteable image files on a clipboard. Empty when the clipboard carries text
// (see header) or has no supported image.
function pastedImages(clipboardData, when) {
  if (!clipboardData) return [];
  const types = Array.from(clipboardData.types || []);
  if (types.includes("text/plain") && clipboardData.getData("text/plain")) return [];
  const out = [];
  for (const file of Array.from(clipboardData.files || [])) {
    const renamed = pastedImageFile(file, when);
    if (renamed) out.push(renamed);
  }
  return out;
}

// `file` under the model's name: `<slug>.<same extension>`. The original bytes.
function namedLike(file, slug) {
  const ext = (file.name.split(".").pop() || "png").toLowerCase();
  const renamed = new File([file], `${slug}.${ext}`, { type: file.type });
  renamed.noOverwrite = true;
  return renamed;
}

// The URL when `text` is nothing but one http(s) URL (url_fetch.bare_url).
function bareUrl(text) {
  const t = (text || "").trim();
  return /^https?:\/\/\S+$/i.test(t) ? t : null;
}

// [label](url) with the characters that would end either part early escaped.
function markdownLink(label, url) {
  const text = (label || "").replace(/\s+/g, " ").trim() || url;
  const safe = text.replace(/\\/g, "\\\\").replace(/\[/g, "\\[").replace(/\]/g, "\\]");
  const dest = url.replace(/ /g, "%20").replace(/\(/g, "%28").replace(/\)/g, "%29")
    .replace(/</g, "%3C").replace(/>/g, "%3E");
  return `[${safe}](${dest})`;
}

// The link a pasted URL becomes: over a single-line selection the selection is the
// text ([selected](url)), otherwise the URL labels itself.
function linkForPaste(url, selected) {
  const label = selected && !/\n/.test(selected) && selected.trim() ? selected : url;
  return markdownLink(label, url);
}

// Hosts that name this machine: localhost and 127.0.0.1 are the same server when
// the port matches.
const LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]"];

// {url, path, fragment} when `text` is nothing but a URL of one of this wiki's
// pages (/wiki/ or /edit/ under `origin`, normally location.origin), else null.
function internalWikiUrl(text, origin) {
  const raw = bareUrl(text);
  if (!raw) return null;
  let url, here;
  try { url = new URL(raw); here = new URL(origin); } catch (e) { return null; }
  const same = url.origin === here.origin
    || (LOOPBACK_HOSTS.includes(url.hostname) && LOOPBACK_HOSTS.includes(here.hostname)
        && url.protocol === here.protocol && url.port === here.port);
  if (!same || !/^\/(wiki|edit)\//i.test(url.pathname)) return null;
  let fragment = url.hash.slice(1);
  try { fragment = decodeURIComponent(fragment); } catch (e) { /* kept as written */ }
  return { url: raw, path: url.pathname, fragment };
}

// The link for a URL of this wiki from /api/link-for-url's answer: a wikilink (a
// single-line selection becomes its alias) or, for another vault's page, a markdown
// link labeled by the selection or the page title. null when there is no answer.
function internalLinkForPaste(answer, selected) {
  const label = selected && !/\n/.test(selected) ? selected.trim() : "";
  if (answer && answer.wikilink) {
    return `[[${answer.wikilink}${label ? "|" + label.replace(/[[\]|]/g, "") : ""}]]`;
  }
  if (answer && answer.href) return markdownLink(label || answer.title, answer.href);
  return null;
}

// localStorage key for the last text copied in an editor, with its page: a paste of
// that same text into another page rebases its links. localStorage rather than a
// custom clipboard type, which "paste as plain text" and navigator.clipboard drop;
// it is shared by every tab of this wiki.
const COPY_RECORD_KEY = "tzara.editor.lastCopy";
// Larger copies are not recorded (the server's rebase limit is far above this).
const COPY_RECORD_MAX_CHARS = 200000;

// The copy's origin {vault, source, text} when `record` (the stored JSON) is for
// exactly the pasted `text` and from a page other than `here` ({vault, source}).
function copyOrigin(record, text, here) {
  let meta;
  try { meta = JSON.parse(record || "null"); } catch (e) { return null; }
  if (!meta || meta.v !== 1 || typeof meta.vault !== "string"
      || typeof meta.source !== "string" || typeof meta.text !== "string") return null;
  // The OS clipboard may hand plain text back with CRLF line breaks.
  const pasted = (text || "").replace(/\r\n/g, "\n");
  if (!pasted || meta.text.replace(/\r\n/g, "\n") !== pasted) return null;
  if (meta.vault === here.vault && meta.source === here.source) return null;
  return { vault: meta.vault, source: meta.source, text: pasted };
}

// Whether the caret after `before` (all document text above it) is inside a fenced
// code block.
function inFencedCode(before) {
  const lines = before.split("\n");
  const line = lines.pop();
  const fences = lines.filter((l) => /^\s*(```|~~~)/.test(l)).length;
  return fences % 2 === 1 || /^\s*(```|~~~)/.test(line);
}

// Whether a URL pasted after `before` (all document text above the caret) may be
// turned into a link: not inside a fenced code block or inline code, and not as
// the destination of a link that is already being written ("](", "<", quotes).
function linkPasteAllowed(before) {
  if (inFencedCode(before)) return false;
  const line = before.slice(before.lastIndexOf("\n") + 1);
  if ((line.match(/`/g) || []).length % 2 === 1) return false;
  return !/[(<["']$/.test(line);
}

// Prefix every line with "> " (a blank line becomes a bare ">").
function blockquote(text) {
  return String(text).trim().split(/\r?\n/)
    .map((ln) => (ln.trim() ? "> " + ln : ">")).join("\n");
}

// Text to append after an inserted block so what follows it is not absorbed: a
// non-blank line right under a quote, paragraph or table continues it.
function quoteSeam(following) {
  if (!following) return "";
  if (following.startsWith("\n\n")) return "";
  return following[0] === "\n" ? "\n" : "\n\n";
}

// The size to draw an image at so its longest side is at most `max`.
function fitWithin(width, height, max) {
  const longest = Math.max(width, height);
  if (longest <= max) return { width, height };
  const k = max / longest;
  return { width: Math.max(1, Math.round(width * k)), height: Math.max(1, Math.round(height * k)) };
}

// Every image embed on a line: ![alt](target) and ![[target|size]] / ![[target#x]].
// `from`/`to` are offsets in the line; `target` is as written and `wiki` marks the
// ![[...]] form, which the server resolves Obsidian-style rather than page-relative.
function imageEmbedsIn(line) {
  const found = [];
  const md = /!\[[^\]]*\]\(\s*(<[^>]+>|[^)\s]+)(?:\s+"[^"]*")?\s*\)/g;
  const wiki = /!\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]/g;
  for (let m; (m = md.exec(line));) {
    found.push({ from: m.index, to: m.index + m[0].length,
                 target: m[1].replace(/^<|>$/g, ""), wiki: false });
  }
  for (let m; (m = wiki.exec(line));) {
    found.push({ from: m.index, to: m.index + m[0].length, target: m[1].trim(), wiki: true });
  }
  return found;
}

// The embed the caret (at `col` in the line) is in, else the nearest one.
function embedAtCaret(line, col) {
  const all = imageEmbedsIn(line);
  if (!all.length) return null;
  const gap = (e) => (col < e.from ? e.from - col : col > e.to ? col - e.to : 0);
  return all.reduce((best, e) => (gap(e) < gap(best) ? e : best));
}

// After Ctrl+Shift+V: wait this long for the native paste event before reading
// the clipboard directly (it normally follows the keydown within milliseconds).
const SMART_PASTE_FALLBACK_MS = 250;
// A paste event this soon after the keydown belongs to it: handled as smart paste,
// or swallowed if the fallback already ran. Later ones are ordinary pastes.
const SMART_PASTE_ARM_MS = 1000;
// Lookups that normally answer at once show their "working" marker only past this.
const STATUS_DELAY_MS = 200;
// A link rebase this slow is abandoned: the text goes in as copied.
const REBASE_TIMEOUT_MS = 2000;

function smartPasteArmed(armedAt, now) {
  return armedAt > 0 && now - armedAt <= SMART_PASTE_ARM_MS;
}

// Inline "working" / error marker. Built from the bundle's pieces, so a bundle
// without them just goes without the indicator.
function buildStatusIndicator(cm) {
  const { StateField, StateEffect, Decoration, WidgetType, EditorView } = cm;
  if (!StateField || !StateEffect || !Decoration || !WidgetType
      || !EditorView || !EditorView.decorations) return null;

  const show = StateEffect.define();   // {id, pos, text, kind: "working" | "error"}
  const hide = StateEffect.define();   // id

  class StatusWidget extends WidgetType {
    constructor(id, text, kind) { super(); this.id = id; this.text = text; this.kind = kind; }
    eq(o) { return o.id === this.id && o.text === this.text && o.kind === this.kind; }
    toDOM(view) {
      const wrap = document.createElement("span");
      if (this.kind === "error") {
        // Persistent until clicked: a transient failure is too easy to miss.
        wrap.className = "cm-ai-error cm-paste-status";
        wrap.title = "Click to dismiss";
        wrap.textContent = "✗ " + this.text;
        wrap.addEventListener("mousedown", (e) => {
          e.preventDefault();
          view.dispatch({ effects: hide.of(this.id) });
        });
      } else {
        wrap.className = "cm-ai-working cm-paste-status";
        const spin = document.createElement("span");
        spin.className = "cm-ai-working-spinner";
        const label = document.createElement("span");
        label.textContent = this.text;
        wrap.append(spin, label);
      }
      return wrap;
    }
  }

  const field = StateField.define({
    create: () => Decoration.none,
    update(deco, tr) {
      deco = deco.map(tr.changes);
      for (const e of tr.effects) {
        if (e.is(show)) {
          const v = e.value;
          deco = deco.update({
            filter: (_f, _t, d) => d.spec.statusId !== v.id,
            add: [Decoration.widget({
              widget: new StatusWidget(v.id, v.text, v.kind), side: 1, statusId: v.id,
            }).range(v.pos)],
          });
        } else if (e.is(hide)) {
          deco = deco.update({ filter: (_f, _t, d) => d.spec.statusId !== e.value });
        }
      }
      return deco;
    },
    provide: (f) => EditorView.decorations.from(f),
  });

  return { field, show, hide };
}

// A copy of `blob` fit for the OCR model: at most DESCRIBE_MAX_PX on a side, and a
// format it accepts (PNG for anything else). The original is left untouched. When
// the browser can't decode it the original goes through and the server decides.
async function downscaleForModel(blob) {
  let bitmap;
  try {
    bitmap = await createImageBitmap(blob);
  } catch (e) {
    return blob;
  }
  const size = fitWithin(bitmap.width, bitmap.height, DESCRIBE_MAX_PX);
  const resized = size.width !== bitmap.width || size.height !== bitmap.height;
  if (!resized && DESCRIBABLE_MIMES.includes(blob.type)) {
    if (bitmap.close) bitmap.close();
    return blob;
  }
  const canvas = document.createElement("canvas");
  canvas.width = size.width;
  canvas.height = size.height;
  canvas.getContext("2d").drawImage(bitmap, 0, 0, size.width, size.height);
  if (bitmap.close) bitmap.close();
  const mime = blob.type === "image/jpeg" ? "image/jpeg" : "image/png";
  const out = await new Promise((resolve) => canvas.toBlob(resolve, mime, 0.9));
  return out || blob;
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = () => reject(reader.error || new Error("could not read the image"));
    reader.readAsDataURL(blob);
  });
}

// POST the (downscaled) image to the model; `onStatus(text)` hears what the server
// is doing. Resolves {description, name}, or {markdown} for mode "transcribe";
// rejects with the reason.
async function describeBlob(blob, onStatus, mode = "describe") {
  const resp = await fetch("/api/edit/describe-image", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ image_b64: await blobToBase64(blob), mime: blob.type, mode }),
  });
  if (!resp.ok || !resp.body) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.error || `HTTP ${resp.status}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop();
    for (const line of lines) {
      if (!line.startsWith("data: ")) continue;
      let evt;
      try { evt = JSON.parse(line.slice(6)); } catch (e) { continue; }
      if (evt.status) onStatus(evt.status);
      else if (evt.error) throw new Error(evt.error);
      else if (evt.description) return { description: evt.description, name: evt.name || null };
      else if (evt.markdown) return { markdown: evt.markdown };
    }
  }
  throw new Error("the server stopped answering");
}

(function () {
  // The last Ctrl+Shift+V: {at, fellBack}, or null once a paste event claimed it.
  let arming = null;
  let indicator = null;   // buildStatusIndicator() result, set by extension()
  let statusSeq = 0;

  // Spans a paste is waiting to write into (an insertion point, or an embed to put
  // a quote under). Kept current through later edits by the update listener, so
  // typing meanwhile doesn't misplace the result.
  const tracked = new Set();

  function track(from, to) {
    const region = { from, to };
    tracked.add(region);
    return region;
  }

  function mapRegions(update) {
    if (!update.docChanged) return;
    for (const r of tracked) {
      // Text typed at an edge stays outside the span; an insertion point
      // (from === to) is read from `from`, so typing there lands before the result.
      r.from = update.changes.mapPos(r.from, 1);
      r.to = update.changes.mapPos(r.to, -1);
    }
  }

  // The page being edited: {vault, source} from #editor-container (source is
  // vault-relative and extension-less, as /api/link-targets takes it).
  function editorContext() {
    const el = document.querySelector("#editor-container");
    const data = (el && el.dataset) || {};
    return { vault: data.vault || "", source: data.source || "" };
  }

  function pageOrigin() {
    return typeof location !== "undefined" ? location.origin : "";
  }

  // Where `text` was copied from, when it was copied in an editor of another page.
  function originOf(text) {
    let record = null;
    try { record = localStorage.getItem(COPY_RECORD_KEY); } catch (e) { return null; }
    return copyOrigin(record, text, editorContext());
  }

  function documentName() {
    const input = document.querySelector(
      "form[name='edit_document_form'] input[name='document_name']");
    return input ? input.value : "";
  }

  // A status handle for one job: say(text) updates the marker at `pos()`, fail(text,
  // at?) leaves a persistent error (at `at`, else `pos()`), clear() removes it.
  // No-ops without an indicator.
  function statusFor(view, pos) {
    const id = ++statusSeq;
    const send = (text, kind, at) => {
      if (indicator) {
        view.dispatch({ effects: indicator.show.of({ id, pos: at === undefined ? pos() : at, text, kind }) });
      }
    };
    return {
      say: (text) => send(text, "working"),
      fail: (text, at) => send(text, "error", at),
      clear: () => { if (indicator) view.dispatch({ effects: indicator.hide.of(id) }); },
    };
  }

  // Ctrl+V on a lone URL: a markdown link, synchronously. The selection (if any)
  // becomes the link text.
  function pasteUrlAsLink(view, url) {
    const sel = view.state.selection.main;
    const insert = linkForPaste(url, view.state.doc.sliceString(sel.from, sel.to));
    view.dispatch({
      changes: { from: sel.from, to: sel.to, insert },
      selection: { anchor: sel.from + insert.length },
      userEvent: "input.paste",
      scrollIntoView: true,
    });
  }

  // Write `insert` over a tracked region whose text was `expected` when the paste
  // began; if that text was edited meanwhile, the insert goes after it instead. The
  // caret follows the insert unless it has moved on. Returns the insert's end.
  function placeAt(view, region, expected, insert) {
    tracked.delete(region);
    const from = region.from, to = Math.max(region.from, region.to);
    const at = view.state.doc.sliceString(from, to) === expected ? from : to;
    const head = view.state.selection.main;
    const caretHere = (head.from === from && head.to === to) || (head.empty && head.head === to);
    view.dispatch({
      changes: { from: at, to, insert },
      ...(caretHere ? { selection: { anchor: at + insert.length } } : {}),
      userEvent: "input.paste",
      scrollIntoView: true,
    });
    return at + insert.length;
  }

  // A URL of this wiki: the link /api/link-for-url gives, else [url](url).
  async function pasteInternalLink(view, ref) {
    const sel = view.state.selection.main;
    const selected = view.state.doc.sliceString(sel.from, sel.to);
    const region = track(sel.from, sel.to);
    const status = statusFor(view, () => Math.max(region.from, region.to));
    const slow = setTimeout(() => status.say("Linking…"), STATUS_DELAY_MS);
    let answer = null;
    try {
      const here = editorContext();
      const qs = new URLSearchParams({ vault: here.vault, source: here.source,
                                       path: ref.path, fragment: ref.fragment });
      const resp = await fetch("/api/link-for-url?" + qs.toString());
      if (resp.ok) answer = await resp.json();
    } catch (e) { /* the plain link below */ }
    clearTimeout(slow);
    status.clear();
    placeAt(view, region, selected,
            internalLinkForPaste(answer, selected) || linkForPaste(ref.url, selected));
  }

  // Text copied from another page of this wiki: pasted with its links rewritten to
  // reach the same files from here, in one step. On failure it goes in as copied,
  // with a note saying the links were not adjusted.
  // `origin.text` with its links rewritten for this page: {text, failure}. On failure
  // the text is as copied and `failure` says why.
  async function rebaseText(origin) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), REBASE_TIMEOUT_MS);
    try {
      const here = editorContext();
      const resp = await fetch("/api/edit/rebase-links", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: origin.text, from_vault: origin.vault,
                               from_source: origin.source, vault: here.vault, source: here.source }),
        signal: abort.signal,
      });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok || typeof body.text !== "string") throw new Error(body.error || `HTTP ${resp.status}`);
      return { text: body.text, failure: "" };
    } catch (e) {
      return { text: origin.text, failure: e && e.name === "AbortError"
        ? "the server took too long" : String((e && e.message) || e) };
    } finally {
      clearTimeout(timer);
    }
  }

  async function pasteRebased(view, origin) {
    const sel = view.state.selection.main;
    const selected = view.state.doc.sliceString(sel.from, sel.to);
    const region = track(sel.from, sel.to);
    const status = statusFor(view, () => Math.max(region.from, region.to));
    const slow = setTimeout(() => status.say("Adjusting links…"), STATUS_DELAY_MS);
    const { text, failure } = await rebaseText(origin);
    clearTimeout(slow);
    status.clear();
    const end = placeAt(view, region, selected, text);
    if (failure) status.fail(`Links not adjusted: ${failure}`, end);
  }

  // Clipboard text through the smart_paste command `cmd`: a URL of this wiki is
  // linked directly, and text copied from another page is rebased before it is sent.
  async function smartPasteText(view, cmd, text) {
    const ref = internalWikiUrl(text, pageOrigin());
    if (ref) { pasteInternalLink(view, ref); return; }
    const origin = originOf(text);
    if (origin) {
      const head = view.state.selection.main.head;
      const rebased = await rebaseText(origin);
      if (rebased.failure) {
        statusFor(view, () => head).fail(`Links not adjusted: ${rebased.failure}`);
      }
      text = rebased.text;
    }
    window.EditAssist.run(view, cmd, { clipboard: text });
  }

  // Copy/cut: remember the selection and its page for a later paste (see
  // COPY_RECORD_KEY); CodeMirror still does the copy itself. Only a single non-empty
  // range is recorded - anything else clears the record.
  function rememberCopy(view) {
    try {
      const sel = view.state.selection;
      const here = editorContext();
      const one = !(sel.ranges && sel.ranges.length !== 1) && !sel.main.empty;
      const text = one ? view.state.doc.sliceString(sel.main.from, sel.main.to) : "";
      if (here.vault && text && text.length <= COPY_RECORD_MAX_CHARS) {
        localStorage.setItem(COPY_RECORD_KEY,
          JSON.stringify({ v: 1, vault: here.vault, source: here.source, text }));
      } else {
        localStorage.removeItem(COPY_RECORD_KEY);
      }
    } catch (e) { /* storage unavailable or full: the paste just isn't rebased */ }
    return false;
  }

  // Ctrl+Shift+V / menu on an image: describe a downscaled copy, then upload the
  // original under the model's name and insert embed + quote at the paste point.
  async function smartImage(view, file) {
    if (typeof queueUpload !== "function") return;
    const region = track(view.state.selection.main.head, view.state.selection.main.head);
    const status = statusFor(view, () => region.from);
    status.say("Preparing image…");

    let description = "", name = null, failure = "";
    try {
      const small = await downscaleForModel(file);
      const result = await describeBlob(small, status.say);
      description = result.description;
      name = result.name;
    } catch (e) {
      failure = String((e && e.message) || e);
    }

    // Original bytes, the model's name when it gave one.
    const upload = name ? namedLike(file, name) : file;
    upload.onUploadFailed = (why) => {
      tracked.delete(region);
      status.fail(why);
    };
    upload.placeUpload = (response, setRowText) => {
      tracked.delete(region);
      const doc = view.state.doc;
      const at = Math.min(region.from, doc.length);
      if (!failure) status.clear();
      let insert = response.markdownText;
      if (description) {
        insert += "\n\n" + blockquote(description)
          + quoteSeam(doc.sliceString(at, at + 2));
      }
      const head = view.state.selection.main;
      view.dispatch({
        changes: { from: at, insert },
        // A cursor still sitting at the paste point ends up after what was inserted,
        // as it does after a plain upload; one that moved on is left alone.
        ...(head.empty && head.head === at ? { selection: { anchor: at + insert.length } } : {}),
        userEvent: "input.paste",
        scrollIntoView: true,
      });
      if (failure) {
        // The error sits right after the embed, not at the old paste point.
        status.fail(`Description failed: ${failure}`, at + response.markdownText.length);
        setRowText(` ✓ Upload complete (description failed: ${failure}) `);
      } else {
        setRowText(" ✓ Image saved and described ");
      }
    };
    status.say("Saving image…");
    queueUpload(upload);
  }

  // "/" Describe / Transcribe Image at Cursor: the image embed on the caret's line
  // (or nearest to the caret) gets a blockquoted description (mode "describe"), or
  // its text as markdown ("transcribe"), under its line. For images already in the
  // document; the file is left as it is.
  async function imageAtCursor(view, mode) {
    const head = view.state.selection.main.head;
    const line = view.state.doc.lineAt(head);
    const embed = embedAtCaret(line.text, head - line.from);
    if (!embed) {
      statusFor(view, () => head).fail(`No image on this line to ${mode}.`);
      return;
    }
    const expected = line.text.slice(embed.from, embed.to);
    const region = track(line.from + embed.from, line.from + embed.to);
    const status = statusFor(view, () => region.to);
    status.say("Loading image…");

    let block = "", failure = "";
    try {
      const url = "/api/edit/embed-image?document_name=" + encodeURIComponent(documentName())
        + "&target=" + encodeURIComponent(embed.target) + (embed.wiki ? "&wiki=1" : "");
      const resp = await fetch(url);
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body.error || `HTTP ${resp.status}`);
      }
      status.say("Preparing image…");
      const small = await downscaleForModel(await resp.blob());
      const result = await describeBlob(small, status.say, mode);
      block = mode === "transcribe" ? result.markdown.trim() : blockquote(result.description);
    } catch (e) {
      failure = String((e && e.message) || e);
    }

    tracked.delete(region);
    const doc = view.state.doc;
    if (failure) {
      status.fail(`${mode === "transcribe" ? "Transcription" : "Description"} failed: ${failure}`);
      return;
    }
    if (doc.sliceString(region.from, region.to) !== expected) {
      status.fail("The image was edited, so nothing was inserted.");
      return;
    }
    status.clear();
    const eol = doc.lineAt(region.to).to;
    view.dispatch({
      changes: { from: eol, insert: "\n\n" + block + quoteSeam(doc.sliceString(eol, eol + 2)) },
      userEvent: "input.paste",
    });
  }

  // The server's command object (EditAssist's loaded registry), or null.
  function assistCommand(id) {
    const ea = window.EditAssist;
    return ea && ea.command ? ea.command(id) : null;
  }

  // The smart_paste kind: what Ctrl+Shift+V does, reading the clipboard directly
  // (there is no paste event to take it from). `cmd` is the server command that
  // receives text: smart_paste, or smart_paste_summary from the menu.
  async function smartPasteFromClipboard(view, cmd = assistCommand("smart_paste")) {
    let text = "", image = null;
    try {
      if (navigator.clipboard.read) {
        for (const item of await navigator.clipboard.read()) {
          if (item.types.includes("text/plain")) {
            text = await (await item.getType("text/plain")).text();
          }
          const mime = item.types.find((t) => PASTE_IMAGE_EXT[t]);
          if (mime && !image) image = await item.getType(mime);
        }
      } else {
        text = await navigator.clipboard.readText();
      }
    } catch (e) {
      try { text = await navigator.clipboard.readText(); } catch (e2) { /* withheld */ }
    }
    if (!text && image) {
      const file = pastedImageFile(image, new Date());
      if (file) { smartImage(view, file); return; }
    }
    if (!cmd) {
      const head = view.state.selection.main.head;
      statusFor(view, () => head).fail("Smart paste isn't available.");
      return;
    }
    // An empty clipboard still goes to the server, which explains it in place.
    smartPasteText(view, cmd, text);
  }

  function extension() {
    const cm = window.CMEditor;
    if (!cm || !cm.EditorView || !cm.EditorView.domEventHandlers
        || !cm.EditorView.updateListener || !cm.keymap || !cm.Prec) {
      console.warn("edit_paste: CodeMirror bundle lacks paste support - disabled");
      return [];
    }
    indicator = buildStatusIndicator(cm);
    // Called by edit.html once every editor script has loaded, so EditAssist exists.
    if (window.EditAssist && window.EditAssist.registerKind) {
      window.EditAssist.registerKind("smart_paste", (view, cmd) => smartPasteFromClipboard(view, cmd));
      window.EditAssist.registerKind("describe_image", (view) => imageAtCursor(view, "describe"));
      window.EditAssist.registerKind("transcribe_image", (view) => imageAtCursor(view, "transcribe"));
    }
    return [
      ...(indicator ? [indicator.field] : []),
      cm.Prec.high(cm.keymap.of([
        // Arm only: returning false leaves the key to the browser's paste event.
        { key: "Mod-Shift-v", run(view) {
          const mine = { at: Date.now(), fellBack: false };
          arming = mine;
          setTimeout(() => {
            if (arming === mine) {
              mine.fellBack = true;
              smartPasteFromClipboard(view);
            }
          }, SMART_PASTE_FALLBACK_MS);
          return false;
        } },
      ])),
      cm.EditorView.updateListener.of(mapRegions),
      cm.EditorView.domEventHandlers({
        paste(event, view) {
          const claimed = arming;
          arming = null;
          const armed = !!claimed && smartPasteArmed(claimed.at, Date.now());
          if (armed && claimed.fellBack) {
            // Late paste event for a keypress the fallback already handled.
            event.preventDefault();
            return true;
          }
          const data = event.clipboardData;
          const text = data ? data.getData("text/plain") : "";
          const images = pastedImages(data, new Date());

          if (armed) {
            if (text) {
              const cmd = assistCommand("smart_paste");
              const ref = internalWikiUrl(text, pageOrigin());
              // No command list: leave the browser's plain-text paste to happen.
              if (!cmd && !ref) return false;
              event.preventDefault();
              if (ref) pasteInternalLink(view, ref);
              else smartPasteText(view, cmd, text);
              return true;
            }
            if (images.length) {
              event.preventDefault();
              for (const file of images) smartImage(view, file);
              return true;
            }
            // A paste event with nothing usable in it (the browser dropped an
            // image): read the clipboard directly instead.
            event.preventDefault();
            smartPasteFromClipboard(view);
            return true;
          }

          const before = view.state.doc.sliceString(0, view.state.selection.main.from);
          const url = bareUrl(text);
          if (url && linkPasteAllowed(before)) {
            event.preventDefault();
            const ref = internalWikiUrl(text, pageOrigin());
            if (ref) pasteInternalLink(view, ref);
            else pasteUrlAsLink(view, url);
            return true;
          }
          const origin = originOf(text);
          if (origin && !inFencedCode(before)) {
            event.preventDefault();
            pasteRebased(view, origin);
            return true;
          }
          if (images.length && typeof queueUpload === "function") {
            event.preventDefault();
            for (const file of images) queueUpload(file);
            return true;
          }
          return false;
        },
        copy(event, view) { return rememberCopy(view); },
        cut(event, view) { return rememberCopy(view); },
      }),
    ];
  }

  // `_indicator` is for app/.test/test_edit_paste.js.
  window.EditPaste = { extension, get _indicator() { return indicator; } };
})();
