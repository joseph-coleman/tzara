// Copyright (C) 2026 Joseph E. Coleman
// This file is part of Tzara, licensed under the GNU Affero General
// Public License v3.0 or later. See LICENSE.txt.
// SPDX-License-Identifier: AGPL-3.0-or-later

// jupyter.js - Jupyter cell execution with ipywidget support

(function() {
    'use strict';

    // ===== Page-level persistent WebSocket =====
    let pageSocket = null;
    let socketReady = null; // Promise that resolves when connected
    const pendingExecutions = {}; // cell_id -> {button, outputArea, originalText}

    // ===== CodeMirror instance tracking =====
    const cmInstances = new Map(); // container element → { view, cmContainer, themeComp }
    const cmDarkQuery = window.matchMedia("(prefers-color-scheme: dark)");
    function cmGetTheme() {
        return (typeof CMEditor !== 'undefined' && cmDarkQuery.matches)
            ? CMEditor.oneDark
            : (typeof CMEditor !== 'undefined' ? CMEditor.EditorView.baseTheme({}) : null);
    }
    cmDarkQuery.addEventListener("change", () => {
        if (typeof CMEditor === 'undefined') return;
        for (const { view, themeComp } of cmInstances.values()) {
            view.dispatch({ effects: themeComp.reconfigure(cmGetTheme()) });
        }
    });

    // ===== HTML Script Execution Helper =====
    // Scripts inserted via insertAdjacentHTML don't execute.
    // This function activates them by cloning into fresh <script> elements.
    // External scripts (with src) are loaded sequentially so that later
    // inline scripts can depend on them (e.g. Plotly CDN then Plotly.newPlot).
    function activateScripts(container) {
        var scripts = Array.from(container.querySelectorAll('script:not([data-activated])'));
        if (scripts.length === 0) return;
        function processNext(index) {
            if (index >= scripts.length) return;
            var oldScript = scripts[index];
            oldScript.setAttribute('data-activated', '1');
            var newScript = document.createElement('script');
            for (var j = 0; j < oldScript.attributes.length; j++) {
                newScript.setAttribute(oldScript.attributes[j].name, oldScript.attributes[j].value);
            }
            newScript.textContent = oldScript.textContent;
            if (newScript.src) {
                newScript.onload = function() { processNext(index + 1); };
                newScript.onerror = function() { processNext(index + 1); };
            }
            oldScript.parentNode.replaceChild(newScript, oldScript);
            if (!newScript.src) {
                processNext(index + 1);
            }
        }
        // mpld3 output is not self-contained: its inline script fetches d3 +
        // mpld3 from external CDNs at render time (fragile, breaks offline and
        // when the version-locked CDN .js lags PyPI). Detect it and make sure
        // the vendored libs are global first, so mpld3's loader takes its
        // synchronous "already loaded" fast path instead of hitting the network.
        var needsMpld3 = scripts.some(function(s) {
            return s.textContent && s.textContent.indexOf('mpld3.draw_figure') !== -1;
        }) && !(window.mpld3 && window.mpld3._mpld3IsLoaded);
        if (needsMpld3) { ensureMpld3Loaded().then(function() { processNext(0); }); return; }
        processNext(0);
    }

    // ===== Terminal-style stream output (ANSI SGR + \r overwrite) =====
    // Consecutive stream chunks share one <pre>; any other output ends the run,
    // so a later chunk starts a fresh <pre> and cursor motion never reaches back
    // across a display_data. Text is only ever placed via textContent.
    var STREAM_TOKEN_RE = /\x1b\[([0-9;?]*)([@-~])|\x1b[^\[]?|[\r\n]|[^\x1b\r\n]+/g;
    var STREAM_PARTIAL_RE = /\x1b(\[[0-9;?]*)?$/;

    function applySgr(style, params) {
        var p = params === "" ? [0] : params.split(";").map(function(n) { return parseInt(n, 10) || 0; });
        for (var i = 0; i < p.length; i++) {
            var n = p[i];
            if (n === 0) { style.fg = style.bg = null; style.bold = style.dim = style.italic = style.underline = false; }
            else if (n === 1) style.bold = true;
            else if (n === 2) style.dim = true;
            else if (n === 3) style.italic = true;
            else if (n === 4) style.underline = true;
            else if (n === 22) style.bold = style.dim = false;
            else if (n === 23) style.italic = false;
            else if (n === 24) style.underline = false;
            else if (n >= 30 && n <= 37) style.fg = n - 30;
            else if (n >= 90 && n <= 97) style.fg = n - 90 + 8;
            else if (n === 39) style.fg = null;
            else if (n >= 40 && n <= 47) style.bg = n - 40;
            else if (n >= 100 && n <= 107) style.bg = n - 100 + 8;
            else if (n === 49) style.bg = null;
            else if (n === 38 || n === 48) i += (p[i + 1] === 5) ? 2 : (p[i + 1] === 2 ? 4 : 0); // extended color: skip
        }
    }

    function styleClasses(s) {
        var c = [];
        if (s.fg !== null) c.push("ansi-fg-" + s.fg);
        if (s.bg !== null) c.push("ansi-bg-" + s.bg);
        if (s.bold) c.push("ansi-bold");
        if (s.dim) c.push("ansi-dim");
        if (s.italic) c.push("ansi-italic");
        if (s.underline) c.push("ansi-underline");
        return c.join(" ");
    }

    function renderStreamLine(el, cells) {
        el.textContent = "";
        var i = 0;
        while (i < cells.length) {
            var cls = cells[i].s, text = "";
            while (i < cells.length && cells[i].s === cls) text += cells[i++].c;
            if (cls) {
                var span = document.createElement("span");
                span.className = cls;
                span.textContent = text;
                el.appendChild(span);
            } else {
                el.appendChild(document.createTextNode(text));
            }
        }
    }

    // Full traceback (ANSI-colored by IPython); falls back to name + message.
    function errorText(c) {
        if (c.traceback && c.traceback.length) return c.traceback.join("\n");
        return (c.ename ? c.ename + ": " : "") + (c.evalue || "");
    }

    // text/plain result: literal text in a <pre>, never parsed as markup.
    function appendPlainText(container, text) {
        var pre = document.createElement("pre");
        pre.textContent = text;
        container.appendChild(pre);
    }

    // Widget text (descriptions, Label, HTMLMath): optional HTML, and \( \)
    // / \[ \] math typeset through math.js. No $ delimiters: they collide
    // with currency (the page-wide config avoids them for the same reason).
    // Skips the rewrite (and re-typesetting) when nothing changed.
    function setWidgetText(target, text, allowHtml) {
        var key = (allowHtml ? "h:" : "t:") + text;
        if (target._widgetText === key) return;
        target._widgetText = key;
        if (allowHtml) target.innerHTML = text;
        else target.textContent = text;
        if (text.indexOf("\\(") !== -1 || text.indexOf("\\[") !== -1) renderMathIn(target);
    }

    function insertHtmlOutput(target, html) {
        target.insertAdjacentHTML('beforeend', html);
        activateScripts(target);
        renderMathIn(target);
    }

    // display(..., display_id=...) output gets a wrapper so update_display_data
    // can replace it in place, wherever on the page it is.
    function displayTarget(container, displayId) {
        if (!displayId) return container;
        var wrap = document.createElement("div");
        wrap.className = "jupyter-display";
        wrap.dataset.displayId = displayId;
        container.appendChild(wrap);
        return wrap;
    }

    function updateDisplays(displayId, fill) {
        var targets = document.querySelectorAll(
            '.jupyter-display[data-display-id="' + CSS.escape(displayId) + '"]');
        for (var i = 0; i < targets.length; i++) {
            targets[i].innerHTML = "";
            fill(targets[i]);
        }
    }

    function appendStreamText(container, text, streamName) {
        streamName = (streamName === "stderr" || streamName === "error") ? streamName : "stdout";
        var pre = container.lastElementChild;
        if (!pre || !pre._term || pre._term.name !== streamName) {
            pre = document.createElement("pre");
            pre.className = "jupyter-stream jupyter-stream-" + streamName;
            pre._term = {
                name: streamName, lines: [[]], row: 0, col: 0, pending: "",
                style: { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false }
            };
            container.appendChild(pre);
        }
        var t = pre._term, dirty = {};

        function line(r) { while (t.lines.length <= r) t.lines.push([]); return t.lines[r]; }

        text = t.pending + (text || "");
        t.pending = "";
        var partial = STREAM_PARTIAL_RE.exec(text);
        if (partial) { t.pending = partial[0]; text = text.slice(0, partial.index); }

        var m;
        STREAM_TOKEN_RE.lastIndex = 0;
        while ((m = STREAM_TOKEN_RE.exec(text)) !== null) {
            var tok = m[0];
            if (m[2] !== undefined) {
                var n = parseInt(m[1], 10);
                var arg = isNaN(n) ? 1 : n;
                switch (m[2]) {
                    case "m": applySgr(t.style, m[1]); break;
                    case "K": {
                        var cells = line(t.row);
                        var mode = isNaN(n) ? 0 : n;
                        if (mode === 0) cells.length = Math.min(cells.length, t.col);
                        else if (mode === 1) for (var k = 0; k < Math.min(t.col, cells.length); k++) cells[k] = { c: " ", s: "" };
                        else cells.length = 0;
                        dirty[t.row] = true;
                        break;
                    }
                    case "A": t.row = Math.max(0, t.row - arg); break;
                    case "B": t.row += arg; line(t.row); break;
                    case "C": t.col += arg; break;
                    case "D": t.col = Math.max(0, t.col - arg); break;
                    case "G": t.col = Math.max(0, arg - 1); break;
                    case "J":
                        if (n === 2 || n === 3) { t.lines = [[]]; t.row = t.col = 0; pre.textContent = ""; dirty[0] = true; }
                        break;
                    default: break; // modes (?25l/h) and other CSI sequences are dropped
                }
            } else if (tok === "\n") {
                t.row++; t.col = 0; line(t.row);
                dirty[t.row] = true;
            } else if (tok === "\r") {
                t.col = 0;
            } else if (tok.charCodeAt(0) !== 27) {
                var cells2 = line(t.row), cls = styleClasses(t.style);
                while (cells2.length < t.col) cells2.push({ c: " ", s: "" });
                for (var j = 0; j < tok.length; j++) cells2[t.col++] = { c: tok[j], s: cls };
                dirty[t.row] = true;
            }
        }

        while (pre.children.length < t.lines.length) {
            var div = document.createElement("span");
            div.className = "jupyter-line";
            pre.appendChild(div);
        }
        for (var r in dirty) {
            if (!pre.children[r]) continue;
            renderStreamLine(pre.children[r], t.lines[r] || []);
            // KaTeX skips <pre> descendants but not the root it is handed, so
            // typeset per line span.
            if (pre.children[r].textContent.indexOf("\\(") !== -1 || pre.children[r].textContent.indexOf("\\[") !== -1) {
                renderMathIn(pre.children[r]);
            }
        }
    }

    // ===== KaTeX typesetting for freshly-inserted output =====
    // Cell output arrives after page load, so the initial KaTeX pass never
    // touched it. Re-typeset the just-inserted subtree using the shared
    // bootstrap (window.tzaraRenderMath, from math.js). It self-guards when
    // KaTeX/math.js aren't present, so this is a safe no-op on pages without
    // math loaded. Called alongside activateScripts at every HTML-insert site.
    function renderMathIn(container) {
        if (window.tzaraRenderMath) window.tzaraRenderMath(container);
    }

    // ===== Vendored mpld3 / d3 loading (no CDN) =====
    // Loads the committed d3 + mpld3 bundles once, on first mpld3 output.
    // d3 (UMD) must set window.d3 before mpld3 loads, hence the nested load.
    var _mpld3Ready = null;
    function ensureMpld3Loaded() {
        if (_mpld3Ready) return _mpld3Ready;
        _mpld3Ready = new Promise(function(resolve) {
            if (window.mpld3 && window.mpld3._mpld3IsLoaded) return resolve();
            function load(src, cb) {
                var s = document.createElement('script');
                s.src = src;
                s.onload = cb;
                s.onerror = cb;
                document.head.appendChild(s);
            }
            load('/template/default/d3.v5.min.js', function() {
                load('/template/default/mpld3.v0.5.12.min.js', resolve);
            });
        });
        return _mpld3Ready;
    }

    // ===== Widget Model Registry =====
    const widgetModels = {}; // comm_id -> {comm_id, model_name, state, views[]}

    // ===== anywidget ESM Loading & CSS Injection =====
    var _esmModuleCache = new Map();  // hash -> Promise<Module>
    var _injectedCSSHashes = new Set();

    function _simpleHash(str) {
        var hash = 5381;
        for (var i = 0; i < str.length; i++) {
            hash = ((hash << 5) + hash + str.charCodeAt(i)) & 0xffffffff;
        }
        return hash.toString(36);
    }

    function loadAnyWidgetESM(esmSource) {
        var hash = _simpleHash(esmSource);
        if (_esmModuleCache.has(hash)) return _esmModuleCache.get(hash);
        var promise = (function() {
            var blob = new Blob([esmSource], { type: 'application/javascript' });
            var url = URL.createObjectURL(blob);
            return import(url).finally(function() { URL.revokeObjectURL(url); });
        })();
        _esmModuleCache.set(hash, promise);
        return promise;
    }

    function injectAnyWidgetCSS(cssSource) {
        var hash = _simpleHash(cssSource);
        if (_injectedCSSHashes.has(hash)) return;
        _injectedCSSHashes.add(hash);
        var style = document.createElement('style');
        style.setAttribute('data-anywidget-css', hash);
        style.textContent = '@layer widgets {\n' + cssSource + '\n}';
        document.head.appendChild(style);
    }

    function getOrCreateSocket() {
        if (socketReady) return socketReady;

        socketReady = new Promise((resolve, reject) => {
            const protocol = window.location.protocol === "https:" ? "wss" : "ws";
            const ws = new WebSocket(
                `${protocol}://${window.location.host}/ws/run_jupyter`
            );

            ws.onopen = () => {
                // The kernel is the page's: the editor's side pane names the
                // page it previews (TZARA_KERNEL_PAGE, its /wiki/ path), so
                // cells there share the page view's kernel and folder.
                ws.send(JSON.stringify({
                    action: "connect",
                    page_id: window.TZARA_KERNEL_PAGE || window.location.pathname
                }));
            };

            ws.onmessage = (event) => {
                const data = JSON.parse(event.data);

                if (data.status === "connected") {
                    pageSocket = ws;
                    resolve(ws);
                    return;
                }

                handleServerMessage(data);
            };

            ws.onerror = (err) => {
                socketReady = null;
                reject(err);
            };

            ws.onclose = () => {
                pageSocket = null;
                socketReady = null;
                // The browser-facing socket has dropped (typically because
                // the kernel was idle-culled and the server invalidated
                // its end). Any cell whose run() is mid-flight will never
                // receive its execution_complete frame, so re-enable each
                // stuck button and tell the user what happened. The next
                // click will reopen the socket and spawn a fresh kernel.
                // Also mark every rendered widget output as disconnected
                // for the case where this close happens without a prior
                // kernel_dead push (e.g. server crash).
                markJupyterOutputsKernelDead();
                var stuckIds = Object.keys(pendingExecutions);
                for (var i = 0; i < stuckIds.length; i++) {
                    var cellId = stuckIds[i];
                    var exec = pendingExecutions[cellId];
                    delete pendingExecutions[cellId];
                    if (!exec) continue;
                    if (exec.outputArea) {
                        exec.outputArea.insertAdjacentHTML(
                            "beforeend",
                            '<pre class="jupyter-kernel-restart-notice">' +
                            '[Kernel restarted - variables and widget state were cleared. Click run again to continue.]' +
                            '</pre>'
                        );
                    }
                    if (exec.button) {
                        exec.button.disabled = false;
                        exec.button.innerText = exec.originalText;
                        exec.button.title = "Run";
                    }
                }
            };
        });

        return socketReady;
    }

    // ===== Dead-kernel indicator =====
    // The kernel can be culled by Jupyter's idle reaper while the page sits
    // idle. Any rendered widget (ipywidget button, anywidget instance,
    // interactive plot) on the page then silently fails on click. This
    // helper prepends a small banner to every visible jupyter-output so the
    // user sees an explicit "disconnected" notice anchored next to the
    // orphaned content. It is idempotent - runJupyterCode() wipes
    // outputArea.innerHTML on each run, so the banner clears naturally
    // when the user kicks the kernel back to life.
    function markJupyterOutputsKernelDead() {
        var outputs = document.querySelectorAll(".jupyter-output");
        for (var i = 0; i < outputs.length; i++) {
            var out = outputs[i];
            if (out.style.display === "none") continue;
            if (out.querySelector(":scope > .kernel-dead-banner")) continue;
            var banner = document.createElement("div");
            banner.className = "kernel-dead-banner";
            banner.textContent =
                "Kernel disconnected - run a cell to restart.";
            out.insertBefore(banner, out.firstChild);
        }
    }

    // ===== Message Router =====

    function handleServerMessage(data) {
        // Proactive dead-kernel notice from the server (listener exit or
        // comm_msg send failure). Mark every visible output so users see
        // the indicator even on cells that aren't mid-execution. The
        // execute-path failure rides along with execution_complete and is
        // handled below so the button is also restored - skip it here.
        if (data.kernel_dead && !data.execution_complete) {
            markJupyterOutputsKernelDead();
            return;
        }


        // Execution output (stream text: ANSI + carriage-return aware)
        if (data.stream !== undefined && data.cell_id) {
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                appendStreamText(cellOutputTarget(exec), data.stream, data.stream_name);
                exec.outputArea.scrollTop = exec.outputArea.scrollHeight;
            }
            return;
        }

        // update_display_data: replace that display wherever it is on the page
        if (data.update_display) {
            updateDisplays(data.update_display, function(target) {
                if (data.widget_view) renderWidgetView(data.widget_view.model_id, target);
                else insertHtmlOutput(target, data.html);
            });
            return;
        }

        // Execution output (html)
        if (data.html !== undefined && data.cell_id) {
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                insertHtmlOutput(displayTarget(cellOutputTarget(exec), data.display_id), data.html);
                exec.outputArea.scrollTop = exec.outputArea.scrollHeight;
            }
            return;
        }

        // IPython clear_output(); wait=True defers the wipe to the next output
        if (data.clear_output && data.cell_id) {
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                exec.clearPending = !!data.wait;
                if (!data.wait) exec.outputArea.innerHTML = "";
            }
            return;
        }

        // Input request (Python input())
        if (data.input_request && data.cell_id) {
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                showInputPrompt(cellOutputTarget(exec), data.prompt || "", data.password || false);
            }
            return;
        }

        // Widget view request
        if (data.widget_view && data.cell_id) {
            const modelId = data.widget_view.model_id;
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                renderWidgetView(modelId, displayTarget(cellOutputTarget(exec), data.display_id));
            }
            return;
        }

        // Execution complete
        if (data.execution_complete && data.cell_id) {
            const exec = pendingExecutions[data.cell_id];
            if (exec) {
                if (data.error === "kernel_unavailable" && exec.outputArea) {
                    exec.outputArea.insertAdjacentHTML(
                        "beforeend",
                        '<pre class="jupyter-kernel-restart-notice">' +
                        '[Kernel restarted - variables and widget state were cleared. Click run again to continue.]' +
                        '</pre>'
                    );
                }
                if (data.kernel_dead) {
                    markJupyterOutputsKernelDead();
                }
                exec.button.disabled = false;
                exec.button.innerText = exec.originalText;
                exec.button.title = "Run";
            }
            delete pendingExecutions[data.cell_id];
            return;
        }

        // Kernel comm messages (widget protocol)
        if (data.kernel_msg) {
            handleKernelMessage(data.kernel_msg, data.source_comm_id || "", data.buffers_base64 || null);
            return;
        }
    }

    // A pending clear_output(wait=True) lands just before the next output.
    function cellOutputTarget(exec) {
        if (exec.clearPending) {
            exec.clearPending = false;
            exec.outputArea.innerHTML = "";
        }
        return exec.outputArea;
    }

    // ===== Input Prompt (Python input()) =====

    function showInputPrompt(outputArea, prompt, isPassword) {
        var wrapper = document.createElement("div");
        wrapper.className = "jupyter-input-prompt";

        if (prompt) {
            var promptSpan = document.createElement("span");
            promptSpan.className = "jupyter-input-label";
            promptSpan.textContent = prompt;
            wrapper.appendChild(promptSpan);
        }

        var input = document.createElement("input");
        input.type = isPassword ? "password" : "text";
        input.className = "jupyter-input-field";

        var submitBtn = document.createElement("button");
        submitBtn.textContent = "Submit";
        submitBtn.className = "jupyter-input-submit";

        function submitInput() {
            var value = input.value;
            if (pageSocket && pageSocket.readyState === WebSocket.OPEN) {
                pageSocket.send(JSON.stringify({
                    action: "input_reply",
                    value: value
                }));
            }
            // Replace input form with a static record (like a terminal)
            var record = document.createElement("div");
            record.className = "jupyter-input-record";
            var recordPrompt = document.createElement("span");
            recordPrompt.textContent = prompt;
            var recordValue = document.createElement("span");
            recordValue.textContent = isPassword ? "****" : value;
            recordValue.className = "jupyter-input-value";
            record.appendChild(recordPrompt);
            record.appendChild(recordValue);
            wrapper.replaceWith(record);
        }

        input.addEventListener("keydown", function(e) {
            if (e.key === "Enter") {
                e.preventDefault();
                submitInput();
            }
        });
        submitBtn.addEventListener("click", submitInput);

        wrapper.appendChild(input);
        wrapper.appendChild(submitBtn);
        outputArea.appendChild(wrapper);
        outputArea.scrollTop = outputArea.scrollHeight;
        input.focus();
    }

    // ===== Widget Comm Protocol =====

    // Encode an ArrayBuffer (or TypedArray) into a base64 string.
    // Uses 32KiB chunks to avoid call-stack overflow on large files.
    function arrayBufferToBase64(ab) {
        var bytes = ab instanceof Uint8Array ? ab : new Uint8Array(ab.buffer ? ab.buffer : ab);
        var binary = "", chunk = 0x8000;
        for (var i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
        }
        return btoa(binary);
    }

    function encodeBuffersToBase64(buffers) {
        var out = [];
        for (var i = 0; i < buffers.length; i++) out.push(arrayBufferToBase64(buffers[i]));
        return out;
    }

    // Reconstitute binary buffers into the state object.
    // ipywidgets extracts binary values from state and sends them as separate
    // buffers, recording their original location in buffer_paths.
    // e.g. buffer_paths=[["value"]] means buffers[0] belongs at state.value.
    function reconstitueBuffers(state, bufferPaths, buffersBase64) {
        for (var i = 0; i < bufferPaths.length && i < buffersBase64.length; i++) {
            var path = bufferPaths[i];
            var target = state;
            for (var j = 0; j < path.length - 1; j++) {
                if (target[path[j]] == null) target[path[j]] = {};
                target = target[path[j]];
            }
            if (target && path.length > 0) {
                target[path[path.length - 1]] = buffersBase64[i];
            }
        }
    }

    function handleKernelMessage(msg, sourceCommId, buffersBase64) {
        const msgType = msg.msg_type;
        const content = msg.content;

        if (msgType === "comm_open") {
            const commId = content.comm_id;
            const targetName = content.target_name;

            if (targetName !== "jupyter.widget.comm" &&
                targetName !== "jupyter.widget") return;

            const state = (content.data && content.data.state) || {};

            // Reconstitute binary buffers into state (e.g. ImageModel value)
            var bufferPaths = (content.data && content.data.buffer_paths) || [];
            if (buffersBase64 && bufferPaths.length > 0) {
                reconstitueBuffers(state, bufferPaths, buffersBase64);
            }

            widgetModels[commId] = {
                comm_id: commId,
                model_name: state._model_name || "",
                model_module: state._model_module || "",
                state: state,
                views: []
            };

            // Auto-setup jslink/jsdlink when Link models are created
            var modelName = state._model_name || "";
            if (modelName === "LinkModel" || modelName === "DirectionalLinkModel") {
                setupLink(widgetModels[commId]);
            }
        }

        else if (msgType === "comm_msg") {
            const commId = content.comm_id;
            const method = content.data && content.data.method;

            if (method === "update") {
                const model = widgetModels[commId];
                if (!model) return;

                const newState = (content.data && content.data.state) || {};
                Object.assign(model.state, newState);

                // Reconstitute binary buffers into state
                var bufferPaths = (content.data && content.data.buffer_paths) || [];
                if (buffersBase64 && bufferPaths.length > 0) {
                    reconstitueBuffers(model.state, bufferPaths, buffersBase64);
                }

                // Fire anywidget change events (ESM listeners handle their own DOM updates)
                if (model._anywidgetWrapper) {
                    model._anywidgetWrapper._fireChange(Object.keys(newState));
                }

                // Re-render all live views of this model
                var views = pruneViews(model);
                for (let i = 0; i < views.length; i++) {
                    updateWidgetView(model, views[i]);
                }
                // Layout/Style models style other widgets' views
                if (model.styledViews) restyleViews(model);

                // Propagate jslink/jsdlink for kernel-initiated changes
                propagateLinks(commId);
            }
            else if (method === "custom") {
                const model = widgetModels[commId];
                if (model) {
                    handleCustomMessage(model, content.data.content, buffersBase64);
                }
            }
        }

        else if (msgType === "comm_close") {
            const commId = content.comm_id;
            const model = widgetModels[commId];
            if (model) {
                // Clean up any jslink/jsdlink referencing this widget
                teardownLink(commId);
                for (let i = 0; i < model.views.length; i++) {
                    if (model.views[i]._anywidgetCleanup) {
                        try { model.views[i]._anywidgetCleanup(); } catch(e) { console.warn("anywidget view cleanup error:", e); }
                    }
                    model.views[i].remove();
                }
                if (model._anywidgetWrapper && model._anywidgetWrapper._initCleanup) {
                    try { model._anywidgetWrapper._initCleanup(); } catch(e) { console.warn("anywidget init cleanup error:", e); }
                }
                delete widgetModels[commId];
            }
        }

        // Output from widget callbacks (e.g. button on_click) outside any
        // `with out:` - the server folds captured output into Output state -
        // goes to the cell containing the widget that triggered it.
        else if (msgType === "stream" || msgType === "display_data" ||
                 msgType === "execute_result" || msgType === "error") {
            if (sourceCommId) routeOrphanedOutput(sourceCommId, msg);
        }

        else if (msgType === "update_display_data") {
            var displayId = content.transient && content.transient.display_id;
            if (displayId) {
                updateDisplays(displayId, function(target) {
                    appendMimeBundle(target, content.data || {});
                });
            }
        }
    }

    function sendCommMsg(commId, data, buffers) {
        if (!pageSocket || pageSocket.readyState !== WebSocket.OPEN) return;

        var envelope = {
            action: "comm_msg",
            content: {
                comm_id: commId,
                data: data
            }
        };
        if (buffers && buffers.length > 0) {
            envelope.buffers_base64 = encodeBuffersToBase64(buffers);
        }
        pageSocket.send(JSON.stringify(envelope));
    }

    function sendStateUpdate(commId, stateUpdates, bufferPaths, buffers) {
        sendCommMsg(commId, {
            method: "update",
            state: stateUpdates,
            buffer_paths: bufferPaths || []
        }, buffers);
        // Propagate jslink/jsdlink after any user-initiated state change
        propagateLinks(commId);
    }

    // Views whose element left the document (cell re-run, container or Output
    // re-render) are dropped so they neither collect nor misroute callback
    // output.
    function pruneViews(model) {
        model.views = model.views.filter(function(v) {
            if (v.isConnected) return true;
            if (v._anywidgetCleanup) {
                try { v._anywidgetCleanup(); } catch (e) { console.warn("anywidget view cleanup error:", e); }
            }
            return false;
        });
        return model.views;
    }

    function syncOtherViews(model, currentViewEl) {
        for (var i = 0; i < model.views.length; i++) {
            if (model.views[i] !== currentViewEl) {
                updateWidgetView(model, model.views[i]);
            }
        }
    }

    // ===== jslink / jsdlink (LinkModel / DirectionalLinkModel) =====

    var _activeLinks = [];
    var _linkPropagating = false;

    function setupLink(model) {
        // state.source = ["IPY_MODEL_xxx", "traitName"]
        // state.target = ["IPY_MODEL_yyy", "traitName"]
        var source = model.state.source;
        var target = model.state.target;
        if (!source || !target || source.length < 2 || target.length < 2) return;

        var sourceId = source[0].replace("IPY_MODEL_", "");
        var sourceTrait = source[1];
        var targetId = target[0].replace("IPY_MODEL_", "");
        var targetTrait = target[1];
        var bidir = (model.model_name === "LinkModel");

        _activeLinks.push({
            linkCommId: model.comm_id,
            sourceId: sourceId,
            sourceTrait: sourceTrait,
            targetId: targetId,
            targetTrait: targetTrait,
            bidirectional: bidir
        });

        // Initial sync: copy source value to target
        var sourceModel = widgetModels[sourceId];
        var targetModel = widgetModels[targetId];
        if (sourceModel && targetModel && sourceModel.state[sourceTrait] !== undefined) {
            targetModel.state[targetTrait] = sourceModel.state[sourceTrait];
            for (var i = 0; i < targetModel.views.length; i++) {
                updateWidgetView(targetModel, targetModel.views[i]);
            }
        }
    }

    function teardownLink(commId) {
        _activeLinks = _activeLinks.filter(function(l) { return l.linkCommId !== commId; });
    }

    function propagateLinks(changedCommId) {
        if (_linkPropagating || _activeLinks.length === 0) return;
        _linkPropagating = true;
        try {
            for (var i = 0; i < _activeLinks.length; i++) {
                var link = _activeLinks[i];

                // Source changed → update target
                if (link.sourceId === changedCommId) {
                    var src = widgetModels[link.sourceId];
                    var tgt = widgetModels[link.targetId];
                    if (src && tgt) {
                        var val = src.state[link.sourceTrait];
                        if (tgt.state[link.targetTrait] !== val) {
                            tgt.state[link.targetTrait] = val;
                            sendCommMsg(link.targetId, {
                                method: "update",
                                state: {[link.targetTrait]: val},
                                buffer_paths: []
                            });
                            for (var j = 0; j < tgt.views.length; j++) {
                                updateWidgetView(tgt, tgt.views[j]);
                            }
                        }
                    }
                }

                // Target changed → update source (bidirectional only)
                if (link.bidirectional && link.targetId === changedCommId) {
                    var src = widgetModels[link.sourceId];
                    var tgt = widgetModels[link.targetId];
                    if (src && tgt) {
                        var val = tgt.state[link.targetTrait];
                        if (src.state[link.sourceTrait] !== val) {
                            src.state[link.sourceTrait] = val;
                            sendCommMsg(link.sourceId, {
                                method: "update",
                                state: {[link.sourceTrait]: val},
                                buffer_paths: []
                            });
                            for (var j = 0; j < src.views.length; j++) {
                                updateWidgetView(src, src.views[j]);
                            }
                        }
                    }
                }
            }
        } finally {
            _linkPropagating = false;
        }
    }

    // ===== anywidget Model Wrapper =====

    function AnyWidgetModelWrapper(commId) {
        this._commId = commId;
        this._listeners = {};
        this._changed = {};
        this._ready = false;
        this._pendingChanges = [];
        this._initCleanup = null;
        this._initialized = false;
        this._savingChanges = false;
        this._firing = false;

        var self = this;
        this.widget_manager = {
            get_model: function(modelId) {
                var id = modelId.replace("IPY_MODEL_", "");
                var m = widgetModels[id];
                if (m) {
                    if (!m._anywidgetWrapper) {
                        m._anywidgetWrapper = new AnyWidgetModelWrapper(id);
                        m._anywidgetWrapper._ready = true;
                    }
                    return Promise.resolve(m._anywidgetWrapper);
                }
                return Promise.reject(new Error("Model not found: " + modelId));
            }
        };
    }

    AnyWidgetModelWrapper.prototype.get = function(key) {
        var model = widgetModels[this._commId];
        return model ? model.state[key] : undefined;
    };

    AnyWidgetModelWrapper.prototype.set = function(key, value) {
        var model = widgetModels[this._commId];
        if (!model) return;
        model.state[key] = value;
        this._changed[key] = value;
        // Fire change events immediately (matches ipywidgets Backbone.js behavior)
        if (this._ready) {
            this._fireChange([key]);
        }
    };

    AnyWidgetModelWrapper.prototype.save_changes = function() {
        if (this._savingChanges) return;
        this._savingChanges = true;
        try {
            var updates = {};
            var hasChanges = false;
            for (var key in this._changed) {
                updates[key] = this._changed[key];
                hasChanges = true;
            }
            this._changed = {};
            if (hasChanges) {
                sendStateUpdate(this._commId, updates);
            }
        } finally {
            this._savingChanges = false;
        }
    };

    AnyWidgetModelWrapper.prototype.on = function(event, callback) {
        if (!this._listeners[event]) this._listeners[event] = [];
        this._listeners[event].push(callback);
    };

    AnyWidgetModelWrapper.prototype.off = function(event, callback) {
        if (!this._listeners[event]) return;
        if (!callback) { delete this._listeners[event]; return; }
        this._listeners[event] = this._listeners[event].filter(function(cb) { return cb !== callback; });
    };

    AnyWidgetModelWrapper.prototype.send = function(content, callbacks, buffers) {
        sendCommMsg(this._commId, { method: "custom", content: content }, buffers);
    };

    AnyWidgetModelWrapper.prototype._fireChange = function(keys) {
        if (!this._ready) {
            this._pendingChanges.push(keys);
            return;
        }
        if (this._firing) return;
        this._firing = true;
        try {
            for (var i = 0; i < keys.length; i++) {
                var listeners = this._listeners["change:" + keys[i]];
                if (listeners) {
                    for (var j = 0; j < listeners.length; j++) {
                        try { listeners[j](); } catch (e) { console.warn("anywidget change listener error:", e); }
                    }
                }
            }
            var genericListeners = this._listeners["change"];
            if (genericListeners && keys.length > 0) {
                for (var j = 0; j < genericListeners.length; j++) {
                    try { genericListeners[j](); } catch (e) { console.warn("anywidget change listener error:", e); }
                }
            }
        } finally {
            this._firing = false;
        }
    };

    AnyWidgetModelWrapper.prototype._fireCustomMessage = function(content, buffersBase64) {
        var listeners = this._listeners["msg:custom"];
        if (!listeners) return;
        var buffers = [];
        if (buffersBase64) {
            for (var i = 0; i < buffersBase64.length; i++) {
                var binary = atob(buffersBase64[i]);
                var bytes = new Uint8Array(binary.length);
                for (var k = 0; k < binary.length; k++) bytes[k] = binary.charCodeAt(k);
                buffers.push(bytes.buffer);
            }
        }
        for (var i = 0; i < listeners.length; i++) {
            try { listeners[i](content, buffers); } catch (e) { console.warn("anywidget custom message error:", e); }
        }
    };

    AnyWidgetModelWrapper.prototype._markReady = function() {
        this._ready = true;
        for (var i = 0; i < this._pendingChanges.length; i++) {
            this._fireChange(this._pendingChanges[i]);
        }
        this._pendingChanges = [];
    };

    // ===== Generic view decoration (DOMWidget traits) =====
    // Every view is decorated after each render/update: layout, style,
    // tooltip, add_class(), description, button_style/box_style. Layout and
    // Style are separate models (comms), so each keeps the views it styles
    // (styledViews) and re-decorates them when it changes.

    // Style trait -> [CSS properties, target]. Target "" is the view root;
    // otherwise a selector matched against the root and its descendants.
    var STYLE_PROPS = {
        description_width: [["width", "min-width"], ":scope > .widget-label, :scope > .widget-indent"],
        handle_color:      [["--widget-handle-color"], ""],
        bar_color:         [["background-color"], ".widget-progress-bar-fill"],
        button_color:      [["background-color"], ".widget-button"],
        button_width:      [["width"], ".widget-toggle"],
        background:        [["background-color"], ""],
        font_family:       [["font-family"], ""],
        font_size:         [["font-size"], ""],
        font_style:        [["font-style"], ""],
        font_variant:      [["font-variant"], ""],
        font_weight:       [["font-weight"], ""],
        text_color:        [["color"], ""],
        text_decoration:   [["text-decoration"], ""]
    };
    // Per style model retargeting (as in JupyterLab): text widgets style the
    // field, and buttons are targeted directly because they do not inherit font.
    var STYLE_FIELD = "input, textarea";
    var STYLE_BUTTON_FONT = {
        font_family: ".widget-button", font_size: ".widget-button", font_style: ".widget-button",
        font_variant: ".widget-button", font_weight: ".widget-button",
        text_color: ".widget-button", text_decoration: ".widget-button"
    };
    var STYLE_TARGETS = {
        TextStyleModel: { background: STYLE_FIELD, font_size: STYLE_FIELD, text_color: STYLE_FIELD },
        ButtonStyleModel: STYLE_BUTTON_FONT,
        ToggleButtonsStyleModel: { font_weight: ".widget-toggle" }
    };
    // Layout traits that belong on the media element, not its wrapper.
    var LAYOUT_MEDIA_PROPS = { object_fit: true, object_position: true };
    // Layout traits whose CSS name is not the trait with "_" -> "-".
    var LAYOUT_CSS_NAMES = { grid_gap: "gap" };

    function refModel(ref) {
        return (typeof ref === "string" && ref.indexOf("IPY_MODEL_") === 0)
            ? widgetModels[ref.slice(10)] : null;
    }

    function decorationTargets(el, selector) {
        if (!selector) return [el];
        var found = Array.prototype.slice.call(el.querySelectorAll(selector));
        if (selector.indexOf(":scope") !== 0 && el.matches(selector)) found.unshift(el);
        return found;
    }

    function decorateView(model, el) {
        var state = model.state;
        el._widgetModel = model;

        // Only undo what decoration set, never renderer-owned inline styles.
        var applied = el._decorated || [];
        for (var i = 0; i < applied.length; i++) applied[i][0].style.removeProperty(applied[i][1]);
        applied = el._decorated = [];
        function set(target, prop, value) {
            target.style.setProperty(prop, value);
            applied.push([target, prop]);
        }

        var layout = refModel(state.layout);
        if (layout) {
            var media = el.querySelector(":scope > img, :scope > video, :scope > audio");
            for (var key in layout.state) {
                var val = layout.state[key];
                if (key.charAt(0) === "_" || val === null || val === undefined || val === "") continue;
                set(LAYOUT_MEDIA_PROPS[key] && media ? media : el,
                    LAYOUT_CSS_NAMES[key] || key.replace(/_/g, "-"), String(val));
            }
        }

        var style = refModel(state.style);
        if (style) {
            var overrides = STYLE_TARGETS[style.model_name] || {};
            for (var skey in style.state) {
                var spec = STYLE_PROPS[skey];
                var sval = style.state[skey];
                if (!spec || sval === null || sval === undefined || sval === "") continue;
                var targets = decorationTargets(el, overrides[skey] !== undefined ? overrides[skey] : spec[1]);
                for (var t = 0; t < targets.length; t++) {
                    for (var p = 0; p < spec[0].length; p++) set(targets[t], spec[0][p], String(sval));
                }
            }
        }

        // add_class() / remove_class()
        var prevClasses = el._domClasses || [];
        for (var c = 0; c < prevClasses.length; c++) el.classList.remove(prevClasses[c]);
        el._domClasses = (state._dom_classes || []).slice();
        for (var c2 = 0; c2 < el._domClasses.length; c2++) el.classList.add(el._domClasses[c2]);

        if ("tooltip" in state) {
            if (state.tooltip) el.title = state.tooltip;
            else el.removeAttribute("title");
        }

        // Description label (owned here, not by renderers): HTML when
        // description_allow_html, math typeset, hidden when empty so an
        // undescribed widget takes no label width (as in Jupyter).
        var label = el.querySelector(":scope > .widget-label");
        if (label && "description" in state) {
            var text = state.description || "";
            setWidgetText(label, text, !!state.description_allow_html);
            label.style.display = text ? "" : "none";
        }

        if ("button_style" in state) {
            var buttons = decorationTargets(el, ".widget-button, .widget-toggle");
            for (var b = 0; b < buttons.length; b++) {
                if (state.button_style) buttons[b].dataset.buttonStyle = state.button_style;
                else delete buttons[b].dataset.buttonStyle;
            }
        }
        if ("box_style" in state) {
            if (state.box_style) el.dataset.boxStyle = state.box_style;
            else delete el.dataset.boxStyle;
        }

        var owners = [layout, style];
        for (var o = 0; o < owners.length; o++) {
            var m = owners[o];
            if (!m) continue;
            if (!m.styledViews) m.styledViews = [];
            if (m.styledViews.indexOf(el) === -1) m.styledViews.push(el);
        }
    }

    // A Layout/Style model changed: re-decorate the views it styles.
    function restyleViews(styleModel) {
        styleModel.styledViews = styleModel.styledViews.filter(function(v) { return v.isConnected; });
        for (var i = 0; i < styleModel.styledViews.length; i++) {
            var v = styleModel.styledViews[i];
            if (v._widgetModel) decorateView(v._widgetModel, v);
        }
    }

    // ===== Widget Renderers =====

    const RENDERERS = {
        "IntSliderModel":    renderSlider,
        "FloatSliderModel":  renderSlider,
        "IntTextModel":      renderIntText,
        "FloatTextModel":    renderFloatText,
        "TextModel":         renderText,
        "TextareaModel":     renderTextarea,
        "DropdownModel":     renderDropdown,
        "CheckboxModel":     renderCheckbox,
        "ToggleButtonModel": renderToggleButton,
        "ButtonModel":       renderButton,
        "HTMLModel":         renderHTMLWidget,
        "HTMLMathModel":     renderHTMLWidget,
        "LabelModel":        renderLabel,
        "OutputModel":       renderOutput,
        "BoxModel":          renderBox,
        "VBoxModel":         renderVBox,
        "HBoxModel":         renderHBox,
        "MPLCanvasModel":    renderMPLCanvas,
        "ToolbarModel":      renderMPLToolbar,
        "RadioButtonsModel": renderRadioButtons,
        "SelectModel":       renderSelect,
        "SelectMultipleModel": renderSelectMultiple,
        "ToggleButtonsModel": renderToggleButtons,
        "BoundedIntTextModel": renderBoundedIntText,
        "BoundedFloatTextModel": renderBoundedFloatText,
        "PasswordModel":     renderPassword,
        "ComboboxModel":     renderCombobox,
        "ColorPickerModel":  renderColorPicker,
        "DatePickerModel":   renderDateTime,
        "DateModel":         renderDateTime,
        "TimePickerModel":   renderDateTime,
        "TimeModel":         renderDateTime,
        "DatetimeModel":     renderDateTime,
        "NaiveDatetimeModel": renderDateTime,
        "SelectionSliderModel": renderSlider,
        "SelectionRangeSliderModel": renderSlider,
        "IntRangeSliderModel": renderSlider,
        "FloatRangeSliderModel": renderSlider,
        "FloatLogSliderModel": renderSlider,
        "FileUploadModel":   renderFileUpload,
        "TagsInputModel":    renderTagsInput,
        "ColorsInputModel":  renderTagsInput,
        "IntsInputModel":    renderTagsInput,
        "FloatsInputModel":  renderTagsInput,
        "IntProgressModel":  renderIntProgress,
        "FloatProgressModel": renderFloatProgress,
        "ValidModel":        renderValid,
        "ImageModel":        renderImage,
        "VideoModel":        renderVideo,
        "AudioModel":        renderAudio,
        "PlayModel":         renderPlay,
        "TabModel":          renderTab,
        "AccordionModel":    renderAccordion,
        "StackModel":        renderStack,
        "GridBoxModel":      renderGridBox,
        "LinkModel":         renderLink,
        "DirectionalLinkModel": renderLink,
    };

    function renderWidgetView(modelId, parentEl, retries) {
        retries = retries || 0;
        const model = widgetModels[modelId];
        if (!model) {
            if (retries < 20) {
                setTimeout(function() { renderWidgetView(modelId, parentEl, retries + 1); }, 100);
            } else {
                parentEl.insertAdjacentHTML('beforeend', '<pre>[Widget model not found: ' + modelId + ']</pre>');
            }
            return;
        }

        const renderer = RENDERERS[model.model_name];
        if (!renderer) {
            if (model.model_module === "anywidget" && model.state._esm) {
                renderAnyWidget(model, parentEl);
                return;
            }
            parentEl.insertAdjacentHTML('beforeend', '<pre>[Unsupported widget: ' + model.model_name + ']</pre>');
            return;
        }

        const viewEl = renderer(model);
        viewEl.dataset.widgetModelId = modelId;
        viewEl.classList.add("tzara-widget");
        decorateView(model, viewEl);
        parentEl.appendChild(viewEl);
        model.views.push(viewEl);
    }

    async function renderAnyWidget(model, parentEl) {
        var container = document.createElement("div");
        container.className = "tzara-widget anywidget-container";
        container.dataset.widgetModelId = model.comm_id;
        decorateView(model, container);
        parentEl.appendChild(container);
        container.textContent = "Loading widget\u2026";

        try {
            if (model.state._css) {
                injectAnyWidgetCSS(model.state._css);
            }

            if (!model._anywidgetWrapper) {
                model._anywidgetWrapper = new AnyWidgetModelWrapper(model.comm_id);
            }
            var wrapper = model._anywidgetWrapper;

            var esmModule = await loadAnyWidgetESM(model.state._esm);
            container.textContent = "";

            // anywidget supports two ESM export shapes:
            //   1. Named exports:  export function render(...) { ... }
            //   2. Default object: export default { render, initialize }
            // The module namespace exposes both; pick whichever defines render.
            var api = esmModule;
            if (typeof api.render !== "function" && api.default && typeof api.default.render === "function") {
                api = api.default;
            }
            if (typeof api.render !== "function") {
                throw new TypeError(
                    "anywidget ESM exports no render() function. Expected either " +
                    "`export function render(...)` or `export default { render }`."
                );
            }

            if (api.initialize && !wrapper._initialized) {
                wrapper._initialized = true;
                var initCleanup = await api.initialize({ model: wrapper });
                if (typeof initCleanup === "function") {
                    wrapper._initCleanup = initCleanup;
                }
            }

            var renderCleanup = await api.render({ model: wrapper, el: container });
            if (typeof renderCleanup === "function") {
                container._anywidgetCleanup = renderCleanup;
            }

            wrapper._markReady();
            model.views.push(container);
        } catch (e) {
            console.error("anywidget render error:", e);
            container.textContent = "";
            container.insertAdjacentHTML('beforeend',
                '<pre style="color:red;">[anywidget error: ' + (e.message || e) + ']</pre>');
        }
    }

    function updateWidgetView(model, viewEl) {
        // anywidget content updates via its own change events
        if (!model._anywidgetWrapper) {
            const renderer = RENDERERS[model.model_name];
            if (renderer && renderer.update) {
                renderer.update(model, viewEl);
            }
        }
        decorateView(model, viewEl);
    }

    // ===== Number formatting (readout_format) =====
    // readout_format uses the d3-format specifier language (itself modeled on
    // Python's format spec): [[fill]align][sign][symbol][0][width][,][.precision][~][type].
    // en-US locale; negatives use U+2212 like d3-format 3 (what JupyterLab shows).
    var NUMBER_SPEC_RE = /^(?:(.)?([<>=^]))?([+\-( ])?([$#])?(0)?(\d+)?(,)?(\.\d+)?(~)?([a-z%])?$/i;
    var NUMBER_TYPES = "%bcdefgoprsxX";
    var SI_PREFIXES = ["y", "z", "a", "f", "p", "n", "\u00b5", "m", "", "k", "M", "G", "T", "P", "E", "Z", "Y"];
    var NUMBER_MINUS = "\u2212";
    var _numberFormatters = new Map();

    function numberFormatter(spec) {
        spec = spec || "";
        var fmt = _numberFormatters.get(spec);
        if (!fmt) {
            var m = NUMBER_SPEC_RE.exec(spec);
            fmt = m ? compileNumberFormat(m) : function(x) { return String(x); };
            _numberFormatters.set(spec, fmt);
        }
        return fmt;
    }

    function clampNumber(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    // Mantissa digits and decimal exponent at p significant digits (all digits
    // when p is 0): 1234.5 @ 3 -> {digits: "123", exp: 3}. Null for NaN/Infinity.
    function significantDigits(x, p) {
        var m = /^(\d)(?:\.(\d+))?e([+-]\d+)$/.exec(p ? x.toExponential(p - 1) : x.toExponential());
        return m ? { digits: m[1] + (m[2] || ""), exp: +m[3] } : null;
    }

    // Digit string with the decimal point after intLen digits (zero padded).
    function placeDecimalPoint(digits, intLen) {
        if (intLen <= 0) return "0." + "0".repeat(-intLen) + digits;
        if (intLen >= digits.length) return digits + "0".repeat(intLen - digits.length);
        return digits.slice(0, intLen) + "." + digits.slice(intLen);
    }

    // [text, SI exponent] for a non-negative number in the given type.
    function numberBody(type, a, p) {
        var d;
        switch (type) {
            case "%": return [(a * 100).toFixed(p), 0];
            case "b": return [Math.round(a).toString(2), 0];
            case "o": return [Math.round(a).toString(8), 0];
            case "x": return [Math.round(a).toString(16), 0];
            case "X": return [Math.round(a).toString(16).toUpperCase(), 0];
            case "d":
                a = Math.round(a);
                return [a >= 1e21 ? a.toLocaleString("en-US", { useGrouping: false }) : String(a), 0];
            case "e": return [a.toExponential(p), 0];
            case "f": return [a.toFixed(p), 0];
            case "g": return [a.toPrecision(p), 0];
            case "p": a *= 100; // falls through: percent of the rounded form
            case "r":
                d = significantDigits(a, p);
                return [d ? placeDecimalPoint(d.digits, d.exp + 1) : String(a), 0];
            case "s": {
                d = significantDigits(a, p);
                if (!d) return [String(a), 0];
                var si = clampNumber(Math.floor(d.exp / 3), -8, 8) * 3;
                var intLen = d.exp - si + 1;
                if (intLen > 0) return [placeDecimalPoint(d.digits, intLen), si];
                // Below the smallest prefix fewer significant digits fit.
                return ["0." + "0".repeat(-intLen) + significantDigits(a, Math.max(0, p + intLen - 1)).digits, si];
            }
        }
        return [String(a), 0];
    }

    // "~": drop insignificant trailing zeros (and a bare point) before any exponent.
    function trimInsignificant(s) {
        return s.replace(/\.(\d*?)0+(?=e|$)/, function(_, keep) { return keep ? "." + keep : ""; });
    }

    // Thousands separators from the right. With zero padding the padded zeros
    // are grouped too, stopping at `width` with a partial leading group.
    function groupDigits(digits, width) {
        var groups = [], used = 0, end = digits.length;
        while (end > 0) {
            var size = 3;
            if (used + size + 1 > width) size = Math.max(1, width - used);
            groups.unshift(digits.slice(Math.max(0, end - size), end));
            end -= size;
            used += size + 1;
            if (used > width) break;
        }
        return groups.join(",");
    }

    function compileNumberFormat(m) {
        var fill = m[1] === undefined ? " " : m[1], align = m[2] || ">", sign = m[3] || "-";
        var symbol = m[4] || "", zero = !!m[5], width = m[6] ? +m[6] : 0, comma = !!m[7];
        var precision = m[8] ? +m[8].slice(1) : null, trim = !!m[9], type = m[10] || "";
        if (type === "n") { comma = true; type = "g"; }
        else if (!type || NUMBER_TYPES.indexOf(type) === -1) {
            // No (or unknown) type: like ~g with 12 significant digits.
            if (precision === null) precision = 12;
            trim = true;
            type = "g";
        }
        if (zero || (fill === "0" && align === "=")) { zero = true; fill = "0"; align = "="; }
        precision = precision === null ? 6
            : /[gprs]/.test(type) ? clampNumber(precision, 1, 21) : clampNumber(precision, 0, 20);
        var symbolPrefix = symbol === "$" ? "$" : (symbol === "#" && /[boxX]/.test(type) ? "0" + type.toLowerCase() : "");
        var unit = symbol === "$" ? "" : (/[%p]/.test(type) ? "%" : "");
        var splitsDecimal = /[defgprs%]/.test(type);

        return function(value) {
            var head = symbolPrefix, body, tail = unit;
            if (type === "c") {
                tail = String(value) + tail;
                body = "";
            } else {
                value = +value;
                var negative = value < 0 || 1 / value < 0, si = 0;
                if (isNaN(value)) {
                    body = "NaN";
                } else {
                    var parts = numberBody(type, Math.abs(value), precision);
                    body = parts[0];
                    si = parts[1];
                }
                if (trim) body = trimInsignificant(body);
                if (negative && +body === 0 && sign !== "+") negative = false;
                head = (negative ? (sign === "(" ? "(" : NUMBER_MINUS) : (sign === "+" || sign === " " ? sign : "")) + head;
                tail = (type === "s" ? SI_PREFIXES[8 + si / 3] : "") + tail + (negative && sign === "(" ? ")" : "");
                if (splitsDecimal) {
                    // Grouping and zero padding apply to the integer digits only.
                    var cut = body.search(/[^0-9]/);
                    if (cut >= 0) { tail = body.slice(cut) + tail; body = body.slice(0, cut); }
                }
            }
            if (comma && !zero) body = groupDigits(body, Infinity);
            var len = head.length + body.length + tail.length;
            var pad = len < width ? fill.repeat(width - len) : "";
            if (comma && zero) {
                body = groupDigits(pad + body, pad ? width - tail.length : Infinity);
                pad = "";
            }
            switch (align) {
                case "<": return head + body + tail + pad;
                case "=": return head + pad + body + tail;
                case "^": {
                    var half = pad.length >> 1;
                    return pad.slice(0, half) + head + body + tail + pad.slice(half);
                }
                default: return pad + head + body + tail;
            }
        };
    }

    // Readout text back to a number: accepts the formatted forms (U+2212,
    // grouping, "$", "%" as /100). NaN when not a number.
    function parseReadoutNumber(text) {
        var t = String(text).replace(/\u2212/g, "-").replace(/[\s,$]/g, "");
        var percent = /%$/.test(t);
        if (percent) t = t.slice(0, -1);
        if (!/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(t)) return NaN;
        return percent ? Number(t) / 100 : Number(t);
    }

    // "lo - hi" with an en dash (as displayed), ":" or a hyphen after the first number.
    function splitRangeText(text) {
        return String(text).replace(/\u2212/g, "-").split(/\s*[\u2013\u2014:]\s*|(?<=[\d.%])\s*-\s*/);
    }

    // --- Sliders (Int/Float/FloatLog/IntRange/FloatRange/Selection/SelectionRange) ---
    // One implementation; the kind decides the value domain and readout. The
    // readout is editable like JupyterLab's (Enter/blur commits, Escape
    // reverts; clamped to min/max), continuous_update=false sends on release,
    // and min/max/step/orientation/readout/readout_format follow updates.
    var SLIDER_KINDS = {
        IntSliderModel:        { cls: "widget-intslider", int: true, format: "d" },
        FloatSliderModel:      { cls: "widget-floatslider", format: ".2f" },
        FloatLogSliderModel:   { cls: "widget-floatlogslider", log: true, format: ".3g" },
        IntRangeSliderModel:   { cls: "widget-intrangeslider", int: true, range: true, format: "d" },
        FloatRangeSliderModel: { cls: "widget-floatrangeslider", range: true, format: ".2f" },
        SelectionSliderModel:  { cls: "widget-selectionslider", selection: true },
        SelectionRangeSliderModel: { cls: "widget-selectionrangeslider", selection: true, range: true }
    };

    function renderSlider(model) {
        var kind = SLIDER_KINDS[model.model_name];
        var el = document.createElement("div");
        el.className = "widget-slider " + kind.cls;

        var label = document.createElement("span");
        label.className = "widget-label";
        el.appendChild(label);

        var track = el;
        if (kind.range) {
            track = document.createElement("div");
            track.className = "widget-range-container";
            el.appendChild(track);
        }
        var inputs = [];
        for (var i = 0; i < (kind.range ? 2 : 1); i++) {
            var input = document.createElement("input");
            input.type = "range";
            if (kind.range) input.className = i === 0 ? "widget-range-lo" : "widget-range-hi";
            track.appendChild(input);
            inputs.push(input);
        }

        var readout = document.createElement("span");
        readout.className = "widget-readout";
        readout.spellcheck = false;
        el.appendChild(readout);

        el._inputs = inputs;
        el._readout = readout;
        wireSlider(kind, model, el);
        renderSliderState(kind, model, el);
        return el;
    }
    renderSlider.update = function(model, el) {
        renderSliderState(SLIDER_KINDS[model.model_name], model, el);
    };

    function wireSlider(kind, model, el) {
        var inputs = el._inputs, readout = el._readout;
        inputs.forEach(function(input, i) {
            // Kernel updates must not yank the thumb out from under a drag.
            input.addEventListener("pointerdown", function() {
                el._dragging = true;
                var end = function() { el._dragging = false; };
                document.addEventListener("pointerup", end, { once: true });
                document.addEventListener("pointercancel", end, { once: true });
            });
            input.addEventListener("input", function() {
                if (kind.range && +inputs[0].value > +inputs[1].value) input.value = inputs[1 - i].value;
                var vals = sliderInputValues(kind, model, el);
                readout.textContent = sliderReadoutText(kind, model, vals);
                if (model.state.continuous_update !== false) commitSliderValues(kind, model, el, vals);
            });
            // Release / keyboard commit; a no-op when continuous updates already sent it.
            input.addEventListener("change", function() {
                el._dragging = false;
                commitSliderValues(kind, model, el, sliderInputValues(kind, model, el));
            });
        });
        readout.addEventListener("keydown", function(e) {
            if (e.key === "Enter") {
                e.preventDefault();
                readout.blur();
            } else if (e.key === "Escape") {
                e.preventDefault();
                el._readoutRevert = true;
                readout.blur();
            }
        });
        readout.addEventListener("blur", function() {
            if (el._readoutRevert) el._readoutRevert = false;
            else commitSliderReadout(kind, model, el);
            renderSliderState(kind, model, el);
        });
    }

    // Model values for the kind: [value], [lo, hi], [index] or [lo, hi] indices.
    function sliderStateValues(kind, model) {
        var s = model.state;
        if (kind.selection) return kind.range ? (s.index || [0, 0]).slice() : [s.index != null ? s.index : 0];
        if (kind.range) return (s.value || [s.min, s.max]).slice();
        return [s.value != null ? s.value : s.min];
    }

    // Log sliders move in exponent space.
    function sliderPosition(kind, model, v) {
        return kind.log ? Math.log(v) / Math.log(model.state.base || 10) : v;
    }

    function sliderInputValues(kind, model, el) {
        return el._inputs.map(function(input) {
            var p = parseFloat(input.value);
            if (kind.log) return Math.pow(model.state.base || 10, p);
            return (kind.int || kind.selection) ? Math.round(p) : p;
        });
    }

    function sliderReadoutText(kind, model, vals) {
        var labels = model.state._options_labels || [];
        var fmt = kind.selection
            ? function(i) { return labels[i] || ""; }
            : numberFormatter(model.state.readout_format || kind.format);
        return vals.map(fmt).join(" \u2013 ");
    }

    function commitSliderValues(kind, model, el, vals) {
        var key = kind.selection ? "index" : "value";
        var next = kind.range ? vals : vals[0];
        if (JSON.stringify(next) === JSON.stringify(model.state[key])) return;
        model.state[key] = next;
        var update = {};
        update[key] = next;
        sendStateUpdate(model.comm_id, update);
        syncOtherViews(model, el);
    }

    // Invalid text is left for renderSliderState to revert.
    function commitSliderReadout(kind, model, el) {
        if (kind.selection) return;
        var text = el._readout.textContent;
        var vals = (kind.range ? splitRangeText(text) : [text]).map(parseReadoutNumber);
        if (vals.length !== (kind.range ? 2 : 1) || !vals.every(Number.isFinite)) return;
        var s = model.state, base = s.base || 10;
        var lo = kind.log ? Math.pow(base, s.min) : s.min;
        var hi = kind.log ? Math.pow(base, s.max) : s.max;
        vals = vals.map(function(v) { return clampNumber(kind.int ? Math.round(v) : v, lo, hi); });
        if (kind.range && vals[0] > vals[1]) vals.reverse();
        commitSliderValues(kind, model, el, vals);
    }

    function renderSliderState(kind, model, el) {
        var s = model.state;
        var count = kind.selection ? (s._options_labels || []).length : 0;
        var min = kind.selection ? 0 : s.min;
        var max = kind.selection ? Math.max(0, count - 1) : s.max;
        var step = kind.selection ? 1 : (s.step == null ? "any" : s.step);
        var vals = sliderStateValues(kind, model);
        for (var i = 0; i < el._inputs.length; i++) {
            var input = el._inputs[i];
            // Bounds first, so the value is not clamped to stale ones.
            input.min = min;
            input.max = max;
            input.step = step;
            if (!el._dragging) input.value = sliderPosition(kind, model, vals[i]);
            input.disabled = !!s.disabled;
        }
        var readout = el._readout;
        readout.style.display = s.readout === false ? "none" : "";
        readout.contentEditable = (!kind.selection && !s.disabled) ? "true" : "false";
        if (document.activeElement !== readout) readout.textContent = sliderReadoutText(kind, model, vals);
        el.classList.toggle("widget-vertical", s.orientation === "vertical");
    }

    // --- IntText ---
    function renderIntText(model) {
        var el = document.createElement("div");
        el.className = "widget-inttext";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "number";

        input.addEventListener("change", function() {
            var val = parseInt(input.value);
            if (isNaN(val)) { input.value = model.state.value; return; }
            model.state.value = val;
            sendStateUpdate(model.comm_id, {value: val});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(input);
        updateNumberInput(model, el);
        return el;
    }
    // Number text boxes: value, bounds and step follow kernel updates (the
    // spinner arrows and browser validation use them); commits clamp against
    // the live state. Bounds go first so the value is not clamped to stale ones.
    function updateNumberInput(model, el) {
        var s = model.state, input = el.querySelector("input[type=number]");
        if (!input) return;
        input.step = s.step == null ? "any" : s.step;
        input.min = s.min == null ? "" : s.min;
        input.max = s.max == null ? "" : s.max;
        if (document.activeElement !== input) input.value = s.value != null ? s.value : 0;
        input.disabled = !!s.disabled;
    }
    renderIntText.update = updateNumberInput;

    // --- FloatText ---
    function renderFloatText(model) {
        var el = document.createElement("div");
        el.className = "widget-floattext";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "number";

        input.addEventListener("change", function() {
            var val = parseFloat(input.value);
            if (isNaN(val)) { input.value = model.state.value; return; }
            model.state.value = val;
            sendStateUpdate(model.comm_id, {value: val});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(input);
        updateNumberInput(model, el);
        return el;
    }
    renderFloatText.update = updateNumberInput;

    // --- Text-like inputs (Text, Password, Combobox, Textarea) ---
    // continuous_update is read per event: on, every edit is sent; off, the
    // value goes on change (blur) or Enter. opts.submit: Enter sends
    // {event: "submit"} (Text.on_submit) after any deferred value.
    // opts.accept: only accepted values reach the kernel.
    function bindTextInput(model, el, input, opts) {
        opts = opts || {};
        function commit() {
            if (input.value === model.state.value || (opts.accept && !opts.accept(input.value))) return;
            model.state.value = input.value;
            sendStateUpdate(model.comm_id, {value: input.value});
            syncOtherViews(model, el);
        }
        input.addEventListener("input", function() {
            if (model.state.continuous_update !== false) commit();
        });
        input.addEventListener("change", function() {
            if (model.state.continuous_update === false) commit();
        });
        if (opts.submit) {
            input.addEventListener("keydown", function(e) {
                if (e.key !== "Enter" || e.isComposing) return;
                if (model.state.continuous_update === false) commit();
                sendCommMsg(model.comm_id, {method: "custom", content: {event: "submit"}});
            });
        }
    }

    // --- Text ---
    function renderText(model) {
        var el = document.createElement("div");
        el.className = "widget-text";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "text";
        input.value = model.state.value || "";
        input.placeholder = model.state.placeholder || "";
        if (model.state.disabled) input.disabled = true;

        bindTextInput(model, el, input, {submit: true});

        el.appendChild(label);
        el.appendChild(input);
        return el;
    }
    renderText.update = function(model, el) {
        var input = el.querySelector("input[type=text]");
        if (input && document.activeElement !== input) {
            input.value = model.state.value || "";
        }
        if (input) input.disabled = model.state.disabled || false;
    };

    // --- Textarea ---
    function renderTextarea(model) {
        var el = document.createElement("div");
        el.className = "widget-textarea";

        var label = document.createElement("span");
        label.className = "widget-label";

        var textarea = document.createElement("textarea");
        textarea.value = model.state.value || "";
        textarea.placeholder = model.state.placeholder || "";
        textarea.rows = model.state.rows || 3;
        if (model.state.disabled) textarea.disabled = true;

        bindTextInput(model, el, textarea);

        el.appendChild(label);
        el.appendChild(textarea);
        return el;
    }
    renderTextarea.update = function(model, el) {
        var textarea = el.querySelector("textarea");
        if (textarea && document.activeElement !== textarea) {
            textarea.value = model.state.value || "";
        }
        if (textarea) textarea.disabled = model.state.disabled || false;
    };

    // --- Selection lists (Dropdown, Select, SelectMultiple) ---
    // Selection widgets send an index into the kernel's CURRENT options, so
    // rendered items are rebuilt whenever what they are built from changes.
    function optionsChanged(el, key) {
        key = JSON.stringify(key || []);
        if (el._optionsKey === key) return false;
        el._optionsKey = key;
        return true;
    }

    function renderSelectList(model, cls, multiple) {
        var el = document.createElement("div");
        el.className = cls;

        var label = document.createElement("span");
        label.className = "widget-label";

        var select = document.createElement("select");
        select.multiple = multiple;
        select.addEventListener("change", function() {
            var idx = null;
            if (multiple) {
                idx = [];
                for (var i = 0; i < select.options.length; i++) {
                    if (select.options[i].selected) idx.push(i);
                }
            } else if (select.selectedIndex !== -1) {
                idx = select.selectedIndex;
            }
            model.state.index = idx;
            sendStateUpdate(model.comm_id, {index: idx});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(select);
        syncSelectList(model, el);
        return el;
    }

    // index null selects nothing (selectedIndex -1, a blank dropdown), as in
    // JupyterLab; a single <select> left alone would show its first option.
    function syncSelectList(model, el) {
        var s = model.state, select = el.querySelector(":scope > select");
        if (optionsChanged(el, s._options_labels)) {
            select.textContent = "";
            var labels = s._options_labels || [];
            for (var i = 0; i < labels.length; i++) {
                var o = document.createElement("option");
                o.value = i;
                o.textContent = labels[i];
                select.appendChild(o);
            }
        }
        if (select.multiple) {
            var picked = s.index || [];
            for (var j = 0; j < select.options.length; j++) {
                select.options[j].selected = picked.indexOf(j) !== -1;
            }
        } else {
            select.selectedIndex = s.index == null ? -1 : s.index;
        }
        if ("rows" in s) select.size = s.rows || 5;
        select.disabled = !!s.disabled;
    }

    function renderDropdown(model) { return renderSelectList(model, "widget-dropdown", false); }
    function renderSelect(model) { return renderSelectList(model, "widget-select", false); }
    function renderSelectMultiple(model) { return renderSelectList(model, "widget-selectmultiple", true); }
    renderDropdown.update = renderSelect.update = renderSelectMultiple.update = syncSelectList;

    // --- Checkbox ---
    // The description sits right of the box. indent (default True) keeps an
    // empty label column on the left so the box lines up with described
    // controls; description_width sizes that column.
    function renderCheckbox(model) {
        var el = document.createElement("div");
        el.className = "widget-checkbox";

        var indent = document.createElement("span");
        indent.className = "widget-indent";

        var labelEl = document.createElement("label");
        var cb = document.createElement("input");
        cb.type = "checkbox";
        var description = document.createElement("span");
        description.className = "widget-checkbox-description";

        cb.addEventListener("change", function() {
            model.state.value = cb.checked;
            sendStateUpdate(model.comm_id, {value: cb.checked});
            syncOtherViews(model, el);
        });

        labelEl.appendChild(cb);
        labelEl.appendChild(description);
        el.appendChild(indent);
        el.appendChild(labelEl);
        renderCheckbox.update(model, el);
        return el;
    }
    renderCheckbox.update = function(model, el) {
        var s = model.state;
        var cb = el.querySelector("input[type=checkbox]");
        cb.checked = !!s.value;
        cb.disabled = !!s.disabled;
        el.querySelector(":scope > .widget-indent").style.display = s.indent === false ? "none" : "";
        setWidgetText(el.querySelector(".widget-checkbox-description"), s.description || "", !!s.description_allow_html);
    };

    // --- Widget icons (Font Awesome) ---
    // ipywidgets icon names are Font Awesome names without "fa-"; extra
    // space-separated tokens are modifiers ("spinner spin"), as in JupyterLab.
    // The stylesheets come from the fontawesomefree package (/fontawesome/,
    // see main.py) and load on the first icon; v4-shims keeps FA4 names working.
    var _iconCssRequested = false;
    function ensureIconCss() {
        if (_iconCssRequested) return;
        _iconCssRequested = true;
        ["/fontawesome/css/all.min.css", "/fontawesome/css/v4-shims.min.css"].forEach(function(href) {
            var link = document.createElement("link");
            link.rel = "stylesheet";
            link.href = href;
            document.head.appendChild(link);
        });
    }

    function widgetIcon(name) {
        var tokens = String(name || "").split(/\s+/).filter(function(t) { return /^[\w-]+$/.test(t); });
        if (!tokens.length) return null;
        ensureIconCss();
        var icon = document.createElement("i");
        icon.className = "fa " + tokens.map(function(t) { return "fa-" + t.replace(/^fa-/, ""); }).join(" ");
        icon.setAttribute("aria-hidden", "true");
        return icon;
    }

    // Icon (if any) then caption; an icon without a caption is centered.
    function setButtonContent(btn, iconName, caption) {
        btn.textContent = "";
        var icon = widgetIcon(iconName);
        if (icon) {
            if (!caption) icon.classList.add("widget-icon-only");
            btn.appendChild(icon);
        }
        if (caption) btn.appendChild(document.createTextNode(caption));
    }

    // --- ToggleButton ---
    function renderToggleButton(model) {
        var btn = document.createElement("button");
        btn.className = "widget-toggle";
        setButtonContent(btn, model.state.icon, model.state.description || (model.state.icon ? "" : "Toggle"));
        btn.setAttribute("aria-pressed", model.state.value ? "true" : "false");
        if (model.state.disabled) btn.disabled = true;

        btn.addEventListener("click", function() {
            model.state.value = !model.state.value;
            btn.setAttribute("aria-pressed", model.state.value ? "true" : "false");
            sendStateUpdate(model.comm_id, {value: model.state.value});
            syncOtherViews(model, btn);
        });

        return btn;
    }
    renderToggleButton.update = function(model, el) {
        el.setAttribute("aria-pressed", model.state.value ? "true" : "false");
        setButtonContent(el, model.state.icon, model.state.description || (model.state.icon ? "" : "Toggle"));
        el.disabled = model.state.disabled || false;
    };

    // --- Button ---
    function renderButton(model) {
        var btn = document.createElement("button");
        btn.className = "widget-button";
        setButtonContent(btn, model.state.icon, model.state.description || (model.state.icon ? "" : "Button"));
        if (model.state.disabled) btn.disabled = true;

        btn.addEventListener("click", function() {
            sendCommMsg(model.comm_id, {
                method: "custom",
                content: {event: "click"}
            });
        });

        return btn;
    }
    renderButton.update = function(model, el) {
        setButtonContent(el, model.state.icon, model.state.description || (model.state.icon ? "" : "Button"));
        el.disabled = model.state.disabled || false;
    };

    // --- HTML / HTMLMath ---
    // Description in the label column (decorateView), value in the content.
    // HTMLMath typesets math; plain HTML does not (as in JupyterLab).
    function renderHTMLWidget(model) {
        var el = document.createElement("div");
        el.className = model.model_name === "HTMLMathModel" ? "widget-html widget-htmlmath" : "widget-html";
        var label = document.createElement("span");
        label.className = "widget-label";
        var content = document.createElement("div");
        content.className = "widget-html-content";
        el.appendChild(label);
        el.appendChild(content);
        renderHTMLWidget.update(model, el);
        return el;
    }
    renderHTMLWidget.update = function(model, el) {
        var content = el.querySelector(":scope > .widget-html-content");
        var value = model.state.value || "";
        if (model.model_name === "HTMLMathModel") {
            setWidgetText(content, value, true);
        } else if (content._html !== value) {
            content._html = value;
            content.innerHTML = value;
        }
    };

    // --- Label ---
    // Value only (JupyterLab's Label shows no description), math typeset.
    function renderLabel(model) {
        var el = document.createElement("span");
        el.className = "widget-label-display";
        renderLabel.update(model, el);
        return el;
    }
    renderLabel.update = function(model, el) {
        setWidgetText(el, model.state.value || "", false);
    };

    // --- Output ---
    var WIDGET_VIEW_MIME = "application/vnd.jupyter.widget-view+json";

    // Richest supported type first; a widget view beats its text/plain repr.
    function appendMimeBundle(target, data) {
        var view = data[WIDGET_VIEW_MIME];
        if (view && view.model_id) {
            renderWidgetView(view.model_id, target);
        } else if (data["text/html"]) {
            insertHtmlOutput(target, data["text/html"]);
        } else if (data["image/png"]) {
            target.insertAdjacentHTML('beforeend', '<img src="data:image/png;base64,' + data["image/png"] + '">');
        } else if (data["image/svg+xml"]) {
            target.insertAdjacentHTML('beforeend', data["image/svg+xml"]);
        } else if (data["text/plain"]) {
            appendPlainText(target, data["text/plain"]);
        }
    }

    // One nbformat output, or an iopub output message's content tagged with
    // its output_type.
    function appendOutput(container, out) {
        var type = out.output_type;
        if (type === "stream") {
            appendStreamText(container, out.text || "", out.name);
        } else if (type === "error") {
            appendStreamText(container, errorText(out), "error");
        } else if (type === "display_data" || type === "execute_result") {
            var displayId = out.transient && out.transient.display_id;
            appendMimeBundle(displayTarget(container, displayId), out.data || {});
        }
    }

    // Views render purely from state.outputs: the server captures `with out:`
    // output by msg_id and publishes the list, and kernel-side writes
    // (append_stdout, outputs = ...) arrive the same way.
    function renderOutput(model) {
        var el = document.createElement("div");
        el.className = "widget-output";
        renderOutput.update(model, el);
        return el;
    }
    // One .widget-output-item per output. Keeps the unchanged prefix, grows a
    // trailing stream in place (terminal state and scroll survive), and
    // re-renders from the first difference.
    renderOutput.update = function(model, el) {
        var outs = model.state.outputs || [];
        var keys = outs.map(function(o) { return JSON.stringify(o); });
        var shown = el._shownOutputs || { keys: [], outs: [] };
        var n = 0;
        while (n < shown.keys.length && n < keys.length && shown.keys[n] === keys[n]) n++;
        var start = n;
        if (n < shown.keys.length) {
            if (n === shown.keys.length - 1 && n < outs.length && isStreamGrowth(shown.outs[n], outs[n])) {
                appendStreamText(el.lastElementChild, outs[n].text.slice(shown.outs[n].text.length), outs[n].name);
                start = n + 1;
            } else {
                while (el.children.length > n) el.removeChild(el.lastElementChild);
            }
        }
        for (var i = start; i < outs.length; i++) {
            var item = document.createElement("div");
            item.className = "widget-output-item";
            el.appendChild(item);
            appendOutput(item, outs[i]);
        }
        el._shownOutputs = { keys: keys, outs: outs };
    };

    function isStreamGrowth(prev, next) {
        return prev.output_type === "stream" && next.output_type === "stream" &&
            prev.name === next.name && typeof next.text === "string" &&
            next.text.length > (prev.text || "").length &&
            next.text.lastIndexOf(prev.text || "", 0) === 0;
    }

    function handleCustomMessage(model, content, buffersBase64) {
        if (!content) return;
        // anywidget custom messages dispatched to ESM listeners
        if (model._anywidgetWrapper) {
            model._anywidgetWrapper._fireCustomMessage(content, buffersBase64);
            return;
        }
        // ipympl sends custom messages with JSON data for figure updates
        if (model.model_name === "MPLCanvasModel") {
            handleMPLCustomMessage(model, content, buffersBase64);
        }
    }

    function routeOrphanedOutput(commId, msg) {
        // Route output from a widget callback to the jupyter-output div of
        // the cell containing the widget that triggered the callback.
        var model = widgetModels[commId];
        if (!model) return;
        var views = pruneViews(model);
        if (views.length === 0) return;

        // Walk up from the widget's first live view to find the cell
        var cell = views[0].closest('.jupyter-cell');
        if (!cell) return;

        var outputArea = cell.querySelector('.jupyter-output');
        if (!outputArea) return;

        outputArea.style.display = "block";
        appendOutput(outputArea, Object.assign({ output_type: msg.msg_type }, msg.content));
    }

    // --- MPLCanvas (ipympl) ---
    // A frame request older than this stops blocking new ones (its frame can
    // be lost to a kernel restart or a failed draw).
    var MPL_FRAME_TIMEOUT_MS = 2000;

    function handleMPLCustomMessage(model, content, buffersBase64) {
        // content comes as a JSON string from ipympl's send({'data': json_str})
        var data;
        if (typeof content === 'string') {
            try { data = JSON.parse(content); } catch(e) { return; }
        } else if (content && typeof content === 'object') {
            // Sometimes content.data holds the JSON string
            if (typeof content.data === 'string') {
                try { data = JSON.parse(content.data); } catch(e) { data = content; }
            } else {
                data = content;
            }
        } else {
            return;
        }

        if (data.type === 'draw') {
            // draw_idle notice: request a frame unless one is outstanding. The
            // kernel answers requests in order, so a notice arriving before the
            // outstanding frame is already covered by it.
            if (model._mplFrameRequested && Date.now() - model._mplFrameRequested < MPL_FRAME_TIMEOUT_MS) return;
            model._mplFrameRequested = Date.now();
            sendMPLEvent(model.comm_id, {type: 'draw'});
            return;
        }

        if (data.type === 'save' && buffersBase64 && buffersBase64.length > 0) {
            var fmt = data.format || 'png';
            var mimeTypes = {png: 'image/png', svg: 'image/svg+xml', pdf: 'application/pdf', jpg: 'image/jpeg', jpeg: 'image/jpeg'};
            var mime = mimeTypes[fmt] || 'application/octet-stream';
            var binary = atob(buffersBase64[0]);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            var blob = new Blob([bytes], {type: mime});
            var url = URL.createObjectURL(blob);
            var a = document.createElement('a');
            a.href = url;
            a.download = (model.state._figure_label || 'figure') + '.' + fmt;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
            return;
        }

        if (data.type === 'binary' && buffersBase64 && buffersBase64.length > 0) {
            // Canvas image data - draw PNG onto the canvas
            model._mplFrameRequested = 0;
            for (var i = 0; i < model.views.length; i++) {
                drawMPLImage(model, model.views[i], buffersBase64[0]);
            }
        } else if (data.type === 'cursor') {
            model.state._cursor = data.cursor;
            for (var i = 0; i < model.views.length; i++) {
                var c = model.views[i].querySelector('.mpl-canvas-top');
                if (c) c.style.cursor = data.cursor;
            }
        } else if (data.type === 'message') {
            model.state._message = data.message;
            for (var i = 0; i < model.views.length; i++) {
                var footer = model.views[i].querySelector('.mpl-footer');
                if (footer) footer.textContent = data.message;
            }
        } else if (data.type === 'figure_label') {
            model.state._figure_label = data.label;
            for (var i = 0; i < model.views.length; i++) {
                var header = model.views[i].querySelector('.mpl-header');
                if (header) header.textContent = data.label;
            }
        } else if (data.type === 'resize') {
            var oldSize = model.state._size;
            model.state._size = data.size;
            var sizeChanged = !oldSize || oldSize[0] !== data.size[0] || oldSize[1] !== data.size[1];
            for (var i = 0; i < model.views.length; i++) {
                if (sizeChanged) {
                    model.views[i]._lastSize = data.size.slice();
                    resizeMPLCanvases(model.views[i], data.size[0], data.size[1]);
                    // Redraw after resize since setting canvas dimensions clears it
                    if (model.state._data_url) {
                        (function(viewEl) {
                            var canvas = viewEl.querySelector('.mpl-canvas-main');
                            if (!canvas) return;
                            var redrawImg = new Image();
                            redrawImg.onload = function() {
                                canvas.getContext('2d').drawImage(redrawImg, 0, 0);
                            };
                            var url = model.state._data_url;
                            redrawImg.src = url.indexOf('data:') === 0 ? url : 'data:image/png;base64,' + url;
                        })(model.views[i]);
                    }
                }
            }
        } else if (data.type === 'image_mode') {
            model.state._image_mode = data.mode;
        } else if (data.type === 'rubberband') {
            for (var i = 0; i < model.views.length; i++) {
                drawRubberband(model.views[i], data.x0, data.y0, data.x1, data.y1);
            }
        }
    }

    function drawMPLImage(model, viewEl, base64Data) {
        var canvas = viewEl.querySelector('.mpl-canvas-main');
        if (!canvas) return;
        var ctx = canvas.getContext('2d');
        var img = new Image();
        img.onload = function() {
            if (model.state._image_mode === 'full') {
                canvas.width = img.width;
                canvas.height = img.height;
                // Also resize the overlay
                var top = viewEl.querySelector('.mpl-canvas-top');
                if (top) { top.width = img.width; top.height = img.height; }
                ctx.clearRect(0, 0, canvas.width, canvas.height);
            }
            ctx.drawImage(img, 0, 0);
            URL.revokeObjectURL(img.src);
        };
        // Convert base64 to blob URL
        var binary = atob(base64Data);
        var bytes = new Uint8Array(binary.length);
        for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        var blob = new Blob([bytes], {type: 'image/png'});
        img.src = URL.createObjectURL(blob);
    }

    function resizeMPLCanvases(viewEl, width, height) {
        var main = viewEl.querySelector('.mpl-canvas-main');
        var top = viewEl.querySelector('.mpl-canvas-top');
        var ratio = window.devicePixelRatio || 1;
        var cssW = width / ratio;
        var cssH = height / ratio;
        if (main) {
            main.width = width;
            main.height = height;
            main.style.width = cssW + 'px';
            main.style.height = cssH + 'px';
        }
        if (top) {
            top.width = width;
            top.height = height;
            top.style.width = cssW + 'px';
            top.style.height = cssH + 'px';
        }
    }

    function drawRubberband(viewEl, x0, y0, x1, y1) {
        var canvas = viewEl.querySelector('.mpl-canvas-top');
        if (!canvas) return;
        var ctx = canvas.getContext('2d');
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        if (x1 !== undefined && y1 !== undefined) {
            // Flip y-axis: matplotlib sends y with origin at bottom, canvas has origin at top
            var h = canvas.height;
            ctx.strokeStyle = '#000';
            ctx.lineWidth = 1;
            ctx.setLineDash([2, 2]);
            ctx.strokeRect(x0, h - y0, x1 - x0, -(y1 - y0));
            ctx.setLineDash([]);
        }
    }

    function renderMPLCanvas(model) {
        var el = document.createElement('div');
        el.className = 'mpl-figure';

        // Header (figure label)
        var header = document.createElement('div');
        header.className = 'mpl-header';
        header.textContent = model.state._figure_label || '';
        if (!model.state.header_visible) header.style.display = 'none';

        // Toolbar (rendered via children reference)
        var toolbarArea = document.createElement('div');
        toolbarArea.className = 'mpl-toolbar-area';
        if (model.state.toolbar) {
            var toolbarId = model.state.toolbar.replace('IPY_MODEL_', '');
            // Set canvas comm_id on toolbar model so button events go to canvas
            setTimeout(function() {
                var tbModel = widgetModels[toolbarId];
                if (tbModel) tbModel._canvasCommId = model.comm_id;
                renderWidgetView(toolbarId, toolbarArea);
            }, 50);
        }

        // Canvas container
        var canvasContainer = document.createElement('div');
        canvasContainer.className = 'mpl-canvas-container';

        var canvasDiv = document.createElement('div');
        canvasDiv.className = 'mpl-canvas-div';

        var mainCanvas = document.createElement('canvas');
        mainCanvas.className = 'mpl-canvas-main';
        var topCanvas = document.createElement('canvas');
        topCanvas.className = 'mpl-canvas-top';
        topCanvas.style.cursor = model.state._cursor || 'pointer';

        // Set initial size
        var size = model.state._size || [800, 600];
        var ratio = window.devicePixelRatio || 1;
        mainCanvas.width = size[0];
        mainCanvas.height = size[1];
        mainCanvas.style.width = (size[0] / ratio) + 'px';
        mainCanvas.style.height = (size[1] / ratio) + 'px';
        topCanvas.width = size[0];
        topCanvas.height = size[1];
        topCanvas.style.width = (size[0] / ratio) + 'px';
        topCanvas.style.height = (size[1] / ratio) + 'px';

        canvasDiv.appendChild(mainCanvas);
        canvasDiv.appendChild(topCanvas);
        canvasContainer.appendChild(canvasDiv);

        // Footer (status message)
        var footer = document.createElement('div');
        footer.className = 'mpl-footer';
        footer.textContent = model.state._message || '';
        if (!model.state.footer_visible) footer.style.display = 'none';

        // Assemble based on toolbar position
        var tbPos = model.state.toolbar_position || 'left';
        if (tbPos === 'top') {
            el.appendChild(header);
            el.appendChild(toolbarArea);
            el.appendChild(canvasContainer);
            el.appendChild(footer);
        } else if (tbPos === 'bottom') {
            el.appendChild(header);
            el.appendChild(canvasContainer);
            el.appendChild(toolbarArea);
            el.appendChild(footer);
        } else if (tbPos === 'right') {
            el.appendChild(header);
            var row = document.createElement('div');
            row.style.display = 'flex';
            row.appendChild(canvasContainer);
            row.appendChild(toolbarArea);
            el.appendChild(row);
            el.appendChild(footer);
        } else {
            // left (default)
            el.appendChild(header);
            var row = document.createElement('div');
            row.style.display = 'flex';
            row.appendChild(toolbarArea);
            row.appendChild(canvasContainer);
            el.appendChild(row);
            el.appendChild(footer);
        }

        // Mouse event handlers
        function getModifiers(e) {
            var mods = [];
            if (e.shiftKey) mods.push('shift');
            if (e.ctrlKey) mods.push('ctrl');
            if (e.altKey) mods.push('alt');
            if (e.metaKey) mods.push('meta');
            return mods;
        }

        function getMouseEvent(e, type) {
            var rect = topCanvas.getBoundingClientRect();
            var ratio = window.devicePixelRatio || 1;
            return {
                type: type,
                x: (e.clientX - rect.left) * ratio,
                y: (e.clientY - rect.top) * ratio,
                button: e.button,
                buttons: e.buttons,
                modifiers: getModifiers(e),
                guiEvent: {}
            };
        }

        var flushMotion = bindMPLMotion(model, topCanvas, function(e) {
            return getMouseEvent(e, 'motion_notify');
        });

        topCanvas.addEventListener('mousedown', function(e) {
            e.preventDefault();
            // preventDefault also cancels focus-on-click; key events need it.
            topCanvas.focus({preventScroll: true});
            flushMotion();
            sendMPLEvent(model.comm_id, getMouseEvent(e, 'button_press'));
        });

        topCanvas.addEventListener('mouseup', function(e) {
            e.preventDefault();
            flushMotion();
            sendMPLEvent(model.comm_id, getMouseEvent(e, 'button_release'));
        });

        topCanvas.addEventListener('dblclick', function(e) {
            e.preventDefault();
            flushMotion();
            sendMPLEvent(model.comm_id, getMouseEvent(e, 'dblclick'));
        });

        topCanvas.addEventListener('mouseenter', function(e) {
            sendMPLEvent(model.comm_id, getMouseEvent(e, 'figure_enter'));
        });

        topCanvas.addEventListener('mouseleave', function(e) {
            flushMotion();
            sendMPLEvent(model.comm_id, getMouseEvent(e, 'figure_leave'));
        });

        topCanvas.addEventListener('wheel', function(e) {
            if (!model.state.capture_scroll) return;
            e.preventDefault();
            var evt = getMouseEvent(e, 'scroll');
            evt.step = e.deltaY < 0 ? 1 : -1;
            sendMPLEvent(model.comm_id, evt);
        }, {passive: false});

        // Keyboard events on the canvas
        topCanvas.tabIndex = 0;
        bindMPLKeys(model, topCanvas);

        // If we have a _data_url fallback (late-joiner), render it
        if (model.state._data_url && model.state._data_url !== false) {
            var img = new Image();
            img.onload = function() {
                mainCanvas.width = img.width;
                mainCanvas.height = img.height;
                topCanvas.width = img.width;
                topCanvas.height = img.height;
                var r = window.devicePixelRatio || 1;
                mainCanvas.style.width = (img.width / r) + 'px';
                mainCanvas.style.height = (img.height / r) + 'px';
                topCanvas.style.width = (img.width / r) + 'px';
                topCanvas.style.height = (img.height / r) + 'px';
                mainCanvas.getContext('2d').drawImage(img, 0, 0);
            };
            var dataUrl = model.state._data_url;
            img.src = dataUrl.indexOf('data:') === 0 ? dataUrl : 'data:image/png;base64,' + dataUrl;
            el._lastDataUrl = model.state._data_url;
        }
        el._lastSize = model.state._size ? model.state._size.slice() : null;

        // Send initialized signal after a short delay to let the widget appear
        setTimeout(function() {
            sendMPLEvent(model.comm_id, {type: 'initialized'});
            sendMPLEvent(model.comm_id, {type: 'set_dpi_ratio', dpi_ratio: window.devicePixelRatio || 1});
        }, 100);

        // Watch for DPI changes
        if (window.matchMedia) {
            var mql = window.matchMedia('(resolution: ' + window.devicePixelRatio + 'dppx)');
            mql.addEventListener('change', function() {
                sendMPLEvent(model.comm_id, {type: 'set_dpi_ratio', dpi_ratio: window.devicePixelRatio || 1});
            });
        }

        return el;
    }
    renderMPLCanvas.update = function(model, el) {
        var header = el.querySelector('.mpl-header');
        if (header) header.textContent = model.state._figure_label || '';
        var footer = el.querySelector('.mpl-footer');
        if (footer) footer.textContent = model.state._message || '';
        var top = el.querySelector('.mpl-canvas-top');
        if (top) top.style.cursor = model.state._cursor || 'pointer';

        // Resize from _size state update (only if size actually changed)
        var didResize = false;
        if (model.state._size) {
            var size = model.state._size;
            if (typeof size === 'string') {
                try { size = JSON.parse(size); } catch(e) {}
            }
            if (Array.isArray(size)) {
                var prev = el._lastSize;
                if (!prev || prev[0] !== size[0] || prev[1] !== size[1]) {
                    el._lastSize = size.slice();
                    resizeMPLCanvases(el, size[0], size[1]);
                    didResize = true;
                }
            }
        }

        // Draw image from _data_url state update (or redraw after resize)
        var dataUrlChanged = model.state._data_url && model.state._data_url !== el._lastDataUrl;
        if (dataUrlChanged || (didResize && model.state._data_url)) {
            if (dataUrlChanged) el._lastDataUrl = model.state._data_url;
            var canvas = el.querySelector('.mpl-canvas-main');
            if (canvas) {
                var img = new Image();
                img.onload = function() {
                    canvas.getContext('2d').drawImage(img, 0, 0);
                };
                var dataUrl = model.state._data_url;
                img.src = dataUrl.indexOf('data:') === 0 ? dataUrl : 'data:image/png;base64,' + dataUrl;
            }
        }

        // Rubberband via state
        if (model.state._rubberband_width > 0 && model.state._rubberband_height > 0) {
            drawRubberband(el,
                model.state._rubberband_x, model.state._rubberband_y,
                model.state._rubberband_x + model.state._rubberband_width,
                model.state._rubberband_y + model.state._rubberband_height);
        } else {
            drawRubberband(el, 0, 0, undefined, undefined);
        }
    };

    function sendMPLEvent(commId, eventData) {
        sendCommMsg(commId, {
            method: 'custom',
            content: eventData
        });
    }

    // Mouse moves go out at most once per pan_zoom_throttle ms; the latest
    // move in a window is sent when the window ends, so the kernel always gets
    // the final position. Returns flush(), which sends a held move now; call
    // it before a button or leave event to keep the order.
    function bindMPLMotion(model, canvas, toEvent) {
        var held = null, timer = 0, last = 0;
        function flush() {
            if (timer) { clearTimeout(timer); timer = 0; }
            if (!held) return;
            var evt = held;
            held = null;
            last = Date.now();
            sendMPLEvent(model.comm_id, evt);
        }
        canvas.addEventListener("mousemove", function(e) {
            var ms = model.state.pan_zoom_throttle;
            var wait = (ms == null ? 33 : ms) - (Date.now() - last);
            held = toEvent(e);
            if (wait <= 0) flush();
            else if (!timer) timer = setTimeout(flush, wait);
        });
        return flush;
    }

    // matplotlib parses keys as "[ctrl+|alt+|shift+]k<KeyboardEvent.key>"
    // (one modifier, as ipympl sends). Keys stay on the canvas (no page
    // shortcuts or browser defaults) except Tab, so focus can still leave;
    // auto-repeats of a held key are dropped.
    function mplKeyName(e) {
        var mod = e.ctrlKey && e.key !== "Control" ? "ctrl+"
            : e.altKey && e.key !== "Alt" ? "alt+"
            : e.shiftKey && e.key !== "Shift" ? "shift+" : "";
        return mod + "k" + e.key;
    }

    function bindMPLKeys(model, canvas) {
        var held = null;
        function handler(type) {
            return function(e) {
                if (e.key === "Tab") return;
                e.preventDefault();
                e.stopPropagation();
                if (type === "key_press") {
                    if (e.key === held) return;
                    held = e.key;
                } else {
                    held = null;
                }
                sendMPLEvent(model.comm_id, {type: type, key: mplKeyName(e), guiEvent: {}});
            };
        }
        canvas.addEventListener("keydown", handler("key_press"));
        canvas.addEventListener("keyup", handler("key_release"));
        canvas.addEventListener("blur", function() { held = null; });
    }

    // --- MPL Toolbar ---
    function renderMPLToolbar(model) {
        var el = document.createElement('div');
        el.className = 'mpl-toolbar';
        var orientation = model.state.orientation || 'vertical';
        if (orientation === 'horizontal') {
            el.classList.add('mpl-toolbar-horizontal');
        }

        var toolitems = model.state.toolitems || [];
        for (var i = 0; i < toolitems.length; i++) {
            var item = toolitems[i];
            // item is [tooltip, description, icon_name, action_name]
            var tooltip = item[0] || '';
            var iconName = item[2] || '';
            var actionName = item[3] || '';

            if (actionName === '') {
                // Separator
                var sep = document.createElement('div');
                sep.className = 'mpl-toolbar-separator';
                el.appendChild(sep);
                continue;
            }

            var btn = document.createElement('button');
            btn.className = 'mpl-toolbar-btn';
            btn.title = tooltip;
            // ipympl names are FA4 (floppy-o, square-o, arrows): the v4 shims map them.
            var icon = widgetIcon(iconName ? iconName + " fw" : "");
            if (icon) btn.appendChild(icon);
            else btn.textContent = actionName;
            btn.dataset.action = actionName;

            (function(action, button) {
                button.addEventListener('click', function() {
                    // Toggle pan/zoom buttons
                    if (action === 'pan' || action === 'zoom') {
                        var wasActive = button.classList.contains('active');
                        // Deactivate all toggle buttons
                        var btns = el.querySelectorAll('.mpl-toolbar-btn');
                        for (var j = 0; j < btns.length; j++) {
                            btns[j].classList.remove('active');
                        }
                        if (!wasActive) button.classList.add('active');
                    }
                    sendMPLEvent(model._canvasCommId || model.comm_id, {type: 'toolbar_button', name: action});
                });
            })(actionName, btn);

            el.appendChild(btn);
        }

        return el;
    }
    renderMPLToolbar.update = function(model, el) {
        // Update active state based on _current_action
        var btns = el.querySelectorAll('.mpl-toolbar-btn');
        for (var i = 0; i < btns.length; i++) {
            var action = btns[i].dataset.action;
            if (action === 'pan' || action === 'zoom') {
                btns[i].classList.toggle('active', model.state._current_action === action);
            }
        }
    };

    // --- Box / HBox / VBox / GridBox ---
    // Children are rebuilt only when the children list changes, so layout,
    // style and class updates on the box leave the child views alone.
    function renderBoxView(model, className) {
        var el = document.createElement("div");
        el.className = className;
        syncBoxChildren(model, el);
        return el;
    }
    function syncBoxChildren(model, el) {
        var children = model.state.children || [];
        var key = children.join(",");
        if (el._childKey === key) return;
        el._childKey = key;
        el.innerHTML = "";
        for (var i = 0; i < children.length; i++) {
            renderWidgetView(children[i].replace("IPY_MODEL_", ""), el);
        }
    }
    function renderBox(model) { return renderBoxView(model, "widget-box"); }
    function renderVBox(model) { return renderBoxView(model, "widget-vbox"); }
    function renderHBox(model) { return renderBoxView(model, "widget-hbox"); }
    function renderGridBox(model) { return renderBoxView(model, "widget-gridbox"); }
    renderBox.update = renderVBox.update = renderHBox.update = renderGridBox.update = syncBoxChildren;

    // --- RadioButtons ---
    // Radio group names are per view: views of one model sharing a name would
    // form a single browser group and uncheck each other.
    var _radioGroupSeq = 0;
    function renderRadioButtons(model) {
        var el = document.createElement("div");
        el.className = "widget-radiobuttons";
        el._radioName = "widget-radio-" + (++_radioGroupSeq);

        var label = document.createElement("span");
        label.className = "widget-label";

        var group = document.createElement("div");
        group.className = "widget-radio-group";
        group.addEventListener("change", function(e) {
            var idx = +e.target.value;
            model.state.index = idx;
            sendStateUpdate(model.comm_id, {index: idx});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(group);
        renderRadioButtons.update(model, el);
        return el;
    }
    renderRadioButtons.update = function(model, el) {
        var s = model.state, group = el.querySelector(":scope > .widget-radio-group");
        if (optionsChanged(el, s._options_labels)) {
            group.textContent = "";
            var labels = s._options_labels || [];
            for (var i = 0; i < labels.length; i++) {
                var item = document.createElement("label");
                item.className = "widget-radio-item";
                var radio = document.createElement("input");
                radio.type = "radio";
                radio.name = el._radioName;
                radio.value = i;
                var text = document.createElement("span");
                text.textContent = labels[i];
                item.appendChild(radio);
                item.appendChild(text);
                group.appendChild(item);
            }
        }
        var radios = group.querySelectorAll("input[type=radio]");
        for (var j = 0; j < radios.length; j++) {
            radios[j].checked = s.index === j;
            radios[j].disabled = !!s.disabled;
        }
    };

    // --- ToggleButtons ---
    function renderToggleButtons(model) {
        var el = document.createElement("div");
        el.className = "widget-togglebuttons";

        var label = document.createElement("span");
        label.className = "widget-label";

        var group = document.createElement("div");
        group.className = "widget-togglebutton-group";
        group.addEventListener("click", function(e) {
            var btn = e.target.closest(".widget-toggle");
            if (!btn) return;
            var idx = +btn.dataset.index;
            model.state.index = idx;
            sendStateUpdate(model.comm_id, {index: idx});
            renderToggleButtons.update(model, el);
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(group);
        renderToggleButtons.update(model, el);
        return el;
    }
    renderToggleButtons.update = function(model, el) {
        var s = model.state, group = el.querySelector(":scope > .widget-togglebutton-group");
        if (optionsChanged(el, [s._options_labels, s.icons, s.tooltips])) {
            group.textContent = "";
            var labels = s._options_labels || [], icons = s.icons || [], tips = s.tooltips || [];
            for (var i = 0; i < labels.length; i++) {
                var btn = document.createElement("button");
                btn.type = "button";
                btn.className = "widget-toggle";
                btn.dataset.index = i;
                setButtonContent(btn, icons[i], labels[i]);
                if (tips[i]) btn.title = tips[i];
                group.appendChild(btn);
            }
        }
        for (var j = 0; j < group.children.length; j++) {
            group.children[j].setAttribute("aria-pressed", s.index === j ? "true" : "false");
            group.children[j].disabled = !!s.disabled;
        }
    };

    // --- BoundedIntText ---
    function renderBoundedIntText(model) {
        var el = document.createElement("div");
        el.className = "widget-boundedinttext";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "number";

        input.addEventListener("change", function() {
            var val = parseInt(input.value);
            if (isNaN(val)) { input.value = model.state.value; return; }
            var mn = model.state.min != null ? model.state.min : 0;
            var mx = model.state.max != null ? model.state.max : 100;
            val = Math.min(mx, Math.max(mn, val));
            input.value = val;
            model.state.value = val;
            sendStateUpdate(model.comm_id, {value: val});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(input);
        updateNumberInput(model, el);
        return el;
    }
    renderBoundedIntText.update = updateNumberInput;

    // --- BoundedFloatText ---
    function renderBoundedFloatText(model) {
        var el = document.createElement("div");
        el.className = "widget-boundedfloattext";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "number";

        input.addEventListener("change", function() {
            var val = parseFloat(input.value);
            if (isNaN(val)) { input.value = model.state.value; return; }
            var mn = model.state.min != null ? model.state.min : 0.0;
            var mx = model.state.max != null ? model.state.max : 100.0;
            val = Math.min(mx, Math.max(mn, val));
            input.value = val;
            model.state.value = val;
            sendStateUpdate(model.comm_id, {value: val});
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(input);
        updateNumberInput(model, el);
        return el;
    }
    renderBoundedFloatText.update = updateNumberInput;

    // --- Password ---
    function renderPassword(model) {
        var el = document.createElement("div");
        el.className = "widget-password";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "password";
        input.value = model.state.value || "";
        input.placeholder = model.state.placeholder || "";
        if (model.state.disabled) input.disabled = true;

        bindTextInput(model, el, input, {submit: true});

        el.appendChild(label);
        el.appendChild(input);
        return el;
    }
    renderPassword.update = function(model, el) {
        var input = el.querySelector("input[type=password]");
        if (input && document.activeElement !== input) {
            input.value = model.state.value || "";
        }
        if (input) input.disabled = model.state.disabled || false;
    };

    // --- Combobox ---
    // A Text with suggestions (.options, not _options_labels). The kernel
    // accepts any value, so ensure_option is enforced here as in JupyterLab:
    // only listed options are sent, other text is marked invalid.
    function comboboxAccepts(model, value) {
        return !model.state.ensure_option || (model.state.options || []).indexOf(value) !== -1;
    }

    function renderCombobox(model) {
        var el = document.createElement("div");
        el.className = "widget-combobox";

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = "text";
        input.value = model.state.value || "";
        input.placeholder = model.state.placeholder || "";
        input.setAttribute("list", "datalist_" + model.comm_id);
        bindTextInput(model, el, input, {submit: true, accept: function(v) { return comboboxAccepts(model, v); }});
        input.addEventListener("input", function() {
            input.classList.toggle("widget-input-invalid", !comboboxAccepts(model, input.value));
        });

        var datalist = document.createElement("datalist");
        datalist.id = "datalist_" + model.comm_id;

        el.appendChild(label);
        el.appendChild(input);
        el.appendChild(datalist);
        renderCombobox.update(model, el);
        return el;
    }
    renderCombobox.update = function(model, el) {
        var s = model.state, input = el.querySelector("input[type=text]"), datalist = el.querySelector("datalist");
        if (optionsChanged(el, s.options)) {
            datalist.textContent = "";
            var options = s.options || [];
            for (var i = 0; i < options.length; i++) {
                var o = document.createElement("option");
                o.value = options[i];
                datalist.appendChild(o);
            }
        }
        if (document.activeElement !== input) input.value = s.value || "";
        input.disabled = !!s.disabled;
        input.classList.toggle("widget-input-invalid", !comboboxAccepts(model, input.value));
    };

    // --- ColorPicker ---
    function renderColorPicker(model) {
        var el = document.createElement("div");
        el.className = "widget-colorpicker";

        var label = document.createElement("span");
        label.className = "widget-label";

        var colorInput = document.createElement("input");
        colorInput.type = "color";
        colorInput.value = model.state.value || "#000000";
        if (model.state.disabled) colorInput.disabled = true;

        el.appendChild(label);
        el.appendChild(colorInput);

        var hexDisplay = null;
        if (!model.state.concise) {
            hexDisplay = document.createElement("span");
            hexDisplay.className = "widget-color-hex";
            hexDisplay.textContent = model.state.value || "#000000";
            el.appendChild(hexDisplay);
        }

        colorInput.addEventListener("input", function() {
            model.state.value = colorInput.value;
            if (hexDisplay) hexDisplay.textContent = colorInput.value;
            sendStateUpdate(model.comm_id, {value: colorInput.value});
            syncOtherViews(model, el);
        });

        return el;
    }
    renderColorPicker.update = function(model, el) {
        var colorInput = el.querySelector("input[type=color]");
        if (colorInput && document.activeElement !== colorInput) {
            colorInput.value = model.state.value || "#000000";
        }
        var hex = el.querySelector(".widget-color-hex");
        if (hex) hex.textContent = model.state.value || "#000000";
        if (colorInput) colorInput.disabled = model.state.disabled || false;
    };

    // --- DatePicker / TimePicker / DatetimePicker / NaiveDatetimePicker ---
    // Wire format (ipywidgets trait_types): JS Date constructor fields with
    // 0-based months; times carry milliseconds. DatetimeModel values are UTC
    // (shown in browser-local time, as JupyterLab does); naive ones are wall
    // clock as-is. min/max use the same format.
    function pad2(n) { return String(n).padStart(2, "0"); }

    function dateJsonToInput(v) {
        return v ? String(v.year).padStart(4, "0") + "-" + pad2(v.month + 1) + "-" + pad2(v.date) : "";
    }
    function dateInputToJson(s) {
        var m = /^(\d{4,})-(\d{2})-(\d{2})$/.exec(s || "");
        return m ? { year: +m[1], month: m[2] - 1, date: +m[3] } : null;
    }
    function timeJsonToInput(v, withSeconds) {
        if (!v) return "";
        var ms = Math.round(v.milliseconds || 0);
        var t = pad2(v.hours) + ":" + pad2(v.minutes);
        if (withSeconds || v.seconds || ms) t += ":" + pad2(v.seconds || 0);
        if (ms) t += "." + String(ms).padStart(3, "0");
        return t;
    }
    function timeInputToJson(s) {
        var m = /^(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,3}))?)?$/.exec(s || "");
        if (!m) return null;
        return { hours: +m[1], minutes: +m[2], seconds: +(m[3] || 0),
                 milliseconds: m[4] ? +(m[4] + "00").slice(0, 3) : 0 };
    }
    function dateFields(d, utc) {
        return utc
            ? { year: d.getUTCFullYear(), month: d.getUTCMonth(), date: d.getUTCDate(), hours: d.getUTCHours(),
                minutes: d.getUTCMinutes(), seconds: d.getUTCSeconds(), milliseconds: d.getUTCMilliseconds() }
            : { year: d.getFullYear(), month: d.getMonth(), date: d.getDate(), hours: d.getHours(),
                minutes: d.getMinutes(), seconds: d.getSeconds(), milliseconds: d.getMilliseconds() };
    }
    function datetimeJsonToInput(v, utc) {
        if (!v) return "";
        if (utc) {
            var d = new Date(0);
            d.setUTCFullYear(v.year, v.month, v.date);
            d.setUTCHours(v.hours, v.minutes, v.seconds, v.milliseconds || 0);
            v = dateFields(d, false);
        }
        return dateJsonToInput(v) + "T" + timeJsonToInput(v, true);
    }
    function datetimeInputToJson(s, utc) {
        var i = (s || "").indexOf("T");
        if (i < 0) return null;
        var date = dateInputToJson(s.slice(0, i)), time = timeInputToJson(s.slice(i + 1));
        if (!date || !time) return null;
        var v = Object.assign(date, time);
        if (!utc) return v;
        var d = new Date(0);
        d.setFullYear(v.year, v.month, v.date);
        d.setHours(v.hours, v.minutes, v.seconds, v.milliseconds);
        return dateFields(d, true);
    }

    var DATETIME_KINDS = {
        DatePickerModel:    { type: "date", cls: "widget-datepicker",
                              toInput: dateJsonToInput, fromInput: dateInputToJson },
        TimeModel:          { type: "time", cls: "widget-timepicker",
                              toInput: function(v, step) { return timeJsonToInput(v, step < 60); },
                              fromInput: timeInputToJson },
        DatetimeModel:      { type: "datetime-local", cls: "widget-datetimepicker",
                              toInput: function(v) { return datetimeJsonToInput(v, true); },
                              fromInput: function(s) { return datetimeInputToJson(s, true); } },
        NaiveDatetimeModel: { type: "datetime-local", cls: "widget-datetimepicker",
                              toInput: function(v) { return datetimeJsonToInput(v, false); },
                              fromInput: function(s) { return datetimeInputToJson(s, false); } }
    };
    DATETIME_KINDS.DateModel = DATETIME_KINDS.DatePickerModel;
    DATETIME_KINDS.TimePickerModel = DATETIME_KINDS.TimeModel;

    function renderDateTime(model) {
        var kind = DATETIME_KINDS[model.model_name];
        var el = document.createElement("div");
        el.className = kind.cls;

        var label = document.createElement("span");
        label.className = "widget-label";

        var input = document.createElement("input");
        input.type = kind.type;
        input.addEventListener("change", function() {
            var value = kind.fromInput(input.value);
            if (value === null && input.value) return;   // partial entry
            model.state.value = value;
            sendStateUpdate(model.comm_id, { value: value });
            syncOtherViews(model, el);
        });

        el.appendChild(label);
        el.appendChild(input);
        renderDateTime.update(model, el);
        return el;
    }
    renderDateTime.update = function(model, el) {
        var kind = DATETIME_KINDS[model.model_name];
        var s = model.state;
        var input = el.querySelector("input");
        // Datetimes carry seconds, so allow them; dates step in days, times in seconds.
        var step = s.step != null ? s.step : (kind.type === "datetime-local" ? 1 : "");
        input.step = step;
        input.min = kind.toInput(s.min, step);
        input.max = kind.toInput(s.max, step);
        if (document.activeElement !== input) input.value = kind.toInput(s.value, step);
        input.disabled = !!s.disabled;
    };

    // --- TagsInput / ColorsInput / IntsInput / FloatsInput ---
    // Chips plus a trailing text input. Enter adds (text and color tags also
    // on "," and split a comma-separated entry; numbers keep "," as grouping),
    // Backspace on an empty input removes the last tag, x removes one, drag
    // and drop reorders. Entries must satisfy allowed_tags, allow_duplicates,
    // min/max (numbers) and be valid CSS colors (ColorsInput); a rejected entry
    // stays in the input, marked invalid.
    var TAG_KINDS = {
        TagsInputModel:   { cls: "widget-tagsinput" },
        ColorsInputModel: { cls: "widget-tagsinput widget-colorsinput", color: true },
        IntsInputModel:   { cls: "widget-tagsinput widget-intsinput", number: true, int: true },
        FloatsInputModel: { cls: "widget-tagsinput widget-floatsinput", number: true }
    };
    var _tagListSeq = 0;

    function tagText(kind, model, v) {
        return kind.number ? numberFormatter(model.state.format || (kind.int ? "d" : ".1f"))(v) : String(v);
    }

    // The tag value for an entry, or undefined when it is not acceptable
    // next to `current` tags.
    function tagValue(kind, model, text, current) {
        var s = model.state, v = String(text).trim();
        if (!v) return undefined;
        if (kind.number) {
            v = parseReadoutNumber(v);
            if (!Number.isFinite(v) || (kind.int && !Number.isInteger(v))) return undefined;
            if ((s.min != null && v < s.min) || (s.max != null && v > s.max)) return undefined;
        } else if (kind.color && !(window.CSS && CSS.supports("color", v))) {
            return undefined;
        }
        var allowed = s.allowed_tags || [];
        if (allowed.length && allowed.indexOf(v) === -1) return undefined;
        if (!s.allow_duplicates && current.indexOf(v) !== -1) return undefined;
        return v;
    }

    function setTags(kind, model, el, value) {
        model.state.value = value;
        sendStateUpdate(model.comm_id, { value: value });
        syncOtherViews(model, el);
        renderTagsInput.update(model, el);
    }

    function addTagsFromInput(kind, model, el) {
        var input = el._tagInput;
        var current = (model.state.value || []).slice(), rejected = [];
        var entries = kind.number ? [input.value] : input.value.split(",");
        for (var i = 0; i < entries.length; i++) {
            if (!entries[i].trim()) continue;
            var v = tagValue(kind, model, entries[i], current);
            if (v === undefined) rejected.push(entries[i].trim());
            else current.push(v);
        }
        input.value = rejected.join(", ");
        input.classList.toggle("widget-tag-input-invalid", rejected.length > 0);
        if (current.length !== (model.state.value || []).length) setTags(kind, model, el, current);
    }

    // Drop on a chip inserts before it; drop elsewhere in the box appends.
    function moveTag(kind, model, el, from, to) {
        var value = (model.state.value || []).slice();
        if (from < 0 || from >= value.length) return;
        var item = value.splice(from, 1)[0];
        if (to > from) to--;
        value.splice(to, 0, item);
        if (to !== from) setTags(kind, model, el, value);
    }

    function renderTagsInput(model) {
        var kind = TAG_KINDS[model.model_name];
        var el = document.createElement("div");
        el.className = kind.cls;

        var label = document.createElement("span");
        label.className = "widget-label";

        var box = document.createElement("div");
        box.className = "widget-tags";
        var input = document.createElement("input");
        input.type = "text";
        input.className = "widget-tag-input";
        var list = document.createElement("datalist");
        list.id = "widget-tags-" + (++_tagListSeq);
        input.setAttribute("list", list.id);
        box.appendChild(input);
        box.appendChild(list);

        el.appendChild(label);
        el.appendChild(box);
        el._tagBox = box;
        el._tagInput = input;
        el._tagList = list;

        box.addEventListener("click", function(e) {
            var close = e.target.closest(".widget-tag-close");
            if (close) {
                var value = (model.state.value || []).slice();
                value.splice(+close.parentNode.dataset.index, 1);
                setTags(kind, model, el, value);
            } else if (e.target === box) {
                input.focus();
            }
        });
        input.addEventListener("keydown", function(e) {
            if (e.key === "Enter" || (e.key === "," && !kind.number)) {
                e.preventDefault();
                addTagsFromInput(kind, model, el);
            } else if (e.key === "Backspace" && !input.value && (model.state.value || []).length) {
                e.preventDefault();
                setTags(kind, model, el, model.state.value.slice(0, -1));
            }
        });
        input.addEventListener("input", function() { input.classList.remove("widget-tag-input-invalid"); });

        box.addEventListener("dragstart", function(e) {
            var chip = e.target.closest(".widget-tag");
            if (!chip) return;
            el._dragFrom = +chip.dataset.index;
            e.dataTransfer.effectAllowed = "move";
            e.dataTransfer.setData("text/plain", chip.textContent);
        });
        box.addEventListener("dragover", function(e) {
            if (el._dragFrom == null) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = "move";
        });
        box.addEventListener("drop", function(e) {
            if (el._dragFrom == null) return;
            e.preventDefault();
            var chip = e.target.closest(".widget-tag");
            var from = el._dragFrom;
            el._dragFrom = null;
            moveTag(kind, model, el, from, chip ? +chip.dataset.index : (model.state.value || []).length);
        });
        box.addEventListener("dragend", function() { el._dragFrom = null; });

        renderTagsInput.update(model, el);
        return el;
    }
    renderTagsInput.update = function(model, el) {
        var kind = TAG_KINDS[model.model_name];
        var s = model.state, box = el._tagBox, input = el._tagInput;
        var old = box.querySelectorAll(":scope > .widget-tag");
        for (var i = 0; i < old.length; i++) box.removeChild(old[i]);
        var value = s.value || [];
        for (var j = 0; j < value.length; j++) {
            var chip = document.createElement("span");
            chip.className = "widget-tag";
            chip.dataset.index = j;
            chip.draggable = !s.disabled;
            if (s.tag_style) chip.dataset.tagStyle = s.tag_style;
            if (kind.color) {
                var swatch = document.createElement("span");
                swatch.className = "widget-tag-swatch";
                swatch.style.backgroundColor = value[j];
                chip.appendChild(swatch);
            }
            var text = document.createElement("span");
            text.className = "widget-tag-text";
            text.textContent = tagText(kind, model, value[j]);
            chip.appendChild(text);
            if (!s.disabled) {
                var close = document.createElement("button");
                close.type = "button";
                close.className = "widget-tag-close";
                close.textContent = "\u00d7";
                close.title = "Remove";
                chip.appendChild(close);
            }
            box.insertBefore(chip, input);
        }
        input.disabled = !!s.disabled;
        input.placeholder = s.placeholder || "";
        var list = el._tagList;
        list.textContent = "";
        var allowed = s.allowed_tags || [];
        for (var k = 0; k < allowed.length; k++) {
            var opt = document.createElement("option");
            opt.value = kind.number ? tagText(kind, model, allowed[k]) : allowed[k];
            list.appendChild(opt);
        }
    };

    // --- FileUpload ---
    function fileUploadStatusText(value) {
        if (!Array.isArray(value) || value.length === 0) return "";
        var names = [];
        for (var i = 0; i < value.length; i++) {
            if (value[i] && value[i].name) names.push(value[i].name);
        }
        return names.join(", ");
    }

    function renderFileUpload(model) {
        var el = document.createElement("div");
        el.className = "widget-fileupload";

        var btn = document.createElement("button");
        btn.className = "widget-button";
        setButtonContent(btn, model.state.icon, model.state.description || "Upload");
        if (model.state.disabled) btn.disabled = true;

        var fileInput = document.createElement("input");
        fileInput.type = "file";
        fileInput.style.display = "none";
        if (model.state.accept) fileInput.accept = model.state.accept;
        if (model.state.multiple) fileInput.multiple = true;

        var status = document.createElement("span");
        status.className = "widget-fileupload-status";
        // Pre-populate for late-joiners whose state.value is already set.
        status.textContent = fileUploadStatusText(model.state.value);

        btn.addEventListener("click", function() {
            fileInput.click();
        });

        fileInput.addEventListener("change", function() {
            var files = fileInput.files;
            if (files.length === 0) return;
            var names = [];
            for (var i = 0; i < files.length; i++) names.push(files[i].name);
            status.textContent = "Uploading: " + names.join(", ");

            var reads = [];
            for (var i = 0; i < files.length; i++) {
                (function(file) {
                    reads.push(new Promise(function(resolve, reject) {
                        var r = new FileReader();
                        r.onload = function() { resolve({ file: file, buf: r.result }); };
                        r.onerror = function() { reject(r.error || new Error("read failed")); };
                        r.readAsArrayBuffer(file);
                    }));
                })(files[i]);
            }

            Promise.all(reads).then(function(results) {
                // Build ipywidgets 8 FileUpload.value entries. `content` is a
                // buffer_paths placeholder - the kernel's _put_buffers will
                // inject the raw bytes at [value, i, content]. last_modified
                // is milliseconds since epoch; the kernel converts via
                // datetime.fromtimestamp(js['last_modified'] / 1000).
                var value = results.map(function(r) {
                    return {
                        name: r.file.name,
                        type: r.file.type || "",
                        size: r.file.size,
                        last_modified: r.file.lastModified,
                        content: null
                    };
                });
                var bufferPaths = results.map(function(_, i) {
                    return ["value", i, "content"];
                });
                var buffers = results.map(function(r) { return r.buf; });
                model.state.value = value;
                sendStateUpdate(model.comm_id, { value: value }, bufferPaths, buffers);
                status.textContent = names.join(", ");
            }).catch(function(err) {
                status.textContent = "Upload failed: " + (err && err.message ? err.message : err);
            });
        });

        el.appendChild(btn);
        el.appendChild(fileInput);
        el.appendChild(status);
        return el;
    }
    renderFileUpload.update = function(model, el) {
        var btn = el.querySelector("button");
        if (btn) {
            setButtonContent(btn, model.state.icon, model.state.description || "Upload");
            btn.disabled = model.state.disabled || false;
        }
        var status = el.querySelector(".widget-fileupload-status");
        if (status) {
            // Don't clobber transient "Uploading..." / "Upload failed: ..."
            // states on the uploader's own browser - leave those alone and
            // only refresh when we have a value to display.
            var text = fileUploadStatusText(model.state.value);
            if (text) status.textContent = text;
        }
    };

    // --- IntProgress ---
    function renderIntProgress(model) {
        var el = document.createElement("div");
        el.className = "widget-intprogress";

        var label = document.createElement("span");
        label.className = "widget-label";

        var container = document.createElement("div");
        container.className = "widget-progress-bar-container";

        var fill = document.createElement("div");
        fill.className = "widget-progress-bar-fill";
        if (model.state.bar_style) fill.dataset.barStyle = model.state.bar_style;

        var mn = model.state.min != null ? model.state.min : 0;
        var mx = model.state.max != null ? model.state.max : 100;
        var val = model.state.value != null ? model.state.value : 0;
        var pct = mx > mn ? ((val - mn) / (mx - mn)) * 100 : 0;

        if (model.state.orientation === "vertical") {
            el.classList.add("widget-progress-vertical");
            fill.style.height = pct + "%";
        } else {
            fill.style.width = pct + "%";
        }

        container.appendChild(fill);

        var readout = document.createElement("span");
        readout.className = "widget-readout";
        readout.textContent = val;

        el.appendChild(label);
        el.appendChild(container);
        el.appendChild(readout);
        return el;
    }
    renderIntProgress.update = function(model, el) {
        var fill = el.querySelector(".widget-progress-bar-fill");
        var readout = el.querySelector(".widget-readout");
        var mn = model.state.min != null ? model.state.min : 0;
        var mx = model.state.max != null ? model.state.max : 100;
        var val = model.state.value != null ? model.state.value : 0;
        var pct = mx > mn ? ((val - mn) / (mx - mn)) * 100 : 0;
        if (fill) {
            if (el.classList.contains("widget-progress-vertical")) {
                fill.style.height = pct + "%";
            } else {
                fill.style.width = pct + "%";
            }
            if (model.state.bar_style) fill.dataset.barStyle = model.state.bar_style;
        }
        if (readout) readout.textContent = val;
    };

    // --- FloatProgress ---
    function renderFloatProgress(model) {
        var el = document.createElement("div");
        el.className = "widget-floatprogress";

        var label = document.createElement("span");
        label.className = "widget-label";

        var container = document.createElement("div");
        container.className = "widget-progress-bar-container";

        var fill = document.createElement("div");
        fill.className = "widget-progress-bar-fill";
        if (model.state.bar_style) fill.dataset.barStyle = model.state.bar_style;

        var mn = model.state.min != null ? model.state.min : 0.0;
        var mx = model.state.max != null ? model.state.max : 1.0;
        var val = model.state.value != null ? model.state.value : 0.0;
        var pct = mx > mn ? ((val - mn) / (mx - mn)) * 100 : 0;

        if (model.state.orientation === "vertical") {
            el.classList.add("widget-progress-vertical");
            fill.style.height = pct + "%";
        } else {
            fill.style.width = pct + "%";
        }

        container.appendChild(fill);

        var readout = document.createElement("span");
        readout.className = "widget-readout";
        readout.textContent = parseFloat(val).toFixed(2);

        el.appendChild(label);
        el.appendChild(container);
        el.appendChild(readout);
        return el;
    }
    renderFloatProgress.update = function(model, el) {
        var fill = el.querySelector(".widget-progress-bar-fill");
        var readout = el.querySelector(".widget-readout");
        var mn = model.state.min != null ? model.state.min : 0.0;
        var mx = model.state.max != null ? model.state.max : 1.0;
        var val = model.state.value != null ? model.state.value : 0.0;
        var pct = mx > mn ? ((val - mn) / (mx - mn)) * 100 : 0;
        if (fill) {
            if (el.classList.contains("widget-progress-vertical")) {
                fill.style.height = pct + "%";
            } else {
                fill.style.width = pct + "%";
            }
            if (model.state.bar_style) fill.dataset.barStyle = model.state.bar_style;
        }
        if (readout) readout.textContent = parseFloat(val).toFixed(2);
    };

    // --- Valid ---
    // Check or times icon (JupyterLab's fa-check / fa-times); the readout
    // (default "Invalid") shows only while the value is invalid.
    function renderValid(model) {
        var el = document.createElement("div");
        el.className = "widget-valid";

        var label = document.createElement("span");
        label.className = "widget-label";

        var icon = document.createElement("i");
        icon.setAttribute("aria-hidden", "true");

        var readout = document.createElement("span");
        readout.className = "widget-valid-readout";

        el.appendChild(label);
        el.appendChild(icon);
        el.appendChild(readout);
        renderValid.update(model, el);
        return el;
    }
    renderValid.update = function(model, el) {
        var valid = !!model.state.value;
        var icon = el.querySelector(":scope > i");
        ensureIconCss();
        icon.className = "widget-valid-icon fa fa-fw " + (valid ? "fa-check" : "fa-times");
        icon.dataset.valid = valid ? "true" : "false";
        var readout = el.querySelector(":scope > .widget-valid-readout");
        readout.textContent = model.state.readout || "";
        readout.style.display = valid ? "none" : "";
    };

    // --- Image (requires buffer reconstitution from Phase 0) ---
    function renderImage(model) {
        var el = document.createElement("div");
        el.className = "widget-image";

        var img = document.createElement("img");
        var format = model.state.format || "png";
        if (model.state.value) {
            img.src = "data:image/" + format + ";base64," + model.state.value;
        }
        if (model.state.width) img.width = parseInt(model.state.width);
        if (model.state.height) img.height = parseInt(model.state.height);

        el.appendChild(img);
        return el;
    }
    renderImage.update = function(model, el) {
        var img = el.querySelector("img");
        if (img) {
            var format = model.state.format || "png";
            if (model.state.value) {
                img.src = "data:image/" + format + ";base64," + model.state.value;
            }
            if (model.state.width) img.width = parseInt(model.state.width);
            if (model.state.height) img.height = parseInt(model.state.height);
        }
    };

    // --- Video (requires buffer reconstitution from Phase 0) ---
    function renderVideo(model) {
        var el = document.createElement("div");
        el.className = "widget-video";

        var video = document.createElement("video");
        if (model.state.controls !== false) video.controls = true;
        if (model.state.loop) video.loop = true;
        if (model.state.autoplay) { video.autoplay = true; video.muted = true; }
        if (model.state.width) video.width = parseInt(model.state.width);
        if (model.state.height) video.height = parseInt(model.state.height);

        if (model.state.value) {
            var format = model.state.format || "mp4";
            var binary = atob(model.state.value);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            var blob = new Blob([bytes], {type: "video/" + format});
            video.src = URL.createObjectURL(blob);
            el._blobUrl = video.src;
        }

        el.appendChild(video);
        return el;
    }
    renderVideo.update = function(model, el) {
        var video = el.querySelector("video");
        if (video && model.state.value) {
            // Revoke old blob URL to prevent memory leaks
            if (el._blobUrl) URL.revokeObjectURL(el._blobUrl);
            var format = model.state.format || "mp4";
            var binary = atob(model.state.value);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            var blob = new Blob([bytes], {type: "video/" + format});
            video.src = URL.createObjectURL(blob);
            el._blobUrl = video.src;
        }
    };

    // --- Audio (requires buffer reconstitution from Phase 0) ---
    function renderAudio(model) {
        var el = document.createElement("div");
        el.className = "widget-audio";

        var audio = document.createElement("audio");
        if (model.state.controls !== false) audio.controls = true;
        if (model.state.loop) audio.loop = true;
        if (model.state.autoplay) { audio.autoplay = true; }

        if (model.state.value) {
            var format = model.state.format || "mp3";
            var binary = atob(model.state.value);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            var blob = new Blob([bytes], {type: "audio/" + format});
            audio.src = URL.createObjectURL(blob);
            el._blobUrl = audio.src;
        }

        el.appendChild(audio);
        return el;
    }
    renderAudio.update = function(model, el) {
        var audio = el.querySelector("audio");
        if (audio && model.state.value) {
            if (el._blobUrl) URL.revokeObjectURL(el._blobUrl);
            var format = model.state.format || "mp3";
            var binary = atob(model.state.value);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            var blob = new Blob([bytes], {type: "audio/" + format});
            audio.src = URL.createObjectURL(blob);
            el._blobUrl = audio.src;
        }
    };

    // --- Play ---
    // ipywidgets 8 traits: playing / repeat / show_repeat. One timer per MODEL
    // (so two views do not double the speed), stepping like JupyterLab's
    // PlayModel: +step every interval ms; at max it wraps when repeat is on,
    // else pauses; play at max restarts from min. The timer follows changes of
    // `playing`, so kernel-side play.playing = True starts it too.
    function playSet(model, changes) {
        Object.assign(model.state, changes);
        sendStateUpdate(model.comm_id, changes);
        var views = pruneViews(model);
        for (var i = 0; i < views.length; i++) updateWidgetView(model, views[i]);
    }

    function playTick(model) {
        model._playTimer = null;
        var s = model.state;
        if (!s.playing) return;
        var next = s.value + (s.step || 1);
        if (next <= s.max) {
            playSet(model, { value: next });
        } else if (s.repeat) {
            playSet(model, { value: s.min });
        } else {
            playSet(model, { playing: false });
            return;
        }
        model._playTimer = setTimeout(function() { playTick(model); }, s.interval || 100);
    }

    function syncPlayTimer(model) {
        var playing = !!model.state.playing;
        if (playing === !!model._playWasPlaying) return;
        model._playWasPlaying = playing;
        clearTimeout(model._playTimer);
        model._playTimer = null;
        if (!playing) return;
        if (model.state.value >= model.state.max) {
            playSet(model, { value: model.state.min });
            model._playTimer = setTimeout(function() { playTick(model); }, model.state.interval || 100);
        } else {
            playTick(model);
        }
    }

    function renderPlay(model) {
        var el = document.createElement("div");
        el.className = "widget-play";

        var label = document.createElement("span");
        label.className = "widget-label";

        var controls = document.createElement("div");
        controls.className = "widget-play-controls";
        function button(title, onClick) {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "widget-play-btn";
            btn.title = title;
            btn.addEventListener("click", onClick);
            controls.appendChild(btn);
            return btn;
        }
        var playPause = button("Play", function() { playSet(model, { playing: !model.state.playing }); });
        var stop = button("Stop", function() { playSet(model, { playing: false, value: model.state.min }); });
        var repeat = button("Repeat", function() { playSet(model, { repeat: !model.state.repeat }); });
        setButtonContent(stop, "stop", "");
        setButtonContent(repeat, "retweet", "");

        var valueDisplay = document.createElement("span");
        valueDisplay.className = "widget-play-value";

        el.appendChild(label);
        el.appendChild(controls);
        el.appendChild(valueDisplay);
        el._play = { playPause: playPause, stop: stop, repeat: repeat, value: valueDisplay };
        renderPlay.update(model, el);
        return el;
    }
    renderPlay.update = function(model, el) {
        var s = model.state, p = el._play;
        setButtonContent(p.playPause, s.playing ? "pause" : "play", "");
        p.playPause.title = s.playing ? "Pause" : "Play";
        p.repeat.style.display = s.show_repeat === false ? "none" : "";
        p.repeat.setAttribute("aria-pressed", s.repeat ? "true" : "false");
        p.playPause.disabled = p.stop.disabled = p.repeat.disabled = !!s.disabled;
        p.value.textContent = s.value != null ? s.value : "";
        syncPlayTimer(model);
    };

    // --- Tab / Accordion / Stack ---
    // Panels are rebuilt only when the children list changes (children set
    // after display); titles and selected_index follow every update.
    // selected_index None selects nothing (no tab, all sections closed, empty
    // stack), as in JupyterLab. Lookups stay on direct children so nested
    // containers keep their own state.
    function childKeyChanged(model, el) {
        var key = (model.state.children || []).join(",");
        if (el._childKey === key) return false;
        el._childKey = key;
        return true;
    }

    function childModelId(ref) { return ref.replace("IPY_MODEL_", ""); }

    function selectContainerIndex(model, el, index) {
        model.state.selected_index = index;
        sendStateUpdate(model.comm_id, { selected_index: index });
        syncOtherViews(model, el);
        RENDERERS[model.model_name].update(model, el);
    }

    function renderTab(model) {
        var el = document.createElement("div");
        el.className = "widget-tab";
        var bar = document.createElement("div");
        bar.className = "widget-tab-bar";
        var content = document.createElement("div");
        content.className = "widget-tab-content";
        el.appendChild(bar);
        el.appendChild(content);
        bar.addEventListener("click", function(e) {
            var btn = e.target.closest(".widget-tab-btn");
            if (btn && model.state.selected_index !== +btn.dataset.index) {
                selectContainerIndex(model, el, +btn.dataset.index);
            }
        });
        renderTab.update(model, el);
        return el;
    }
    renderTab.update = function(model, el) {
        var bar = el.querySelector(":scope > .widget-tab-bar");
        var content = el.querySelector(":scope > .widget-tab-content");
        if (childKeyChanged(model, el)) {
            bar.innerHTML = "";
            content.innerHTML = "";
            var children = model.state.children || [];
            for (var i = 0; i < children.length; i++) {
                var btn = document.createElement("button");
                btn.type = "button";
                btn.className = "widget-tab-btn";
                btn.dataset.index = i;
                bar.appendChild(btn);
                var panel = document.createElement("div");
                panel.className = "widget-tab-panel";
                content.appendChild(panel);
                renderWidgetView(childModelId(children[i]), panel);
            }
        }
        var titles = model.state.titles || [], sel = model.state.selected_index;
        for (var j = 0; j < bar.children.length; j++) {
            bar.children[j].textContent = titles[j] || ("Tab " + j);
            bar.children[j].classList.toggle("active", j === sel);
            content.children[j].classList.toggle("widget-tab-visible", j === sel);
        }
    };

    function renderAccordion(model) {
        var el = document.createElement("div");
        el.className = "widget-accordion";
        el.addEventListener("click", function(e) {
            var header = e.target.closest(".widget-accordion-header");
            // A nested accordion's header bubbles here too; it is not ours.
            if (!header || header.parentNode.parentNode !== el) return;
            var i = +header.dataset.index;
            selectContainerIndex(model, el, model.state.selected_index === i ? null : i);
        });
        renderAccordion.update(model, el);
        return el;
    }
    renderAccordion.update = function(model, el) {
        if (childKeyChanged(model, el)) {
            el.innerHTML = "";
            var children = model.state.children || [];
            for (var i = 0; i < children.length; i++) {
                var panel = document.createElement("div");
                panel.className = "widget-accordion-panel";
                var header = document.createElement("button");
                header.type = "button";
                header.className = "widget-accordion-header";
                header.dataset.index = i;
                var body = document.createElement("div");
                body.className = "widget-accordion-body";
                panel.appendChild(header);
                panel.appendChild(body);
                el.appendChild(panel);
                renderWidgetView(childModelId(children[i]), body);
            }
        }
        var titles = model.state.titles || [], sel = model.state.selected_index;
        for (var j = 0; j < el.children.length; j++) {
            el.children[j].children[0].textContent = titles[j] || ("Section " + j);
            el.children[j].children[1].classList.toggle("open", j === sel);
        }
    };

    function renderStack(model) {
        var el = document.createElement("div");
        el.className = "widget-stack";
        renderStack.update(model, el);
        return el;
    }
    renderStack.update = function(model, el) {
        if (childKeyChanged(model, el)) {
            el.innerHTML = "";
            var children = model.state.children || [];
            for (var i = 0; i < children.length; i++) {
                var panel = document.createElement("div");
                panel.className = "widget-stack-panel";
                el.appendChild(panel);
                renderWidgetView(childModelId(children[i]), panel);
            }
        }
        var sel = model.state.selected_index;
        for (var j = 0; j < el.children.length; j++) {
            el.children[j].classList.toggle("widget-stack-visible", j === sel);
        }
    };

    // --- Link / DirectionalLink (invisible - jslink/jsdlink) ---
    function renderLink(model) {
        var el = document.createElement("span");
        el.style.display = "none";
        return el;
    }
    renderLink.update = function() {};

    // ===== Cell Execution =====

    window.runJupyterCode = async function(button) {
        var container = button.parentElement.parentElement;
        var codeContainer = container.querySelector('.jupyter-code');
        var outputArea = container.querySelector('.jupyter-output');
        var formattedCode = container.querySelector(".jupyter-formatted");

        // Sync CM → textarea if edit mode is active BEFORE reading code value
        var editButton = container.querySelector(".jupyter-edit");
        if (editButton.ariaPressed === "true") {
            var editEntry = cmInstances.get(container);
            if (editEntry) {
                codeContainer.value = editEntry.view.state.doc.toString();
                editEntry.cmContainer.style.display = "none";
            }
            editButton.ariaPressed = "false";
            update_formatted_code(button);
        }

        var code = codeContainer.value;

        // cell_id only routes execution results back to THIS cell's output area;
        // it must be unique per DOM element, not per code text. Two cells with
        // identical code (common once the same page is embedded, or a shared
        // boilerplate cell is transcluded onto a page that already has one) would
        // otherwise share a single pendingExecutions slot and cross-wire their
        // output / stick a run button. Assign a stable unique id on first run
        // (content hash for readability + a monotonic suffix) and reuse it for
        // every later run of the same cell. The kernel just echoes cell_id back,
        // so its format is free to change and nothing persists on it.
        var cellId = container.dataset.execId;
        if (!cellId) {
            window.__jupyterCellSeq = (window.__jupyterCellSeq || 0) + 1;
            cellId = (container.dataset.cellHash || "cell") + "-" + window.__jupyterCellSeq;
            container.dataset.execId = cellId;
        }

        // Clear and show output
        outputArea.innerHTML = "";
        formattedCode.style.display = "none";
        outputArea.style.display = "block";
        codeContainer.style.display = "none";

        // Disable button
        button.disabled = true;
        var originalText = button.innerText;
        button.innerText = "\u{1F680}";
        button.title = "Running...";

        // Register pending execution
        pendingExecutions[cellId] = {
            button: button,
            outputArea: outputArea,
            originalText: originalText
        };

        try {
            var ws = await getOrCreateSocket();
            if (ws.readyState !== WebSocket.OPEN) {
                throw new Error("WebSocket not open");
            }
            ws.send(JSON.stringify({
                action: "execute",
                code: code,
                cell_id: cellId
            }));
        } catch (err) {
            outputArea.insertAdjacentHTML('beforeend', "<pre>[Connection Error]</pre>");
            button.disabled = false;
            button.innerText = originalText;
            button.title = "Run";
            delete pendingExecutions[cellId];
        }
    };

    // ===== Existing functions (preserved) =====

    window.runJupyterEdit = function(button) {
        var container = button.parentElement.parentElement;
        var codeContainer = container.querySelector('.jupyter-code');
        var outputArea = container.querySelector('.jupyter-output');
        var formattedCode = container.querySelector(".jupyter-formatted");

        if (button.ariaPressed === "true") {
            // Toggle OFF: sync CM → textarea, show formatted code
            button.ariaPressed = "false";
            var offEntry = cmInstances.get(container);
            if (offEntry) {
                codeContainer.value = offEntry.view.state.doc.toString();
                offEntry.cmContainer.style.display = "none";
            }
            update_formatted_code(button);
            formattedCode.style.display = "block";
            outputArea.style.display = "none";
            codeContainer.style.display = "none";
        } else {
            // Toggle ON: show CM editor (create on first use)
            button.ariaPressed = "true";
            formattedCode.style.display = "none";
            outputArea.style.display = "none";
            codeContainer.style.display = "none"; // keep textarea always hidden

            if (typeof CMEditor === 'undefined') {
                // Graceful fallback if bundle not loaded
                codeContainer.style.display = "block";
                return;
            }

            var onEntry = cmInstances.get(container);
            if (!onEntry) {
                // First open: create CM instance
                var themeComp = new CMEditor.Compartment();
                var cmContainer = document.createElement('div');
                cmContainer.className = 'jupyter-cm-editor';
                cmContainer.style.cssText = 'resize:vertical; overflow:hidden; height:200px; min-height:60px; border:1px solid #888;';
                codeContainer.insertAdjacentElement('afterend', cmContainer);

                var view = new CMEditor.EditorView({
                    parent: cmContainer,
                    state: CMEditor.EditorState.create({
                        doc: codeContainer.value,
                        extensions: [
                            CMEditor.lineNumbers(),
                            CMEditor.highlightActiveLine(),
                            CMEditor.drawSelection(),
                            CMEditor.bracketMatching(),
                            CMEditor.closeBrackets(),
                            CMEditor.indentUnit.of("    "),
                            CMEditor.indentOnInput(),
                            CMEditor.history(),
                            CMEditor.highlightSelectionMatches(),
                            CMEditor.syntaxHighlighting(CMEditor.defaultHighlightStyle, { fallback: true }),
                            CMEditor.python(),
                            CMEditor.keymap.of([
                                CMEditor.indentWithTab,
                                ...CMEditor.closeBracketsKeymap,
                                ...CMEditor.defaultKeymap,
                                ...CMEditor.searchKeymap,
                                ...CMEditor.historyKeymap,
                            ]),
                            themeComp.of(cmGetTheme()),
                            CMEditor.EditorView.theme({
                                "&": { height: "100%" },
                                ".cm-scroller": { overflow: "auto" },
                                ".cm-content": { fontFamily: "'Courier New', Courier,monospace", fontSize: "13pt" },
                                ".cm-gutters": { fontFamily: "'Courier New', Courier,monospace", fontSize: "13pt" },
                            }),
                        ],
                    }),
                });
                onEntry = { view, cmContainer, themeComp };
                cmInstances.set(container, onEntry);
                new ResizeObserver(() => view.requestMeasure()).observe(cmContainer);
            } else {
                // Subsequent open: just show existing CM
                onEntry.cmContainer.style.display = "block";
            }
            onEntry.view.focus();
        }
    };

    window.runJupyterClear = function(button) {
        var container = button.parentElement.parentElement;
        var codeContainer = container.querySelector('.jupyter-code');
        var outputArea = container.querySelector('.jupyter-output');
        var formattedCode = container.querySelector(".jupyter-formatted");
        outputArea.innerHTML = "";

        var editButton = container.querySelector(".jupyter-edit");
        editButton.ariaPressed = "false";

        // Reset CM to original code if instance exists
        var clearEntry = cmInstances.get(container);
        if (clearEntry) {
            clearEntry.view.dispatch({
                changes: { from: 0, to: clearEntry.view.state.doc.length, insert: codeContainer.defaultValue }
            });
            clearEntry.cmContainer.style.display = "none";
        }

        formattedCode.style.display = "block";
        outputArea.style.display = "none";
        codeContainer.style.display = "none";

        codeContainer.value = codeContainer.defaultValue;
        update_formatted_code(button);
    };

})();

async function update_formatted_code(button) {
    const container = button.parentElement.parentElement;
    const codeContainer = container.querySelector('.jupyter-code');
    const formattedCode = container.querySelector(".jupyter-formatted");
    const code = codeContainer.value;

    const payload = {
        code: code,
        attrs: {class: "language-python"}
    };

    const response = await fetch("/api/markdown/code/", {
        method: "POST",
        headers: {
            'Content-Type': 'application/json',
        },
        body: JSON.stringify(payload)
    });

    const new_formatted_code = await response.text();
    formattedCode.innerHTML = new_formatted_code;
}
