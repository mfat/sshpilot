"""Builds the self-contained HTML shell for the embedded (Cursor-model) terminal.

The embedded PyXterm backend loads this once via ``WebView.load_html`` — xterm.js +
addons inlined (no CDN, no ``resource://`` which WebKit can't resolve, no server).
The page talks to Python over a WebKit ``UserContentManager`` script-message handler
(``window.webkit.messageHandlers.sshpilotPty``); Python writes output back via
``evaluate_javascript("window.term.write(…)")``.

Kept WebKit-free so it is unit-testable headlessly (``tests/test_xterm_shell.py``).
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Optional

# xterm.js asset layout mirrors Debian's libjs-xterm (see debian/rules + app.py).
_CORE = "xterm.js"
_CSS = "xterm.css"
_ADDONS = (
    os.path.join("addons", "fit", "xterm-addon-fit.js"),
    os.path.join("addons", "webLinks", "xterm-addon-web-links.js"),
    os.path.join("addons", "search", "xterm-addon-search.js"),
)


# Injected verbatim into the page (plain string: no f-string brace doubling).
# Kept out of the HTML template so tests can run it under a JS engine.
SELECTION_MOUSE_REPORT_GUARD_JS = """
  // Shift+drag is the local-selection override while a remote app owns the
  // mouse (xterm.js: SelectionService.shouldForceSelection; VTE checks the
  // Shift mask for the same purpose). xterm.js honours it for the press -- a
  // Shift+mousedown is never reported -- but the mouseup listener it installs
  // for the UP protocol never re-checks the modifier, so the *release* is
  // still reported. That stray report is wrong on the wire (the app sees a
  // release for a press it never got) and it also destroys the selection the
  // user just made: reports leave through CoreService.triggerDataEvent, and
  // SelectionService clears the selection on any user input. VTE emits
  // nothing at all for a Shift+drag; match it by dropping every report
  // between a forced-selection press and its release.
  function installSelectionMouseReportGuard(term, doc) {
    const core = term && term._core;
    const selection = core && core._selectionService;
    const mouse = core && core.coreMouseService;
    if (!selection || !mouse || typeof mouse.triggerMouseEvent !== "function") return false;
    if (typeof selection.shouldForceSelection !== "function") return false;
    let selecting = false;
    // Observers only, never claiming the event: capture for the press so the
    // flag is set before any xterm.js handler runs, bubble for the release so
    // it outlives them.
    doc.addEventListener("mousedown", function (ev) {
      selecting = !!selection.shouldForceSelection(ev);
    }, true);
    doc.addEventListener("mouseup", function () {
      selecting = false;
    }, false);
    const trigger = mouse.triggerMouseEvent.bind(mouse);
    mouse.triggerMouseEvent = function (ev) {
      if (selecting) return false;
      return trigger(ev);
    };
    return true;
  }
