"""Computer Use Linux MCP adapter server.

Exposes the Computer Use Linux facade as MCP tools over stdio so any MCP-capable
LLM client (Claude Desktop, Claude Code, custom harnesses) can see and
control the local desktop: GUI (AT-SPI accessibility tree) and terminal
(TUI/tmux) sessions.

Start:  python3 adapters/mcp/server.py
Transport: stdio (JSON-RPC on stdin/stdout, logs on stderr).
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Optional

# Make `import computer_use_linux` work regardless of the current working directory.
_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

_nr: Any = None
# Araçlar iş parçacığı havuzunda çalışabilir; çekirdek (AT-SPI, D-Bus, X)
# iş parçacığı güvenli değil — çağrılar sırayla. RLock: batch iç içe çağırır.
_lock = threading.RLock()
_depth = threading.local()      # iç içe araç çağrısı derinliği (batch, takma adlar)


def _compact(result: Any) -> Any:
    """En dış araç sonucunu tek satırlık JSON metnine çevir. SDK sözlük/liste
    sonucunu girintili (indent=2) yazar ve listedeki her öğeyi ayrı içerik
    bloğu yapar: modele giden token boşa artar. Görsel içeren sonuçlar
    (cul_screenshot) olduğu gibi kalır."""
    if isinstance(result, (str, bytes)) or result is None:
        return result
    if isinstance(result, (list, tuple)) and any(
            type(x).__name__ in ("Image", "Audio") or hasattr(x, "to_image_content") for x in result):
        return result
    import json
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)


def _get_desktop():
    """Lazy singleton for the Computer Use Linux facade.

    Built on first tool call so importing this module stays cheap and
    never fails just because a backend dependency is missing.
    """
    global _nr
    if _nr is None:
        from computer_use_linux import ComputerUseLinux
        _nr = ComputerUseLinux(long_lived=True)
    return _nr


def _tool_errors(fn):
    """Convert any unexpected exception into a clean ToolError message.

    Tracebacks are never sent to the model; only a short, readable reason.
    """
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        outer = not getattr(_depth, "n", 0)
        _depth.n = getattr(_depth, "n", 0) + 1
        try:
            with _lock:
                result = fn(*args, **kwargs)
            return _compact(result) if outer else result   # iç çağrı ham değeri alır
        except ToolError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            err = ToolError(f"{fn.__name__} failed: {code}: {exc}")
            if getattr(exc, "code", None):
                err.code = exc.code             # cul_batch adım sonucunda makine-okunur kod
            raise err from None
        finally:
            _depth.n -= 1

    return wrapper


mcp = MCPServer(
    name="computer-use-linux",
    instructions=(
        "Computer Use Linux: see and control this desktop and its terminals. "
        "Start with cul_observe (windows + open terminals). "
        "Prefer structure over pixels: cul_tree(interactive=True) gives "
        "element refs; cul_click(ref) presses them without moving the "
        "user's mouse; cul_click_text('Save') finds and presses in one call. "
        "BE FAST: plan several steps and send them in ONE cul_batch call "
        "(it stops at the first error and returns 'after' = what changed on "
        "screen, with refs for new elements) instead of one tool call per action "
        "plus a separate check. Use cul_wait instead of sleeping and re-reading. "
        "Old refs stay valid after the UI changes (they are matched by identity). "
        "When an app exposes no tree, call cul_screenshot, then "
        "cul_click_at(x, y, from_screenshot=True) with pixel coordinates read "
        "from that image. Terminals already open on the desktop (other CLI agents, "
        "ssh, builds) are read with cul_terminal_read and driven with "
        "cul_terminal_send. Refs are opaque strings; pass them back unchanged."
    ),
)


# ------------------------------------------------------------------ GUI tools
@mcp.tool(structured_output=False)
@_tool_errors
def cul_capabilities() -> dict:
    """Report which backends (GUI, TUI) are available and what they can do.

    Returns a dict with per-backend availability, human-readable detail, and
    missing system dependencies. Call this first to know what is possible.
    """
    return _get_desktop().capabilities()


@mcp.tool(structured_output=False)
@_tool_errors
def cul_observe(window_ref: str = "") -> dict:
    """One-shot snapshot: every window on screen and every open terminal.

    windows: ref, title, app, pid, focused, bounds (x, y, w, h in screen
    pixels). terminals: ref, program (foreground process), cwd, title.
    Call this first, and again after acting to verify the result.
    window_ref also returns that window's element tree in the same call.
    """
    nr = _get_desktop()
    snap: dict = {"capabilities": nr.capabilities(), "windows": [], "terminals": []}
    try:
        snap["windows"] = [w.to_dict() for w in nr.windows()]
    except Exception as e:                     # biri düşerse diğeri yine dönsün (HTTP ile aynı)
        snap["windows_error"] = str(e)
    try:
        snap["terminals"] = nr.terminals()
    except Exception as e:
        snap["terminals_error"] = str(e)
    if window_ref:
        snap["tree"] = nr.tree(window_ref)
    return snap


@mcp.tool(structured_output=False)
@_tool_errors
def cul_windows() -> list[dict]:
    """List every window on screen (KWin) with refs like win:{...}.

    Each entry has ref, title, app, pid, focused and bounds. Pass the ref to
    cul_window_action, cul_tree, cul_find or
    cul_screenshot(window_ref=...).
    """
    return [w.to_dict() for w in _get_desktop().windows()]


@mcp.tool(structured_output=False)
@_tool_errors
def cul_window_action(ref: str, action: str) -> bool:
    """Act on a window: action is 'activate' (raise + focus), 'minimize' or 'close'.

    Activate a window before typing into it. Returns False if the window no
    longer exists.
    """
    return bool(_get_desktop().window_action(ref, action))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_launch(argv: list[str], wait: float = 15.0) -> dict:
    """Start a program with accessibility switched on and return its new window.

    argv is the program and its arguments, e.g. ["vesktop"] or ["code", "."].
    Electron/Chromium apps (Discord, VS Code, Slack, Chrome) only expose their
    buttons when started with --force-renderer-accessibility; this adds it.
    Returns {"window": "win:{...}" or null, "electron": bool, "note": str}.
    A single-instance app that is already running ignores the flag: close it
    fully first. Never close the user's apps without asking.
    """
    return _get_desktop().launch(list(argv), wait)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_tree(window_ref: str = "", interactive: bool = False, root: str = "") -> str:
    """Snapshot a window's accessibility tree as indented readable text.

    Each line shows [role] name, actions like <click,set_text> and, for
    actionable elements, a snapshot ref like ref=@s7k2m9qx:e4 that
    cul_click / cul_set_text accept. Refs are tied to this
    snapshot: before acting, the element is re-identified by role, name and
    named ancestors; if the UI changed the action fails with STALE_REF or
    AMBIGUOUS_TARGET instead of hitting the wrong element - take a new tree.
    interactive=True keeps only actionable elements and their ancestors.
    root=<ref> returns only that element's subtree (drill into dense apps).
    Pass window_ref from cul_windows; empty string uses the first
    window. An empty Electron tree ends with a hint line.
    """
    return _get_desktop().tree(window_ref or None, interactive=interactive,
                                 root=root or None)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_find(query: str, window_ref: str = "") -> list[dict]:
    """Search the accessibility tree for elements whose name or value matches.

    Case-insensitive substring match. Returns interactive elements with their
    refs; pass a ref to cul_click or cul_set_text. window_ref
    restricts the search to one window; empty string searches all windows.
    """
    return [e.to_dict() for e in _get_desktop().find(query, window_ref or None)]


@mcp.tool(structured_output=False)
@_tool_errors
def cul_click(ref: str) -> bool:
    """Press the UI element referenced by ref (from cul_find / cul_tree).

    Uses the element's accessible action, so the user's mouse does not move.
    Returns False if the element could not be resolved or activated.
    """
    return bool(_get_desktop().click(ref))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_click_at(x: float, y: float, button: str = "left", double: bool = False,
                       from_screenshot: bool = True) -> dict:
    """Real mouse click at a point. button: left | right | middle.

    With from_screenshot=True (default) x, y are pixel coordinates in the
    image returned by the last cul_screenshot call (cropping and scaling
    are converted for you). With False they are absolute screen pixels.
    The user's pointer is put back where it was right after the click.
    """
    nr = _get_desktop()
    sx, sy = nr.screen_point(x, y, from_screenshot)
    nr.click_at(sx, sy, button=button, count=2 if double else 1)
    return {"ok": True, "clicked": [sx, sy], "button": button, "double": double}


@mcp.tool(structured_output=False)
@_tool_errors
def cul_cursor(x: Optional[float] = None, y: Optional[float] = None,
                     hide: bool = False, from_screenshot: bool = True) -> dict:
    """Move the agent's OWN visible pointer so the user can see where you act.

    This is a separate on-screen arrow, not the user's mouse: it never moves
    their pointer, steals focus or blocks clicks, and it does not click (use
    cul_click_at for that). hide=True hides it.
    Coordinates work like cul_click_at. Linux (X11/XWayland), Windows
    and macOS (preview).
    """
    nr = _get_desktop()
    if hide:
        return {"hidden": bool(nr.cursor_hide())}
    if x is None or y is None:
        raise ValueError("x and y are required unless hide=True")
    sx, sy = nr.screen_point(x, y, from_screenshot)
    return {"ok": bool(nr.cursor(sx, sy)), "at": [sx, sy]}


@mcp.tool(structured_output=False)
@_tool_errors
def cul_move(x: float, y: float, from_screenshot: bool = True) -> bool:
    """Move the real mouse pointer to (x, y) without clicking (hover menus, tooltips)."""
    nr = _get_desktop()
    sx, sy = nr.screen_point(x, y, from_screenshot)
    return bool(nr.move(sx, sy))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_scroll(steps: int, x: Optional[float] = None, y: Optional[float] = None,
                     from_screenshot: bool = True, horizontal: int = 0) -> bool:
    """Scroll the mouse wheel: positive steps scroll down, negative up.

    If x, y are given the wheel is used over that point (screenshot
    coordinates by default; negative values are valid on multi-monitor
    setups); otherwise wherever the pointer is. horizontal: + right / - left.
    """
    nr = _get_desktop()
    at = nr.screen_point(x, y, from_screenshot) if x is not None and y is not None else None
    return bool(nr.scroll(steps, horizontal, at=at))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_drag(x1: float, y1: float, x2: float, y2: float,
                   from_screenshot: bool = True,
                   button: str = "left", steps: int = 12) -> bool:
    """Press at (x1, y1), move to (x2, y2), release — drag and drop, sliders, selections."""
    nr = _get_desktop()
    a = nr.screen_point(x1, y1, from_screenshot)
    b = nr.screen_point(x2, y2, from_screenshot)
    return bool(nr.drag(a[0], a[1], b[0], b[1], button=button, steps=steps))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_set_text(ref: str, text: str) -> bool:
    """Replace the text of an editable element (entry, text field, combo box).

    Uses the accessible set-text interface when available, otherwise focuses
    the element and types. Returns True on success.
    """
    return bool(_get_desktop().set_text(ref, text))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_key(combo: str, window_ref: str = "") -> bool:
    """Press a key combination in the focused window.

    Examples: 'ctrl+c', 'alt+F4', 'Return', 'ctrl+shift+t', 'Escape', 'F5'.
    window_ref (from cul_windows): focus that window first, atomically — use it
    when several agents share the desktop.
    """
    return bool(_get_desktop().key(combo, window_ref=window_ref or None))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_type(text: str, window_ref: str = "") -> bool:
    """Type text into the focused window, exactly as given (any language, newlines included).

    Characters missing from the keyboard layout are pasted through the
    clipboard, and the user's clipboard is restored afterwards. window_ref
    (from cul_windows): focus that window first, atomically — use it when
    several agents share the desktop.
    """
    return bool(_get_desktop().type_text(text, window_ref=window_ref or None))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_screenshot(window_ref: str = "", max_width: int = 1568, screen: str = "active",
                   region: list[float] | None = None) -> list:
    """See the screen: returns the image itself plus how to click on it.

    By default only the monitor holding the active window is captured, so text
    stays readable on multi-monitor desktops. screen: "active", "all", or a
    monitor name/index. window_ref (from cul_windows) crops to one window;
    region [x, y, w, h] (screen coordinates) zooms into an area. The image is
    downscaled to max_width; click on what you see with
    cul_click_at(x, y) using this image's pixel coordinates.
    """
    from mcp.server.mcpserver import Image
    shot = _get_desktop().screenshot(None, window_ref=window_ref or None,
                                       max_width=max_width, screen=screen or None,
                                       region=tuple(region) if region else None)
    note = (f"{shot.width}x{shot.height} image; screen = origin {list(shot.origin)} + "
            f"image / {shot.scale:.4f}. Use cul_click_at(x, y) with image pixels.")
    if shot.screen:
        note += f" Monitor: {shot.screen}."
    return [Image(path=shot.path), note]


# --------------------------------------------------------- desktop terminals
@mcp.tool(structured_output=False)
@_tool_errors
def cul_terminals() -> list[dict]:
    """List terminals already open on the desktop (Konsole tabs, tmux panes).

    Each has ref, program (what is running in the foreground, e.g. claude,
    vim, ssh, bash), cwd and title. Use the ref with cul_terminal_read
    and cul_terminal_send.
    """
    return _get_desktop().terminals()


@mcp.tool(structured_output=False)
@_tool_errors
def cul_terminal_read(ref: str, history: int = 0) -> str:
    """Read what a desktop terminal currently shows, as plain text.

    history > 0 also returns that many scrollback lines above the screen
    (tmux only; Konsole exposes the visible screen).
    """
    return _get_desktop().terminal_read(ref, history)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_terminal_send(ref: str, text: str = "", enter: bool = False,
                            keys: list[str] | None = None) -> bool:
    """Type into a desktop terminal as if from its keyboard.

    text is sent literally; enter=True presses Enter afterwards. keys are
    special keys sent after the text: 'Enter', 'C-c', 'C-d', 'Esc', 'Up',
    'Down', 'Tab'. The window does not need focus.
    """
    return bool(_get_desktop().terminal_send(ref, text, enter=enter, keys=keys))


# ------------------------------------------- Computer Use Linux-owned tmux sessions
@mcp.tool(structured_output=False)
@_tool_errors
def cul_run(command: str, session: str = "default", timeout: float = 30.0) -> dict:
    """Run a shell command in a persistent terminal session and return its result.

    The session (default "default") keeps shell state between calls. Returns a
    dict with output, exit_code, session and timed_out. timeout is in seconds
    (default 30); on timeout the command keeps running in the session.
    """
    return _get_desktop().run(command, session, timeout).to_dict()


@mcp.tool(structured_output=False)
@_tool_errors
def cul_read_screen(session: str = "default") -> str:
    """Read the current visible screen content of a terminal session as text.

    Returns ANSI-stripped screen text: what a user would see in the terminal
    right now, including prompts and partial output. Useful to observe
    interactive programs before sending keys.
    """
    return _get_desktop().read_screen(session)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_send_keys(keys: str, session: str = "default") -> bool:
    """Send raw keystrokes to a terminal session (tmux send-keys syntax).

    Special keys use tmux names: 'Enter', 'Escape', 'C-c' (ctrl+c), 'Up', or a
    plain literal string. Use after cul_read_screen to drive interactive
    programs. Returns True if the keys were delivered.
    """
    return bool(_get_desktop().send_keys(keys, session))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_sessions() -> list[str]:
    """List the names of all live terminal sessions managed by Computer Use Linux.

    Returns an empty list when no session exists yet. Sessions are created on
    first cul_run / cul_read_screen call.
    """
    return [str(s) for s in _get_desktop().sessions()]


@mcp.tool(structured_output=False)
@_tool_errors
def cul_cleanup() -> list[str]:
    """Close the terminal sessions YOU created with cul_run (never the user's
    own tmux sessions). Call when your task is done. Returns closed names."""
    return [str(s) for s in _get_desktop().cleanup()]


# ------------------------------------------------------------ fast paths
@mcp.tool(structured_output=False)
@_tool_errors
def cul_click_text(text: str, window_ref: str = "", role: str = "",
                         exact: bool = False) -> dict:
    """Find an actionable element by its visible name and press it, in one call.

    Exact (case-insensitive) name matches win over substring matches. If more
    than one element matches, nothing is pressed and the error lists the
    candidates with refs (AMBIGUOUS_TARGET). role narrows it (button, link,
    menu_item, tab...). window_ref defaults to the focused window.
    """
    return _get_desktop().click_text(text, window_ref=window_ref or None,
                                       role=role or None, exact=exact)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_fill(ref: str, text: str, enter: bool = False) -> bool:
    """Replace a field's text (like cul_set_text) and optionally press Enter in it."""
    return bool(_get_desktop().fill(ref, text, enter=enter))


