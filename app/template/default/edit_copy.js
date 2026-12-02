// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

/* "/" menu Copy group: copies taken from the buffer at the caret and written to
   the clipboard. The page is never changed, and the copy record edit_paste.js
   keeps for rebasing pasted links is left alone.

     Link to this section  POST /api/edit/section-link -> the section's /wiki/ URL
                           as text/plain, plus an <a> as text/html. Ctrl+V of that
                           URL in an editor here makes [[page#Heading]]
                           (/api/link-for-url), so the link text suits whichever
                           page it lands in.
     Table as TSV / CSV    the table the caret is in, cells as plain text
     Code block contents   the fenced block the caret is in, without its fences

   A clipboard write needs a recent click or keypress. Choosing from the menu is
   one, and the only wait before writing (the link's local fetch) is far inside
   the window browsers allow.

   Pure helpers are top-level named functions so app/.test can slice them out.
*/

// Whether `line` has a pipe that isn't escaped - the mark of a table row.
function isTableRow(line) {
  return /(^|[^\\])\|/.test(line);
}

// Whether `line` is a table's delimiter row, like | --- | :-: | ---: |
function isDelimiterRow(line) {
  return /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(line);
}

// The cells of one table row, split on unescaped pipes and trimmed. The empty
// edge cells a leading or trailing pipe leaves behind are not cells.
function splitTableRow(line) {
  const cells = [];
  let cell = "";
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (c === "\\" && i + 1 < line.length) {
      cell += c + line[i + 1];
      i++;
    } else if (c === "|") {
      cells.push(cell);
      cell = "";
    } else {
      cell += c;
    }
  }
  cells.push(cell);
  if (cells.length > 1 && !cells[0].trim()) cells.shift();
  if (cells.length > 1 && !cells[cells.length - 1].trim()) cells.pop();
  return cells.map((s) => s.trim());
}

// A table cell's markdown as the plain text a spreadsheet should get: links and
// images become their text, emphasis and code marks and HTML tags go, escapes
// are undone. Underscores inside words (snake_case) are left alone.
function cellText(md) {
  let s = String(md);
  s = s.replace(/<br\s*\/?>/gi, " ");
  s = s.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1");
  s = s.replace(/!?\[\[([^\]|]*)(?:\|([^\]]*))?\]\]/g,
                (m, target, alias) => (alias || target).replace(/\\$/, "").trim());
  s = s.replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
  s = s.replace(/`([^`]*)`/g, "$1");
  s = s.replace(/(\*\*|~~|==)(.+?)\1/g, "$2");
  s = s.replace(/(^|\W)__(?!\s)(.+?)__(?!\w)/g, "$1$2");
  s = s.replace(/(^|[^\w*])\*(?!\s)([^*]+?)\*(?![\w*])/g, "$1$2");
  s = s.replace(/(^|\W)_(?!\s)([^_]+?)_(?!\w)/g, "$1$2");
  s = s.replace(/<\/?[A-Za-z][^>]*>/g, "");
  s = s.replace(/\\([\\`*_{}[\]()#+\-.!|~=<>])/g, "$1");
  return s.replace(/\s+/g, " ").trim();
}

// The table the caret (offset `pos` in `docText`) is in, as rows of plain-text
// cells - header first, delimiter row dropped - or null. A table is a header
// row, a delimiter row with as many cells, and the pipe rows under them; a line
// of text directly above the header is not part of it.
function tableAt(docText, pos) {
  const lines = String(docText).split("\n");
  let at = 0;
  let offset = 0;
  while (at < lines.length - 1 && offset + lines[at].length < pos) {
    offset += lines[at].length + 1;
    at++;
  }
  if (!isTableRow(lines[at])) return null;
  let first = at;
  let last = at;
  while (first > 0 && isTableRow(lines[first - 1])) first--;
  while (last < lines.length - 1 && isTableRow(lines[last + 1])) last++;
  let delim = -1;
  for (let i = first + 1; i <= last; i++) {
    if (isDelimiterRow(lines[i])) { delim = i; break; }
  }
  if (delim < 0 || at < delim - 1) return null;
  const header = splitTableRow(lines[delim - 1]);
  if (header.length !== splitTableRow(lines[delim]).length) return null;
  return [header, ...lines.slice(delim + 1, last + 1).map(splitTableRow)]
    .map((row) => row.map(cellText));
}

// Rows of cells as tab-separated text: what Excel, Sheets and
// pandas.read_clipboard() split into cells.
function toTSV(rows) {
  return rows.map((row) => row.map((c) => c.replace(/[\t\r\n]+/g, " ")).join("\t")).join("\n");
}