"""


def asset_dir() -> str:
    """Resolve the xterm.js asset dir: env override → system libjs-xterm → bundled."""
    env = os.environ.get("PYXTERMJS_ASSETS_DIR")
    if env and os.path.isdir(env):
        return env
    system = "/usr/share/javascript/xterm"
    if os.path.isdir(system):
        return system
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "vendor", "pyxtermjs", "xterm")


def assets_available() -> bool:
    """Whether xterm.js can be loaded from ``asset_dir()``.

    The Debian package drops the bundled copy for the system libjs-xterm;
    repackaged elsewhere (the AUR ``sshpilot-bin`` unpacks the .deb on Arch,
    which has no libjs-xterm) neither exists and the page stays blank (#1382).
    """
    return os.path.isfile(os.path.join(asset_dir(), _CORE))


def _read(rel: str) -> str:
    with open(os.path.join(asset_dir(), rel), encoding="utf-8") as f:
        return f.read()


def build_shell_html(
    theme: Optional[dict] = None,
    font_family: Optional[str] = None,
    font_size: Optional[float] = None,
    background: str = "#000000",
) -> str:
    """Return one self-contained HTML document for the embedded terminal.

    ``theme`` is an xterm.js theme dict (or None). ``font_family``/``font_size``
    seed the initial Terminal options; ``font_size`` is CSS pixels (xterm.js
    units). Runtime changes still go through the backend's ``apply_theme``/
    ``set_font`` JS injection, which converts Pango points → CSS pixels.
    """
    if theme is None and font_family is None and font_size is None and background == "#000000":
        return _build_default_shell_html()
    return _build_shell_html_impl(theme, font_family, font_size, background)


@lru_cache(maxsize=1)
def _build_default_shell_html() -> str:
    return _build_shell_html_impl(None, None, None, "#000000")


def _build_shell_html_impl(
    theme: Optional[dict],
    font_family: Optional[str],
    font_size: Optional[float],
    background: str,
) -> str:
    core = _read(_CORE)
    css = _read(_CSS)
    addons = "\n".join(f"<script>{_read(a)}</script>" for a in _ADDONS)

    opts = {
        "cursorBlink": True,
        "scrollback": 1000,
        "macOptionIsMeta": True,
        # Required for SearchAddon decorations / overview ruler (proposed API).
        # https://xtermjs.org/docs/api/terminal/interfaces/iterminaloptions/
        "allowProposedApi": True,
    }
    if theme:
        opts["theme"] = theme
    if font_family:
        opts["fontFamily"] = font_family
    if font_size:
        opts["fontSize"] = font_size
    opts_json = json.dumps(opts)

    # NOTE: braces in the JS are literal; this is a plain f-string only for the
    # few interpolated values, all JSON-encoded, so no injection surface.
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"/><title>sshPilot Terminal</title>
<style>{css}
  /* height:100% (not 100vh): WebView viewport and vh can disagree, leaving a
     gap. Page background must match term theme — fit() only paints whole rows. */
  html, body {{ margin:0; padding:0; width:100%; height:100%; overflow:hidden;
               background:{json.dumps(background)[1:-1]}; }}
  /* Same inner padding as the VTE backend (terminalwidget vte-terminal),
     so the prompt clears the card edge; border-box keeps fit() sizing right. */
  #terminal {{ width:100%; height:100%; background:inherit;
              padding:4px 8px; box-sizing:border-box; }}
  .xterm, .xterm-viewport, .xterm-screen {{ height:100% !important; }}
  /* Autocomplete popup (window.sshpilotAC); panel/accent colors set at show time. */
  #ac {{ position:absolute; display:none; z-index:10; max-height:16em; overflow:hidden;
        border:2px solid var(--ac-accent, #58a6ff); border-radius:8px;
        box-shadow:0 6px 20px rgba(0,0,0,.55), 0 0 0 1px rgba(255,255,255,.08) inset;
        white-space:pre; font-weight:700; letter-spacing:.01em; }}
  .ac-row {{ padding:3px 10px; cursor:pointer; overflow:hidden; text-overflow:ellipsis;
            max-width:60ch; font-weight:700; }}
  .ac-row:hover {{ background:var(--ac-hover, rgba(88,166,255,.22)); }}
  .ac-sel, .ac-sel:hover {{
    background:var(--ac-sel, #1f6feb) !important;
    color:var(--ac-sel-fg, #ffffff) !important;
  }}
</style>
<script>{core}</script>
{addons}
</head><body>
<div id="terminal"></div>
<div id="ac"></div>
<script>
{SELECTION_MOUSE_REPORT_GUARD_JS}
  const term = new Terminal({opts_json});
  // True only while SearchAddon is selecting a match (see window.sshpilotSearch).
  var selectionFromSearch = false;
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  const searchAddon = new SearchAddon.SearchAddon({{ highlightLimit: 1000 }});
  term.loadAddon(searchAddon);
  term.searchAddon = searchAddon;
  window.term = term; window.fit = fit;
  // SearchAddon → Python (found/not-found + decoration result counts).
  // https://github.com/xtermjs/xterm.js/blob/master/addons/addon-search/typings/addon-search.d.ts
  if (searchAddon.onDidChangeResults) {{
    searchAddon.onDidChangeResults(e => {{
      send({{
        type: "search-results",
        resultIndex: e.resultIndex,
        resultCount: e.resultCount
      }});
    }});
  }}
  window.sshpilotSearch = function (payload) {{
    if (!window.term || !window.term.searchAddon || !payload || !payload.term) {{
      send({{ type: "search-result", found: false, resultIndex: -1, resultCount: 0 }});
      return false;
    }}
    const opts = payload.opts || {{}};
    // SearchAddon selects the hit synchronously, so onSelectionChange fires
    // inside this call — tag it so copy-on-select does not overwrite the
    // clipboard with every match the user steps through.
    let found;
    selectionFromSearch = true;
    try {{
      found = payload.forward
        ? window.term.searchAddon.findNext(payload.term, opts)
        : window.term.searchAddon.findPrevious(payload.term, opts);
    }} finally {{
      selectionFromSearch = false;
    }}
    send({{
      type: "search-result",
      found: !!found,
      forward: !!payload.forward,
      resultIndex: -1,
      resultCount: 0
    }});
    return !!found;
  }};

  function send(o) {{
    try {{ window.webkit.messageHandlers.sshpilotPty.postMessage(JSON.stringify(o)); }}
    catch (e) {{ /* handler not registered yet */ }}
  }}
  // Programmatic input path (feed_child/broadcast can also go straight to the PTY).
  window.ptySend = function (o) {{ send(o); return true; }};
  // Sticky scroll (webssh-style): only pin to bottom after write if the user was
  // already there — don't yank the viewport during a flood while reading history.
  function _isAtBottom() {{
    const buf = term.buffer && term.buffer.active;
    if (!buf) return true;
    return buf.viewportY >= buf.baseY;
  }}
  // Flow control: optional write callback → write-ack so Python can pause the PTY
  // when xterm.js falls behind (https://xtermjs.org/docs/guides/flowcontrol/).
  function _termWrite(text, ack) {{
    if (!window.term) return;
    const stick = _isAtBottom();
    term.write(text, function () {{
      if (stick) {{
        try {{ term.scrollToBottom(); }} catch (e) {{}}
      }}
      if (ack) send({{ type: "write-ack" }});
    }});
  }}
  window.termWrite = _termWrite;
  // One-shot bulk flush from Python (preready buffer) — base64 avoids N JSON
  // escapes and a single term.write paints the whole backlog.
  window.termWriteB64 = function (b64, ack) {{
    if (!window.term) return;
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    _termWrite(new TextDecoder().decode(bytes), !!ack);
  }};

  // Link handling per https://xtermjs.org/docs/guides/link-handling/ —
  // one shared handler for pattern URLs (web-links) and OSC 8
  // (term.options.linkHandler). Default window.open() is blocked in WebKitGTK,
  // so activate bridges to Python. Hover/leave feed GTK Open/Copy Link.
  // Ctrl+click (Cmd+click on macOS) required to open — same as typical terminals.
  function isMacPlatform() {{
    return typeof navigator !== "undefined" && /Mac/i.test(navigator.platform || "");
  }}
  function activateLink(event, uri) {{
    if (!(isMacPlatform() ? event.metaKey : event.ctrlKey)) return;
    send({{ type: "open-url", url: uri }});
  }}
  const linkHandler = {{
    activate: (event, text, range) => {{ activateLink(event, text); }},
    hover: (event, text, range) => {{ send({{ type: "link-hover", url: text }}); }},
    leave: (event, text, range) => {{ send({{ type: "link-leave" }}); }},
    // Keep false: only http(s) reach the handler; Python also rejects other schemes.
    allowNonHttpProtocols: false
  }};
  term.loadAddon(new WebLinksAddon.WebLinksAddon(activateLink, linkHandler));
  term.options.linkHandler = linkHandler;

  term.open(document.getElementById("terminal"));
  installSelectionMouseReportGuard(term, document);
  term.onData(d => send({{ type: "input", data: d }}));
  // X10 mouse (Ubuntu 18.04/20.04 ncurses) is 8-bit and goes through onBinary,
  // not onData. SGR mouse is ASCII and stays on onData. Base64 keeps high
  // bytes intact across the JSON script-message bridge.
  term.onBinary(d => send({{ type: "input", encoding: "binary", data: btoa(d) }}));
  // OSC 0/2 title changes (remote shell prompt) — used as connect evidence.
  term.onTitleChange(t => send({{ type: "title", title: t }}));

  function fitToScreen() {{
    fit.fit();
    send({{ type: "resize", rows: term.rows, cols: term.cols }});
  }}
  function debounce(fn, ms) {{ let t; return function () {{ clearTimeout(t); t = setTimeout(fn, ms); }}; }}
  window.onresize = debounce(fitToScreen, 50);

  // Signal ready synchronously after the first fit so Python can flush the
  // preready PTY buffer without waiting two animation frames (measured ~30ms
  // cold-reload regression). Refine size + focus on the next frame.
  fit.fit();
  send({{ type: "ready", rows: term.rows, cols: term.cols }});
  requestAnimationFrame(() => {{
    fitToScreen();
    term.focus();
  }});

  // Autocomplete popup. Suggestion-only: no row highlighted until ↑/↓;
  // Tab always goes to the shell; Enter accepts only a highlighted row;
  // click always applies. Python drives via sshpilotAC.update(payload).
  window.sshpilotAC = (function () {{
    const el = document.getElementById("ac");
    let items = [], sel = -1, suppressed = false;

    function hide() {{ el.style.display = "none"; items = []; sel = -1; }}
    function visible() {{ return el.style.display === "block"; }}
    function hasSelection() {{ return sel >= 0 && sel < items.length; }}

    function accept(i, run) {{
      const it = items[i];
      if (it) send({{ type: "input", data: it.suffix + (run ? "\\r" : "") }});
      hide();
      term.focus();
    }}

    function render() {{
      el.innerHTML = "";
      items.forEach(function (it, i) {{
        const row = document.createElement("div");
        row.className = "ac-row" + (i === sel ? " ac-sel" : "");
        row.textContent = it.text;
        row.addEventListener("mousedown", function (ev) {{ ev.preventDefault(); accept(i, false); }});
        el.appendChild(row);
      }});
    }}

    function position() {{
      // Anchor to the helper textarea (true cursor box). Averaged cell math
      // is a few px off on the last row and the popup then overlaps the prompt.
      const screen = document.querySelector(".xterm-screen") || document.getElementById("terminal");
      if (!screen) return;
      const r = screen.getBoundingClientRect();
      const ch = r.height / Math.max(1, term.rows);
      const cw = r.width / Math.max(1, term.cols);
      const buf = term.buffer.active;
      const gap = 4;
      let cursorTop = r.top + buf.cursorY * ch;
      let cursorBottom = cursorTop + ch;
      let cursorLeft = r.left + buf.cursorX * cw;
      const ta = document.querySelector(".xterm-helper-textarea");
      if (ta) {{
        const tr = ta.getBoundingClientRect();
        if (tr.height > 0) {{
          cursorTop = tr.top;
          cursorBottom = tr.bottom;
          cursorLeft = tr.left;
        }}
      }}
      const spaceBelow = Math.max(0, r.bottom - cursorBottom - gap);
      const spaceAbove = Math.max(0, cursorTop - r.top - gap);
      el.style.display = "block";
      el.style.maxHeight = "";
      const naturalH = el.offsetHeight || (ch * 4);
      // Prefer above whenever there isn't a full natural popup below the cursor
      // (last row / near-bottom). Never clamp downward onto the prompt line.
      const placeAbove = spaceBelow < naturalH && spaceAbove >= ch;
      const avail = Math.max(ch, placeAbove ? spaceAbove : spaceBelow);
      el.style.maxHeight = avail + "px";
      el.style.overflowY = "auto";
      const h = el.offsetHeight;
      let y;
      if (placeAbove) {{
        y = cursorTop - gap - h;
        if (y < r.top) y = r.top;
      }} else {{
        y = cursorBottom + gap;
        if (y + h > r.bottom) y = Math.max(r.top, r.bottom - h);
      }}
      let x = cursorLeft;
      x = Math.max(r.left, Math.min(x, r.right - el.offsetWidth));
      el.style.left = x + "px";
      el.style.top = y + "px";
    }}

    function parseHex(c) {{
      if (!c || typeof c !== "string") return null;
      let h = c.trim();
      if (h[0] === "#") h = h.slice(1);
      if (h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
      if (h.length !== 6 || /[^0-9a-fA-F]/.test(h)) return null;
      return [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16)];
    }}
    function liftHex(hex, delta) {{
      const rgb = parseHex(hex);
      if (!rgb) return hex;
      return "#" + rgb.map(function (v) {{
        return Math.max(0, Math.min(255, v + delta)).toString(16).padStart(2, "0");
      }}).join("");
    }}
    function luma(hex) {{
      const rgb = parseHex(hex);
      return rgb ? (0.2126*rgb[0] + 0.7152*rgb[1] + 0.0722*rgb[2]) : 128;
    }}

    function update(p) {{
      if (!p || !p.items || !p.items.length) {{ hide(); suppressed = false; return; }}
      if (suppressed || term.buffer.active.type === "alternate") return;
      const t = term.options.theme || {{}};
      const bg = t.background || "#1e1e1e";
      const fg = t.foreground || "#ffffff";
      // Prefer bright ANSI blue / cursor — never the soft selection tint.
      const accent = t.brightBlue || t.blue || t.cursor || "#1f6feb";
      // Solid highlight fill (not translucent) so ↑/↓ selection is unmistakable.
      const selBg = parseHex(accent) ? accent : "#1f6feb";
      const selFg = luma(selBg) < 160 ? "#ffffff" : "#0d1117";
      // Lift the panel off the terminal bg so it reads as a distinct chrome layer.
      const panelBg = liftHex(bg, luma(bg) < 140 ? 36 : -36);
      el.style.background = panelBg;
      el.style.color = fg;
      el.style.fontFamily = term.options.fontFamily || "monospace";
      el.style.fontSize = (term.options.fontSize || 14) + "px";
      el.style.fontWeight = "700";
      el.style.setProperty("--ac-accent", accent);
      el.style.setProperty("--ac-sel", selBg);
      el.style.setProperty("--ac-sel-fg", selFg);
      el.style.setProperty("--ac-hover", "color-mix(in srgb, " + accent + " 28%, transparent)");
      items = p.items;
      sel = -1;  // no auto-highlight — user must ↑/↓ or click
      render();
      position();
    }}

    // keydown while visible; returns false when the key was consumed.
    function key(e) {{
      if (!items.length) return true;
      if (e.key === "ArrowDown") {{
        sel = hasSelection() ? (sel + 1) % items.length : 0;
        render();
        return false;
      }}
      if (e.key === "ArrowUp") {{
        sel = hasSelection() ? (sel - 1 + items.length) % items.length : items.length - 1;
        render();
        return false;
      }}
      // Tab / → always reach the shell (never auto-complete from the popup).
      if (e.key === "Tab" || e.key === "ArrowRight") return true;
      // Enter accepts only after the user has highlighted a row.
      if (e.key === "Enter") {{
        if (!hasSelection()) return true;
        accept(sel, true);
        return false;
      }}
      if (e.key === "Escape") {{ suppressed = true; hide(); return false; }}
      return true;
    }}

    term.onScroll(hide);
    window.addEventListener("resize", hide);
    return {{ update: update, hide: hide, visible: visible, key: key }};
  }})();

  // Copy/paste keyboard shortcuts. Bridge to Python so GTK owns the system
  // clipboard — navigator.clipboard cannot reliably read text copied in other
  // apps under WebKitGTK.
  term.attachCustomKeyEventHandler(function (e) {{
    // Returning false only stops xterm from handling the key — Tab still
    // triggers the browser's focus navigation unless preventDefault() runs.
    if (e.type === "keydown" && window.sshpilotAC.visible()
        && !e.ctrlKey && !e.altKey && !e.metaKey
        && !window.sshpilotAC.key(e)) {{
      e.preventDefault();
      return false;
    }}
    if (e.type !== "keydown") return true;
    const isMac = /Mac|iPhone|iPad/.test(navigator.platform || "");
    const clipboardModifier = isMac ? e.metaKey : (e.ctrlKey && e.shiftKey);
    // e.key is whatever the active layout typed, so under Cyrillic it is the
    // Cyrillic "es" rather than "c" and the shortcut silently vanished
    // (GH #1249). Fall back to e.code, which names the physical key, but only
    // when e.key is not a Latin letter -- the same rule the GTK side applies,
    // so Dvorak and Colemak keep copying from the key that actually types "c".
    const typed = (e.key || "").toLowerCase();
    const k = /^[a-z]$/.test(typed)
      ? typed
      : ({{ KeyC: "c", KeyV: "v" }}[e.code] || typed);
    // Report copy/paste keys even when pass-through is on so Python logs why
    // the shortcut never became a clipboard write (issue #1178).
    if (window.sshpilotShortcutPassthrough) {{
      if (clipboardModifier && (k === "c" || k === "v")) {{
        send({{ type: "clipboard-passthrough", key: k, hasSelection: term.hasSelection() }});
      }}
      return true;
    }}
    if (!clipboardModifier) return true;
    if (k === "v") {{ e.preventDefault(); send({{ type: "paste" }}); return false; }}
    if (k === "c") {{
      e.preventDefault();
      var selection = term.getSelection() || "";
      send({{
        type: "copy",
        text: selection,
        hasSelection: term.hasSelection(),
        selectionLength: selection.length
      }});
      term.focus();
      return false;
    }}
    return true;
  }});
  // WebKit's own paste would go past the question in terminal_paste_guard.py,
  // so Python does it. A middle click the remote program is told about must
  // not paste at all; WebKit does both.
  var clickIsForProgram = false;
  document.addEventListener("mousedown", function (e) {{
    clickIsForProgram = e.button === 1 && !e.shiftKey
      && !!term.modes && term.modes.mouseTrackingMode !== "none";
  }}, true);
  document.addEventListener("keydown", function () {{ clickIsForProgram = false; }}, true);
  document.addEventListener("paste", function (e) {{
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!clickIsForProgram) send({{ type: "paste" }});
  }}, true);
  // xterm.js fires onSelectionChange for every intermediate state of a drag
  // (SelectionService refreshes on each mouse move), unlike VTE which only
  // emits at drag end.  Report whether the drag is still in flight so
  // copy-on-select writes the clipboard once, when the selection settles.
  var selectionDragging = false;
  var selectionChangedWhileDragging = false;
  function sendSelectionChanged(dragging) {{
    send({{
      type: "selection-changed",
      hasSelection: term.hasSelection(),
      dragging: !!dragging,
      fromSearch: !!selectionFromSearch
    }});
  }}
  document.addEventListener("mousedown", function () {{
    selectionDragging = true;
    selectionChangedWhileDragging = false;
  }}, true);
  // Report every selection a release leaves behind, not only the ones
  // xterm.js announced: xterm.js (5.3, also Debian's libjs-xterm) stays
  // silent when a selection repeats the last range it reported and only
  // typing or output cleared it in between (clearSelection() keeps the old
  // range), so selecting the same cells again never reached copy-on-select.
  document.addEventListener("mouseup", function () {{
    if (!selectionDragging) return;
    selectionDragging = false;
    if (selectionChangedWhileDragging || term.hasSelection()) {{
      selectionChangedWhileDragging = false;
      sendSelectionChanged(false);
    }}
  }}, true);
  term.onSelectionChange(function () {{
    if (selectionDragging) selectionChangedWhileDragging = true;
    sendSelectionChanged(selectionDragging);
  }});
</script></body></html>"""