@mcp.tool(structured_output=False)
@_tool_errors
def cul_wait(element: str = "", window_title: str = "", gone: str = "",
                   window_ref: str = "", timeout: float = 10.0) -> dict:
    """Wait (polling inside, cheaply) until ONE condition holds, then return.

    element: an element whose name/value contains this text appears (returns
    its ref). window_title: a window whose title contains this text opens.
    gone: the element behind this ref disappears. Fails with TIMEOUT.
    """
    return _get_desktop().wait_for(element=element or None,
                                     window_title=window_title or None,
                                     gone=gone or None, window_ref=window_ref or None,
                                     timeout=timeout)


@mcp.tool(structured_output=False)
@_tool_errors
def cul_after(window_ref: str = "") -> str:
    """What changed in a window since its last snapshot: '+' new elements (with
    refs), '-' gone, '~' changed values. Defaults to the focused window."""
    return _get_desktop().after(window_ref=window_ref or None)


# Eski adlar: istemciler bozulmasın diye takma ad olarak kalır (yeni ad: cul_*).
@mcp.tool(structured_output=False)
@_tool_errors
def computer_use_linux_click(ref: str) -> bool:
    """Alias of cul_click (kept for compatibility; prefer cul_click)."""
    return cul_click(ref)


@mcp.tool(structured_output=False)
@_tool_errors
def computer_use_linux_click_at(x: float, y: float, button: str = "left", double: bool = False,
                                from_screenshot: bool = True) -> dict:
    """Alias of cul_click_at (kept for compatibility; prefer cul_click_at)."""
    return cul_click_at(x, y, button=button, double=double, from_screenshot=from_screenshot)


