// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

/* "/" Move Section to Page: the section at the caret moves to the end of another
   page (new or existing), ![[Page#Heading]] takes its place, and links to its
   headings and blocks follow it (POST /api/edit/move-section).

   The server writes the destination and the pages linking to the section. This
   page is the editor's: its change arrives as source_text and is applied as one
   ordinary edit, so it can be undone and is saved with the page. Until then the
   section exists in both pages, and every rewritten link already points at the
   destination, so nothing is broken in between.

   Pure helpers are top-level named functions so app/.test can slice them out.
*/

// The smallest single change turning `a` into `b`: the common prefix and suffix
// stay put, so the caret and scroll position outside the change survive.
function minimalChange(a, b) {
  const max = Math.min(a.length, b.length);
  let from = 0;
  while (from < max && a[from] === b[from]) from++;
  let endA = a.length, endB = b.length;
  while (endA > from && endB > from && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
  return { from, to: endA, insert: b.slice(from, endB) };
}

// "1 page" / "3 pages".
function pagesPhrase(n) {
  return `${n} ${n === 1 ? "page" : "pages"}`;
}

(function () {
  function banner(message, actions) {
    if (window.EditBanner) window.EditBanner.show(message, actions);
    else window.alert(message);
  }

  const dismiss = () => ["Dismiss", () => window.EditBanner && window.EditBanner.hide(),
                         "Dismiss notice"];

  async function post(body) {
    const resp = await fetch("/api/edit/move-section", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  async function moveSection(view) {
    const el = document.querySelector("#editor-container");
    const ds = (el && el.dataset) || {};
    if (ds.stagedRow || ds.revision) {
      banner("Sections can't be moved while reviewing a proposal or an old revision.",
             [dismiss()]);
      return;
    }
    // Text is immutable in CodeMirror: the same object later means no edits since.
    const sent = view.state.doc;
    const request = { vault: ds.vault, source: ds.source, content: sent.toString(),
                      cursor: view.state.selection.main.head };

    let preview;
    try {
      preview = await post({ ...request, dry_run: true });
    } catch (e) {
      banner("Can't move this section: " + e.message, [dismiss()]);
      return;
    }
    const follow = preview.referrer_count
      ? ` Links to it in ${pagesPhrase(preview.referrer_count)} will follow.` : "";
    const destination = window.prompt(
      `Move "${preview.heading}" to which page? (path relative to the vault; an existing `
      + `page gets it at the end)${follow}`, preview.suggested);
    if (destination === null || !destination.trim()) return;

    let result;
    try {
      result = await post({ ...request, destination: destination.trim() });
    } catch (e) {
      banner("Move failed: " + e.message, [dismiss()]);
      return;
    }
    const where = result.dest.replace(/\.md$/i, "");
    const others = result.referrers_updated.length
      ? `; links updated in ${pagesPhrase(result.referrers_updated.length)}` : "";
    const open = ["Open " + where, () => window.open(result.dest_url, "_blank"),
                  "Open destination page"];
    if (view.state.doc !== sent) {
      banner(`Moved "${preview.heading}" to ${where}${others}, but this page was edited `
             + "during the move, so the section is still here. Replace it with "
             + `![[${where}#${preview.heading}]] to finish.`, [open, dismiss()]);
      return;
    }
    const change = minimalChange(request.content, result.source_text);
    view.dispatch({
      changes: change,
      selection: { anchor: change.from },
      userEvent: "input.move",
      scrollIntoView: true,
    });
    view.focus();
    banner(`Moved "${preview.heading}" to ${where}${others}. Save this page to finish.`,
           [open, dismiss()]);
  }

  if (window.EditAssist && window.EditAssist.registerKind) {
    window.EditAssist.registerKind("move_section", (view) => moveSection(view));
  }
})();