// Rows of cells as RFC 4180 CSV.
function toCSV(rows) {
  const field = (c) => (/[",\r\n]/.test(c) || c !== c.trim())
    ? '"' + c.replace(/"/g, '""') + '"'
    : c;
  return rows.map((row) => row.map(field).join(",")).join("\r\n");
}

// The code in a fenced block's text (opening fence line first), or null if it
// doesn't open with a fence. The fence lines go, and so does up to the opener's
// indentation on each line, so a fence inside a list item comes out flush left.
function fenceBody(blockText) {
  const lines = String(blockText).replace(/\r\n/g, "\n").split("\n");
  const open = /^([ \t]*)(`{3,}|~{3,})/.exec(lines[0]);
  if (!open) return null;
  const indent = open[1].length;
  const marker = open[2];
  let body = lines.slice(1);
  const close = new RegExp("^[ \\t]*\\" + marker[0] + "{" + marker.length + ",}[ \\t]*$");
  if (body.length && close.test(body[body.length - 1])) {
    body = body.slice(0, -1);
  } else if (body.length && body[body.length - 1] === "") {
    body = body.slice(0, -1);       // an unclosed fence ends at the buffer's last newline
  }
  return body.map((line) => {
    let k = 0;
    while (k < indent && (line[k] === " " || line[k] === "\t")) k++;
    return line.slice(k);
  }).join("\n");
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

(function () {
  // How long a "Copied ..." confirmation stays up.
  const CONFIRM_MS = 3000;
  const REFUSED = "The browser refused clipboard access, so nothing was copied.";

  const dismiss = () => ["Dismiss", () => window.EditBanner && window.EditBanner.hide(),
                         "Dismiss notice"];

  function done(message) {
    if (window.EditBanner) window.EditBanner.show(message, [], undefined, CONFIRM_MS);
  }

  function fail(message) {
    if (window.EditBanner) window.EditBanner.show(message, [dismiss()]);
    else window.alert(message);
  }

  // Write `plain` (and `html`, when given) to the clipboard; true on success.
  async function writeClipboard(plain, html) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        if (html && window.ClipboardItem && navigator.clipboard.write) {
          await navigator.clipboard.write([new ClipboardItem({
            "text/plain": new Blob([plain], { type: "text/plain" }),
            "text/html": new Blob([html], { type: "text/html" }),
          })]);
        } else {
          await navigator.clipboard.writeText(plain);
        }
        return true;
      } catch (e) { /* refused or unsupported: try the legacy path */ }
    }
    // Plain http from another machine has no navigator.clipboard. execCommand
    // fires a copy event at the editor: take it in the capture phase, or
    // CodeMirror's own copy handler would replace this with the selection.
    const onCopy = (e) => {
      e.clipboardData.setData("text/plain", plain);
      if (html) e.clipboardData.setData("text/html", html);
      e.preventDefault();
      e.stopImmediatePropagation();
    };
    document.addEventListener("copy", onCopy, true);
    try {
      return document.execCommand("copy");
    } catch (e) {
      return false;
    } finally {
      document.removeEventListener("copy", onCopy, true);
    }
  }

  function documentName() {
    const input = document.querySelector(
      "form[name='edit_document_form'] input[name='document_name']");
    return input ? input.value : "";
  }

  async function copyLink(view) {
    let link;
    try {
      const resp = await fetch("/api/edit/section-link", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          document_name: documentName(),
          content: view.state.doc.toString(),
          cursor: view.state.selection.main.head,
        }),
      });
      link = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(link.error || `HTTP ${resp.status}`);
    } catch (e) {
      fail("Can't copy a link: " + e.message);
      return;
    }
    const url = new URL(link.url, window.location.origin).href;
    const label = link.heading ? `${link.title} › ${link.heading}` : link.title;
    if (!await writeClipboard(url, `<a href="${escapeHtml(url)}">${escapeHtml(label)}</a>`)) {
      fail(REFUSED);
      return;
    }
    done(link.heading ? `Copied a link to “${link.heading}”.` : "Copied a link to this page.");
  }

  function fenceAt(text, head) {
    const ea = window.EditAssist;
    return ea && ea.fenceAround ? ea.fenceAround(text, head) : null;
  }

  async function copyTable(view, cmd) {
    const text = view.state.doc.toString();
    const head = view.state.selection.main.head;
    // A table inside a code fence is code, not a table.
    const rows = fenceAt(text, head) ? null : tableAt(text, head);
    if (!rows) {
      fail("The caret isn't in a table.");
      return;
    }
    const csv = cmd && cmd.id === "copy_table_csv";
    if (!await writeClipboard(csv ? toCSV(rows) : toTSV(rows))) {
      fail(REFUSED);
      return;
    }
    const body = rows.length - 1;
    done(`Copied the table as ${csv ? "CSV" : "TSV"} (header + ${body} ${body === 1 ? "row" : "rows"}).`);
  }

  async function copyCode(view) {
    const text = view.state.doc.toString();
    const fence = fenceAt(text, view.state.selection.main.head);
    const code = fence ? fenceBody(text.slice(fence.from, fence.to)) : null;
    if (code === null) {
      fail("The caret isn't in a fenced code block.");
      return;
    }
    if (!code.trim()) {
      fail("That code block is empty.");
      return;
    }
    if (!await writeClipboard(code)) {
      fail(REFUSED);
      return;
    }
    const n = code.split("\n").length;
    done(`Copied the code block (${n} ${n === 1 ? "line" : "lines"}).`);
  }

  if (window.EditAssist && window.EditAssist.registerKind) {
    window.EditAssist.registerKind("copy_link", (view) => copyLink(view));
    window.EditAssist.registerKind("copy_table", (view, cmd) => copyTable(view, cmd));
    window.EditAssist.registerKind("copy_code", (view) => copyCode(view));
  }
})();