@mcp.tool(structured_output=False)
@_tool_errors
def computer_use_linux_click_text(text: str, window_ref: str = "", role: str = "",
                                  exact: bool = False) -> dict:
    """Alias of cul_click_text (kept for compatibility; prefer cul_click_text)."""
    return cul_click_text(text, window_ref=window_ref, role=role, exact=exact)


_BATCH_TOOLS = {
    "click": lambda **k: cul_click(**k),
    "click_text": lambda **k: cul_click_text(**k),
    "click_at": lambda **k: cul_click_at(**k),
    "move": lambda **k: cul_move(**k),
    "set_text": lambda **k: cul_set_text(**k),
    "fill": lambda **k: cul_fill(**k),
    "key": lambda **k: cul_key(**k),
    "type": lambda **k: cul_type(**k),
    "scroll": lambda **k: cul_scroll(**k),
    "drag": lambda **k: cul_drag(**k),
    "window_action": lambda **k: cul_window_action(**k),
    "wait": lambda **k: cul_wait(**k),
    "tree": lambda **k: cul_tree(**k),
    "find": lambda **k: cul_find(**k),
    "terminal_send": lambda **k: cul_terminal_send(**k),
    "terminal_read": lambda **k: cul_terminal_read(**k),
    "run": lambda **k: cul_run(**k),
    "send_keys": lambda **k: cul_send_keys(**k),
    "read_screen": lambda **k: cul_read_screen(**k),
}


