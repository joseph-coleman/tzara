// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

/* Read-only canvas views: window.tzaraMountCanvas(mount, src, vault) fetches the
   .canvas JSON at `src` and mounts it into `mount` as a pan/zoom TzaraCanvas
   that cannot be edited. Shared by inline ![[Board.canvas]] embeds (base.html)
   and the editor's side pane (side_pane.js), so a board looks and behaves the
   same in both. tzara-canvas.js is loaded from beside this file on first use.
   The mount's theme comes from _canvas_theme.html, keyed to .canvas-embed-mount.
   Resolves to the TzaraCanvas (its destroy() releases it); rejects when the
   board can't be loaded.
*/
(function () {
  const LIBRARY = document.currentScript.src.replace(/[^/]+$/, "tzara-canvas.js");
  let loading = null;

  function loadLibrary() {
    if (window.TzaraCanvas) return Promise.resolve();
    if (!loading) {
      loading = new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = LIBRARY;
        s.onload = resolve;
        s.onerror = () => reject(new Error("tzara-canvas.js failed to load"));
        document.head.append(s);
      });
    }
    return loading;
  }

  window.tzaraMountCanvas = async function (mount, src, vault) {
    const [data] = await Promise.all([
      fetch(src).then((r) => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      }),
      loadLibrary(),
    ]);

    // Pan/zoom but never editable: readOnly disables every edit permission
    // while leaving the non-mutating perms (pan, zoom, select) live. Under
    // readOnly the canvas toolbar is left visible and renders ONLY zoom-in /
    // zoom-out / reset -- every other built-in button is gated on not-readOnly
    // (see TzaraCanvas docs). We pin it bottom-right + vertical. The node/edge
    // toolbars stay hidden (they're selection-driven editing chrome).
    const canvas = new TzaraCanvas.Canvas(mount, data, {
      readOnly: true,
      toolbars: {
        canvas: { position: "bottom-right", orientation: "vertical" },
        node: { hidden: true },
        edge: { hidden: true },
      },
      // Link nodes show their page, as in the canvas editor (canvas.html): the
      // board is the author's own. The library still limits embeds to http(s)
      // and sandboxes the iframe.
      allowEmbeds: true,
      createNodeOnDrop: false,
      showGrid: false,
      snapToGrid: false,
      nodeAlignment: false,
      backgroundColor: "var(--bg-color)",
      // Vault scopes /raw links for any images/files referenced inside the canvas.
      resolveFile: (path) => "/raw/" + vault + "/" + String(path || "").replace(/^\/+/, ""),
      convertMarkdown: async (md, path) => {
        const fd = new FormData();
        fd.append("markdown", md);
        // Carry the canvas's vault (and, for a file node, its source path) so
        // /api/markdown/ resolves wikilinks in THIS vault and emits
        // /wiki/{vault}/ hrefs. Without a document_name the server falls back
        // to the default vault.
        const rel = String(path || "").replace(/^\/+/, "");
        fd.append("document_name", "wiki/" + vault + "/" + rel);
        const r = await fetch("/api/markdown/", { method: "POST", body: fd });
        return await r.text();
      },
    });
    canvas.defaultNodeStyle({
      borderRadius: "8px",
      fontFamily: 'Helvetica, Arial, system-ui, "Segoe UI", Roboto, sans-serif',
    });

    // The built-in 'reset' button resets zoom to 100% and centers, which isn't
    // "fit to view". Swap it for a real fit-all button so the trio reads
    // zoom-in / zoom-out / fit (matches the /graph "fit" control, which also
    // calls camera.fitAll).
    const cbar = canvas.ui.toolbar.canvas;
    cbar.removeButton("reset");
    cbar.addButton({
      key: "fit",
      emoji: "\u{1F3AF}",
      title: "Fit to view",
      onClick: ({ canvas: c }) => { try { c.camera.fitAll({ padding: 40 }); } catch (e) { /* no-op */ } },
    }, { after: "zoomOut" });

    // Frame the whole board within the mount.
    try { canvas.camera.fitAll({ padding: 40 }); } catch (e) { /* no-op */ }
    return canvas;
  };
})();