@mcp.tool(structured_output=False)
@_tool_errors
def cul_batch(steps: list[dict], after: bool = True) -> dict:
    """Run several actions in ONE call, in order; stop at the first failure.

    steps: [{"tool": "click", "args": {"ref": "@s…:e4"}},
            {"tool": "type", "args": {"text": "7"}},
            {"tool": "key", "args": {"combo": "Return"}}]
    tool is one of: click, click_text, click_at, move, set_text, fill, key, type,
    scroll, drag, window_action, wait, tree, find, terminal_send,
    terminal_read, run, send_keys, read_screen (args as in those tools).
    after=True (default) appends what changed on screen afterwards, so no
    separate verification call is needed.
    """
    nr = _get_desktop()
    try:
        before = nr.windows() if after else None
    except Exception:
        before = None
    out, failed = [], False
    for i, st in enumerate(steps):
        name = str(st.get("tool", "")).removeprefix("cul_")
        fn = _BATCH_TOOLS.get(name)
        if fn is None:
            out.append({"tool": name, "ok": False, "error": f"unknown or not batchable tool: {name}"})
            failed = True
            break
        try:
            out.append({"tool": name, "ok": True, "result": fn(**(st.get("args") or {}))})
        except Exception as e:
            code = getattr(e, "code", None)       # STALE_REF, AMBIGUOUS_TARGET… (HTTP batch'teki gibi)
            out.append({"tool": name, "ok": False, "error": str(e), **({"code": code} if code else {})})
            failed = True
            break
    res: dict = {"ok": not failed, "steps": out, "skipped": len(steps) - len(out)}
    if after:
        try:
            res["after"] = nr.after(before_windows=before)
        except Exception as e:
            res["after"] = f"(after unavailable: {e})"
    return res


# ----------------------------------------------------------------- resources
# Read-only views a client can attach as context without spending a tool call.
# Each read is live: it queries the desktop at the moment of the read.
@mcp.resource("cul://windows", name="windows", mime_type="application/json",
              description="Every window on screen: ref, title, app, pid, bounds, focused.")
def resource_windows() -> str:
    with _lock:
        return _compact([w.to_dict() for w in _get_desktop().windows()])


@mcp.resource("cul://terminals", name="terminals", mime_type="application/json",
              description="Terminals open on the desktop (Konsole tabs, tmux panes, consoles).")
def resource_terminals() -> str:
    with _lock:
        return _compact(_get_desktop().terminals())


@mcp.resource("cul://tree/{ref}", name="tree", mime_type="text/plain",
              description="Accessibility tree of one window, as cul_tree renders it. "
                          "ref is a window ref from cul://windows, percent-encoded "
                          "(win:{id} → win%3A%7Bid%7D); 'focused' means the active window.")
def resource_tree(ref: str) -> str:
    with _lock:
        return _resource_tree(ref)


def _resource_tree(ref: str) -> str:
    nr = _get_desktop()
    if ref == "focused":
        ws = nr.windows()
        target = next((w for w in ws if w.focused), ws[0] if ws else None)
        if target is None:
            raise ValueError("no window on screen")
        ref = target.ref
    return nr.tree(ref)


def _strip_titles(node: Any) -> Any:
    """Pydantic şemaya her parametre için "title" ekler ("Ref", "Window Ref"…):
    modele hiçbir şey anlatmaz, her oturumda araç listesinde token harcar.
    "properties" altındaki adlara dokunulmaz (bir parametrenin adı 'title' olabilir)."""
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items()
                if not (k == "title" and isinstance(v, str))}
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


def _slim_schemas() -> None:
    for tool in mcp._tool_manager._tools.values():
        props = tool.parameters.get("properties", {})
        slim = _strip_titles({k: v for k, v in tool.parameters.items() if k != "properties"})
        slim["properties"] = {name: _strip_titles(spec) for name, spec in props.items()}
        tool.parameters = slim


_slim_schemas()


_SESSION_KEYS = ("DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY",
                 "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "XAUTHORITY")


def _recover_session_env() -> None:
    """Fill in desktop-session variables an MCP client did not pass on.

    Several MCP clients (the official Python SDK's stdio_client among them)
    start servers with a minimal environment: no DBUS_SESSION_BUS_ADDRESS,
    DISPLAY or WAYLAND_DISPLAY. libatspi then cannot reach the accessibility
    bus and aborts the whole process (dbind g_error), so every later tool call
    fails with "Connection closed". Only missing keys are set; values the
    client did pass always win.
    """
    if not sys.platform.startswith("linux"):
        return
    import os
    env = os.environ
    if not env.get("XDG_RUNTIME_DIR"):
        d = f"/run/user/{os.getuid()}"
        if os.path.isdir(d):
            env["XDG_RUNTIME_DIR"] = d
    runtime = env.get("XDG_RUNTIME_DIR", "")
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and runtime and os.path.exists(f"{runtime}/bus"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    missing = [k for k in _SESSION_KEYS if not env.get(k)]
    if not missing:
        return
    # The graphical session exports its real values to the systemd user
    # manager (dbus-update-activation-environment --systemd): authoritative.
    import subprocess
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"],
                             capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        key, sep, val = line.partition("=")
        if sep and key in missing and val and not env.get(key):
            env[key] = val
    # Last resort: unambiguous sockets only, never a guess between several.
    if not env.get("WAYLAND_DISPLAY") and runtime and os.path.exists(f"{runtime}/wayland-0"):
        env["WAYLAND_DISPLAY"] = "wayland-0"
    if not env.get("DISPLAY"):
        try:
            xs = [n for n in os.listdir("/tmp/.X11-unix") if n[1:].isdigit()]
        except OSError:
            xs = []
        if len(xs) == 1:
            env["DISPLAY"] = f":{xs[0][1:]}"


def main() -> None:
    if any(a in ("-V", "--version") for a in sys.argv[1:]):
        from computer_use_linux import __version__
        print(f"computer-use-linux-mcp {__version__}")
        return
    _recover_session_env()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
