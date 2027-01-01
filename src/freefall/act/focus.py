"""Bring the target app back to the front before keyboard input (issue #236).

The CLI posts keys to whichever app has focus. To answer a terminal
confirmation the user brings the terminal forward (cmd-tab or a click), so
after the prompt an approved `type` or `press` would land in the terminal.
The brain records the app in front when a prompt opens and, before the next
keyboard line, activates it again and checks it is frontmost
(`bring_to_front`); if it cannot, the line is refused and nothing is typed.
Activation is asked of AppKit first; `activateWithOptions_` is deprecated
from macOS 14 and may be declined for a process that is not an app with a
main run loop (the CLI), so when the target is not read back in front the
app is opened by its bundle id (`/usr/bin/open -b`) and read back again.

On macOS the frontmost app is read from LaunchServices (`lsappinfo`),
which is always current: NSWorkspace's frontmostApplication is refreshed on
the main run loop, which the CLI does not run, so it can be stale. On
Windows it is the foreground window's process (`WindowsFrontApp`). Other
platforms have no reader (`make_front_app` returns None): no target is
recorded and keyboard lines go to whichever app has focus, as before.

Public #3172: both readers also read windows (`window_at`, `front_window`,
`window_alive`, `activate_window`; `bring_window_to_front`), so the brain can
bind a keyboard line to the window the planner's last click landed on
(brain/planned_window.py) and bring back that exact window, not only its app.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Protocol

LSAPPINFO = "/usr/bin/lsappinfo"
OPEN = "/usr/bin/open"
# NSApplicationActivateIgnoringOtherApps
ACTIVATE_IGNORING_OTHER_APPS = 1 << 1
# How long the target app has to become frontmost after it is activated.
REFOCUS_TIMEOUT_S = 1.0
REFOCUS_POLL_S = 0.05
_PID = re.compile(r'"pid"\s*=\s*(\d+)')
# A bundle id as `open -b` takes it; anything else (NULL, an option-like
# string) is not passed on.
_BUNDLE = re.compile(r'"CFBundleIdentifier"\s*=\s*"([A-Za-z0-9][A-Za-z0-9.\-]*)"')
_NAME = re.compile(r'"LSDisplayName"\s*=\s*"(.*)"\s*$', re.M)


class FrontApp(Protocol):
    def front_pid(self) -> int | None:
        """The frontmost app's process id, None if it cannot be read."""

    def activate(self, pid: int) -> bool:
        """Ask for the app with this pid to come to the front."""

    def open_app(self, pid: int) -> bool:
        """Fallback: open the app with this pid by its bundle id."""

    def bundle_id(self, pid: int) -> str | None:
        """The app's bundle id, None if it cannot be read."""

    def app_name(self, pid: int) -> str | None:
        """The app's display name, None if it cannot be read."""

    # Optional (public #3172), read with getattr: `transient_front() -> str |
    # None` names a short-lived surface in front ("search", "menu", "popup"),
    # one that closes when the user clicks elsewhere; None for a normal window
    # or when it cannot be read.
    #
    # Optional (public #3172, the planned window), read with getattr; all
    # five or none are used. A window is `(window id, pid)`.
    # - `window_at(x, y) -> Window | None`: the top-level app window under a
    #   global point (what a click there lands on); None for the taskbar,
    #   the desktop, a menu or popup, or when it cannot be read.
    # - `front_window() -> Window | None`: the window in front.
    # - `window_alive(win, pid) -> bool`: the window still exists and is
    #   still that process's.
    # - `activate_window(win, pid) -> bool`: ask for that window to come to
    #   the front.
    # - `window_title(win, pid) -> str | None`: the window's title for the
    #   prompt ("" when it has none); None when it is gone or not that
    #   process's.


# Public #3172: what a short-lived surface in front is called, by the
# executable (Windows) or bundle id (macOS) that shows it. Each closes when
# the user clicks another window, and activating its process again does not
# bring it back as it was.
TRANSIENT_KINDS = ("search", "menu", "popup")
WINDOWS_TRANSIENT_EXES = {
    "searchhost.exe": "search",  # Windows 11 Start-menu search
    "searchapp.exe": "search",  # Windows 10
    "searchui.exe": "search",  # older Windows 10
    "startmenuexperiencehost.exe": "search",  # the Start menu itself
    "shellexperiencehost.exe": "popup",  # the clock, network and Action center flyouts
}
MAC_TRANSIENT_BUNDLES = {
    "com.apple.spotlight": "search",
    "com.apple.controlcenter": "menu",
    "com.apple.notificationcenterui": "popup",
}
# The Freefall app, whose full-screen overlay windows (above layer 0, click
# through) cover every display while it runs.
#
# ASSUMPTION (MacFrontApp.window_at looks through these): every window of
# this app above layer 0 that covers a whole display is one of the two
# click-through overlays, OverlayPanel (.screenSaver, layer 1000) and
# DrawPanel (layer 999), app/Sources/FreefallClient/UI. They take a click
# only over the pill, which drops input Freefall posts, or over a drawing,
# which the click dismisses; there the click lands on no app window, and the
# window under it is only ever bound if it is in front for the keyboard
# lines after (planned_window.py). A full-display Freefall window that takes
# clicks (a modal, a shield) must never be looked through:
# test_freefall_full_display_windows_are_the_click_through_overlays pins the
# app's window frames and levels so a new one fails until this is decided.
FREEFALL_BUNDLE = "ai.freefall.app"


class MacFrontApp:
    def _run(self, *args: str) -> str:
        return subprocess.run([LSAPPINFO, *args], capture_output=True, text=True, timeout=2, check=False).stdout.strip()

    def front_pid(self) -> int | None:
        try:
            asn = self._run("front")
            if not asn:
                return None
            m = _PID.search(self._run("info", "-only", "pid", asn))
        except Exception:
            return None
        return int(m.group(1)) if m else None

    def activate(self, pid: int) -> bool:
        try:
            from AppKit import NSRunningApplication

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return bool(app is not None and app.activateWithOptions_(ACTIVATE_IGNORING_OTHER_APPS))
        except Exception:
            return False

    def bundle_id(self, pid: int) -> str | None:
        try:
            m = _BUNDLE.search(self._run("info", "-only", "bundleid", f"#{pid}"))
        except Exception:
            return None
        return m.group(1) if m else None

    def app_name(self, pid: int) -> str | None:
        """The display name for a prompt: control characters dropped, at
        most 60 characters."""
        try:
            m = _NAME.search(self._run("info", "-only", "name", f"#{pid}"))
        except Exception:
            return None
        if not m:
            return None
        name = "".join(ch for ch in m.group(1) if ch.isprintable())[:60].strip()
        return name or None

    def transient_front(self) -> str | None:
        """Spotlight, Control Center or Notification Center in front (public
        #3172). An app's own open menu leaves that app in front and is not
        seen here."""
        pid = self.front_pid()
        bundle = self.bundle_id(pid) if pid is not None else None
        return MAC_TRANSIENT_BUNDLES.get(bundle.lower()) if bundle else None

    # Public #3172, the planned window. Quartz's window list (no Screen
    # Recording needed for ids, owners, layers and bounds), front to back.
    def _windows(self, win: int = 0) -> list:
        """On-screen windows (no desktop), or with `win` that one window
        alone, on screen or not."""
        try:
            import Quartz as Q

            if win:
                return list(Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionIncludingWindow, win) or [])
            option = Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements
            return list(Q.CGWindowListCopyWindowInfo(option, 0) or [])
        except Exception:
            return []

    @staticmethod
    def _row(w) -> tuple[int, int, int, float, dict] | None:
        try:
            return (
                int(w["kCGWindowNumber"]),
                int(w["kCGWindowOwnerPID"]),
                int(w.get("kCGWindowLayer", 0)),
                float(w.get("kCGWindowAlpha", 1.0)),
                dict(w.get("kCGWindowBounds") or {}),
            )
        except Exception:
            return None

    @staticmethod
    def _display_rects() -> set[tuple[float, float, float, float]]:
        """The active displays' bounds in global points."""
        try:
            import Quartz as Q

            err, ids, _ = Q.CGGetActiveDisplayList(16, None, None)
            if err:
                return set()
            out = set()
            for d in ids or []:
                r = Q.CGDisplayBounds(d)
                out.add((float(r.origin.x), float(r.origin.y), float(r.size.width), float(r.size.height)))
            return out
        except Exception:
            return set()

    def window_at(self, x: float, y: float) -> tuple[int, int] | None:
        """The topmost visible window under a global point; None when it is
        not a normal app window (layer 0: not the menu bar, the Dock, a menu
        or a panel) or is Spotlight, Control Center or Notification Center.
        Freefall's own overlay (a click-through window of the app covering a
        whole display) is looked through; any other window of the app above
        layer 0 (a partial one) is not. This rests on FREEFALL_BUNDLE's
        assumption: no full-display window of the app takes clicks."""
        displays: set | None = None
        for w in self._windows():
            row = self._row(w)
            if row is None:
                continue
            num, pid, layer, alpha, b = row
            if alpha <= 0:
                continue
            bx, by = float(b.get("X", 0)), float(b.get("Y", 0))
            bw, bh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if not (bx <= x < bx + bw and by <= y < by + bh):
                continue
            if layer != 0:
                if (self.bundle_id(pid) or "").lower() == FREEFALL_BUNDLE:
                    displays = self._display_rects() if displays is None else displays
                    if (bx, by, bw, bh) in displays:
                        continue  # the overlay: clicks pass through it
                return None
            bundle = self.bundle_id(pid)
            if bundle is not None and bundle.lower() in MAC_TRANSIENT_BUNDLES:
                return None
            return num, pid
        return None

    def front_window(self) -> tuple[int, int] | None:
        """The front app's topmost normal window."""
        pid = self.front_pid()
        if pid is None:
            return None
        for w in self._windows():
            row = self._row(w)
            if row is not None and row[1] == pid and row[2] == 0 and row[3] > 0:
                return row[0], pid
        return None

    def window_alive(self, win: int, pid: int) -> bool:
        rows = self._windows(win) if win else []
        return any((row := self._row(w)) is not None and row[0] == win and row[1] == pid for w in rows)

    def activate_window(self, win: int, pid: int) -> bool:
        """macOS activates apps, not windows: the app comes forward and the
        caller reads back that this window is its front window."""
        return self.window_alive(win, pid) and self.activate(pid)

    def window_title(self, win: int, pid: int) -> str | None:
        """kCGWindowName, "" when the window has none or Screen Recording
        is not granted (macOS then leaves names out)."""
        for w in self._windows(win) if win else []:
            row = self._row(w)
            if row is not None and row[0] == win and row[1] == pid:
                try:
                    return str(w.get("kCGWindowName") or "")
                except Exception:
                    return ""
        return None

    def open_app(self, pid: int) -> bool:
        """`/usr/bin/open -b <bundle id>`: a fixed argv, no shell. If several
        instances share the bundle id, another may come forward; the caller
        reads the front app back by pid, so that fails closed."""
        bundle = self.bundle_id(pid)
        if bundle is None:
            return False
        try:
            done = subprocess.run([OPEN, "-b", bundle], capture_output=True, text=True, timeout=5, check=False)
        except Exception:
            return False
        return done.returncode == 0


@functools.cache
def _win32() -> SimpleNamespace:
    """user32 and kernel32 with typed signatures, loaded on first use (ctypes,
    no new dependency; nothing is loaded on other platforms)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    user32.IsHungAppWindow.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
    user32.GetGUIThreadInfo.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND
    return SimpleNamespace(
        ctypes=ctypes,
        wintypes=wintypes,
        user32=user32,
        kernel32=kernel32,
        enum_proc=enum_proc,
        GUITHREADINFO=GUITHREADINFO,
    )


GW_OWNER = 4
SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_EX_TOOLWINDOW = 0x00000080
GUI_INMENUMODE = 0x00000004
GUI_POPUPMENUMODE = 0x00000010
MENU_CLASS = "#32768"
GA_ROOT = 2
# Public #3172: shell surfaces a click can land on that are not an app window
# a line is planned for: the taskbars and the desktop.
SHELL_CLASSES = frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"})
DIALOG_CLASS = "#32770"  # a standard dialog, such as the Run box
# #870, Store apps (Settings, Windows Security, Calculator): the top-level
# window is a frame owned by one host process that every Store app shares;
# the app itself runs in the process of the frame's CoreWindow child.
WINDOWS_FRAME_HOSTS = frozenset({"applicationframehost.exe"})
CORE_WINDOW_CLASS = "Windows.UI.Core.CoreWindow"


def _exe_key(name: str) -> str:
    """How `open "Name"` is compared with an executable: case, spaces and a
    trailing `.exe` do not matter (`msedge`, `MSEDGE.EXE`, `msedge.exe`)."""
    key = (name or "").strip().lower()
    return key[: -len(".exe")] if key.endswith(".exe") else key


def _start_key(text: str) -> str:
    """A Start app name, AppID or `open` argument as one comparable key:
    case, spaces, punctuation and a trailing `.exe` do not matter."""
    return "".join(ch for ch in _exe_key(text) if ch.isalnum())


def title_matches_app(title: str, words: str, *, hosted: bool = False) -> bool:
    """Does a window title name the app in `words` (the Start menu's display
    name, e.g. 计算器 or Google Chrome)? A Store app runs in a shared
    ApplicationFrameHost.exe process and its package executable
    (CalculatorApp.exe) need not match the exe the planner wrote (calc.exe);
    the localized window title matches the Start name. The whole title or
    the last ` - ` / ` | ` / `: ` separated part (the app name, as in
    `New Tab - Google Chrome` or `无标题 - 记事本`) must equal `words` after
    `_start_key`; a frame-hosted Store app (`hosted`) may also match any
    part. A browser page titled `计算器 - Google Chrome` is not Calculator,
    and a Notepad window editing 计算器.txt is not either."""
    w = _start_key(words)
    if not w or not title:
        return False
    text = str(title).strip()
    if _start_key(text) == w:
        return True
    parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+|:\s+", text) if p.strip()]
    if not parts:
        return False
    if _start_key(parts[-1]) == w:
        return True
    return hosted and any(_start_key(p) == w for p in parts[:-1])


def match_start_app(query: str, apps) -> str | None:
    """The `Name` (the words the Windows Start menu finds it by) of the Start
    app that matches an `open` argument (an exe name like `calc.exe` or a
    display name like `Microsoft Edge`), or None when no app matches and the
    caller keeps the exe name. Exact matches of the AppID or Name (case,
    spaces and `.exe` ignored) win — `mail.exe` is the app Start calls "Mail"
    even though `mail` also names a kind of app; then an AppID that contains
    the query (`calc` in `Microsoft.WindowsCalculator_...`, public #3172: the
    localized Start search finds 计算器, not "calc"); then a Name that contains
    it. Queries shorter than 3 characters only match exactly.

    A name is only returned when it is the one answer: the Start list holds
    shortcuts to help pages and release notes (Git Release Notes,
    Documentation for UWP Apps), whose AppID is a document, and one app's
    AppID often carries another's word (`office` in `Microsoft.Office.*`,
    `notes` in both 便笺 and OneNote). Two answers are no answer: starting
    the wrong app is worse than typing the exe name the model wrote (run
    20261231: browser.exe -> AdsPower Browser, note.exe -> Git Release
    Notes). A word that names any app of a kind (browser, office, player) is
    never resolved this way unless a Start Name or AppID is exactly that word.
    Document shortcuts are dropped first."""
    q = _start_key(query)
    if not q:
        return None
    rows = [
        (str(name or ""), str(appid or ""))
        for name, appid in apps
        if _is_app_row(str(name or ""), str(appid or ""))
    ]
    # Exact first, before the kind-of-app words: `mail.exe` is Mail.
    found = _pick_start_name(
        [name for name, appid in rows if q == _start_key(appid) or q == _start_key(name)]
    )
    if found is not _NO_START_MATCH:
        return found if isinstance(found, str) else None
    if q in GENERIC_APP_WORDS:
        return None
    found = _pick_start_name([name for name, appid in rows if q in (_start_key(appid), _start_key(name))])
    if found is not _NO_START_MATCH:
        return found if isinstance(found, str) else None
    if len(q) < 3:
        return None
    found = _pick_start_name([name for name, appid in rows if q in _start_key(appid)])
    if found is not _NO_START_MATCH:
        return found if isinstance(found, str) else None
    if q.endswith("app") and len(q) > 4:
        # A Store app's package exe carries an "App" suffix (CalculatorApp.exe
        # for 计算器; the AppID holds "WindowsCalculator"): try it without.
        short = q[: -len("app")]
        if len(short) >= 3:
            found = _pick_start_name([name for name, appid in rows if short in _start_key(appid)])
            if found is not _NO_START_MATCH:
                return found if isinstance(found, str) else None
    found = _pick_start_name([name for name, appid in rows if q in _start_key(name)])
    return found if isinstance(found, str) else None


# The two answers a match level can give besides one name: no row matched,
# and several did. Several stops the search (see match_start_app): it does
# not fall through to the next level, or `note` would skip the ambiguous
# AppIDs (便笺, OneNote) and settle on whichever Name contains it.
_NO_START_MATCH = object()
_AMBIGUOUS = object()


def _pick_start_name(names: list[str]) -> str | object:
    uniq = list(dict.fromkeys(n for n in names if n))
    if not uniq:
        return _NO_START_MATCH
    return uniq[0] if len(uniq) == 1 else _AMBIGUOUS


# Words a task uses for "an app of that kind", not for one app: resolving
# them through the Start list starts an arbitrary one of them (browser.exe
# hit AdsPower Browser, the one Start name that contains "browser").
GENERIC_APP_WORDS = frozenset(
    {"browser", "app", "apps", "program", "office", "editor", "chat", "mail", "player", "tool"}
)
# A Start row whose AppID is a document, a help file or a web page: a
# shortcut to read something, not an app to start (`E:\Git\ReleaseNotes.html`,
# `E:\7-ZIP\7-zip.chm`, `https://...`). Paths to `.exe` files are apps.
_DOC_APPID = re.compile(
    r"(\.(chm|txt|html?|url|htm|pdf|md|rtf|docx?|xlsx?|pptx?|log|ini|json|xml|readme)$)|^https?:",
    re.IGNORECASE,
)


def _is_app_row(name: str, appid: str) -> bool:
    """Is this Get-StartApps row an app to start (not a document shortcut)?"""
    if not name.strip() or not appid.strip():
        return False
    return _DOC_APPID.search(appid.strip()) is None


# How long the table on disk is trusted. An app installed after it was written
# is still started: the exe name goes into the Start search, which indexes it
# itself, so the cost of a stale table is one fallback, not a miss. Kept short
# anyway: three days of installs is not worth a 5 s stall inside a turn.
START_APPS_CACHE_S = 3 * 24 * 3600
# One load at a time: functools.cache does not merge concurrent first calls, so
# the runner's background load (cli.py) and the first turn that needs a name
# would each launch a PowerShell and both write the file. The second caller
# waits here and then reads what the first wrote.
_START_APPS_LOAD = threading.Lock()


def start_apps_cache_path() -> Path:
    """Where the Start-apps table is kept between runs: under LOCALAPPDATA
    (the run may be launched from anywhere), APPDATA on a system without
    it."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    root = Path(base) if base else Path.home()
    return root / "freefall" / "start-apps.json"


def _read_start_apps_cache(path: Path, now: float) -> tuple[tuple[str, str], ...]:
    """The table written by an earlier run, when it is younger than
    START_APPS_CACHE_S and readable; () otherwise. A stamp in the future (a
    clock that went back) is not trusted, or the file would never expire."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ()
        age = now - float(data.get("t", 0))
        if age > START_APPS_CACHE_S or age < -60:
            return ()
        rows = data.get("rows")
        if not isinstance(rows, list):
            return ()
        table = tuple(
            (str(row[0]), str(row[1])) for row in rows if isinstance(row, list) and len(row) == 2
        )
        return table if table else ()
    except (OSError, ValueError, TypeError):
        return ()


def _write_start_apps_cache(path: Path, rows: tuple[tuple[str, str], ...], now: float) -> None:
    """Keep the table for the next run, written to a temporary file and moved
    into place: a reader never sees half a file (it would launch PowerShell
    again). A failure is not an error: the next run reads Get-StartApps."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({"t": now, "rows": [list(row) for row in rows]}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


@functools.cache
def start_apps() -> tuple[tuple[str, str], ...]:
    """Windows: the Start menu's apps as (Name, AppID) pairs, from the shell's
    Get-StartApps (PowerShell), read once per process and kept on disk for
    START_APPS_CACHE_S. Empty off Windows or on any error. The Name is the
    localized words the Start search matches.

    The PowerShell call is a process launch and took 5.1 s on one machine
    (211 rows), inside the turn that needed the name (act/executor.py,
    _open_live). The run's first call reads the file instead; the runner
    loads it in the background at start (cli.py) so even that is off the
    turn."""
    if sys.platform != "win32":
        return ()
    path = start_apps_cache_path()
    cached = _read_start_apps_cache(path, time.time())
    if cached:
        return cached
    with _START_APPS_LOAD:
        # Another caller (the runner's background load) may have written the
        # file while this one waited: read it instead of a second PowerShell.
        cached = _read_start_apps_cache(path, time.time())
        if cached:
            return cached
        try:
            script = (
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "$a = @(Get-StartApps | ForEach-Object { @{ Name = $_.Name; AppID = $_.AppID } }); "
                "ConvertTo-Json -InputObject $a -Compress"
            )
            done = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                timeout=8,
                check=False,
            )
            if done.returncode != 0:
                return ()
            text = done.stdout.decode("utf-8", "replace").strip()
            data = json.loads(text) if text else []
            if isinstance(data, dict):
                data = [data]
            rows = tuple(
                (str(row.get("Name") or ""), str(row.get("AppID") or ""))
                for row in data
                if isinstance(row, dict)
            )
            if rows:
                _write_start_apps_cache(path, rows, time.time())
            return rows
        except Exception:
            return ()


def start_app_search(query: str) -> str | None:
    """The words the Windows Start menu finds `query` (an exe name or display
    name) by, from `Get-StartApps`; None when no Start app matches (the
    caller keeps the exe name). Off Windows or on any error: None."""
    try:
        return match_start_app(query, start_apps())
    except Exception:
        return None


class WindowsFrontApp:
    """The foreground window's process (user32). Windows lets only the
    process that owns the foreground, or one attached to its input thread,
    move it: activation attaches to that thread for the call, so no key is
    pressed to unlock it. There is no bundle id to open an app by, so the
    `open_app` fallback fails closed; `bundle_id` is the executable's name."""

    # A callback the brain wires to its run log (Brain.__init__): `open_named`
    # reports a hung window it skipped as `refocus` result `window_hung`.
    log_event: Callable[..., None] | None = None

    def _note(self, type_: str, **fields) -> None:
        callback = getattr(self, "log_event", None)
        if callable(callback):
            try:
                callback(type_, **fields)
            except Exception:
                pass

    def _window_hung(self, hwnd) -> bool:
        """Is this window hung? `IsHungAppWindow`: its thread is not
        answering messages, so activating it would swallow the keys of the
        line. Unknown (the call fails): not hung."""
        try:
            return bool(_win32().user32.IsHungAppWindow(hwnd))
        except Exception:
            return False

    def _pid_of(self, hwnd) -> int | None:
        w = _win32()
        pid = w.wintypes.DWORD()
        w.user32.GetWindowThreadProcessId(hwnd, w.ctypes.byref(pid))
        return pid.value or None

    def front_pid(self) -> int | None:
        try:
            hwnd = _win32().user32.GetForegroundWindow()
            return self._pid_of(hwnd) if hwnd else None
        except Exception:
            return None

    def _window(self, pid: int):
        """The process's topmost visible, unowned window (EnumWindows goes top
        down), or None."""
        w = _win32()
        found = []

        def visit(hwnd, _):
            if w.user32.IsWindowVisible(hwnd) and not w.user32.GetWindow(hwnd, GW_OWNER) and self._pid_of(hwnd) == pid:
                found.append(hwnd)
                return False
            return True

        w.user32.EnumWindows(w.enum_proc(visit), 0)
        return found[0] if found else None

    def activate(self, pid: int) -> bool:
        try:
            w = _win32()
            hwnd = self._window(pid) if pid > 0 else None
            if hwnd is None:
                return False
            if w.user32.IsIconic(hwnd):
                w.user32.ShowWindow(hwnd, SW_RESTORE)
            me = w.kernel32.GetCurrentThreadId()
            front = w.user32.GetForegroundWindow()
            theirs = w.user32.GetWindowThreadProcessId(front, None) if front else 0
            attached = bool(theirs) and theirs != me and bool(w.user32.AttachThreadInput(me, theirs, True))
            try:
                return bool(w.user32.SetForegroundWindow(hwnd))
            finally:
                if attached:
                    w.user32.AttachThreadInput(me, theirs, False)
        except Exception:
            return False

    def open_app(self, pid: int) -> bool:
        return False

    def open_named(self, name: str) -> tuple[int, int] | None:
        """`open "msedge.exe"` on Windows: bring a running app to the front by
        its executable name, restored if it is minimized. The name is compared
        as the prompt writes it: case, spaces and the `.exe` suffix do not
        matter, and a bare name also matches `name.exe`. A Store app is
        matched by the executable it hosts, not by its frame host (#870);
        when the names still do not line up (the planner wrote calc.exe, the
        package runs CalculatorApp.exe behind the shared
        ApplicationFrameHost.exe), the Start menu's display name (计算器) is
        matched against the window title (`_named_window_title`).
        Returns the window it brought forward, None when no window of that app
        is running or it did not come."""
        try:
            win = self._named_window(_exe_key(name))
            if win is None:
                words = start_app_search(name)
                if words:
                    win = self._named_window_title(words)
            if win is None:
                return None
            return win if self.activate_window(*win) else None
        except Exception:
            return None

    def _named_window(self, key: str) -> tuple[int, int] | None:
        """The topmost visible unowned app window (EnumWindows goes top down)
        of a process whose executable is `key`, or of a Store app it hosts.
        A hung window (`_window_hung`) is passed over for a window of the app
        that answers, and logged (`refocus` result `window_hung`); when every
        window of the app is hung, the topmost hung one is returned and
        logged as `window_hung_activated`. None only when the app has no
        window at all: `open` then falls to the Start menu, which starts one
        more copy of an app that is already running (public #3172: activating
        a slow window costs a turn, a second copy costs the task)."""
        if not key:
            return None
        w = _win32()
        found = []
        hung = []

        def visit(hwnd, _):
            if not w.user32.IsWindowVisible(hwnd) or w.user32.GetWindow(hwnd, GW_OWNER):
                return True
            if not self._app_window(hwnd):
                return True
            pid = self._pid_of(hwnd)
            if pid is None:
                return True
            if _exe_key(self.bundle_id(pid) or "") != key:
                hosted = self.hosted_pid(hwnd, pid)
                if hosted is None or _exe_key(self.bundle_id(hosted) or "") != key:
                    return True
            if self._window_hung(hwnd):
                self._note("refocus", target=key, result="window_hung")
                hung.append((int(hwnd), pid))
                return True  # prefer the app's next window that answers
            found.append((int(hwnd), pid))
            return False

        w.user32.EnumWindows(w.enum_proc(visit), 0)
        if found:
            return found[0]
        if hung:
            self._note("refocus", target=key, result="window_hung_activated")
            return hung[0]
        return None

    def _named_window_title(self, words: str) -> tuple[int, int] | None:
        """The topmost visible unowned app window whose title names the app
        `words` (its Start-menu display name): the fallback when the exe
        names do not line up (a Store app: calc.exe / CalculatorApp.exe /
        ApplicationFrameHost.exe). A hung window is passed over and logged
        like `_named_window`, and returned when it is the app's only one."""
        if not _start_key(words):
            return None
        w = _win32()
        found = []
        hung = []

        def visit(hwnd, _):
            if not w.user32.IsWindowVisible(hwnd) or w.user32.GetWindow(hwnd, GW_OWNER):
                return True
            if not self._app_window(hwnd):
                return True
            pid = self._pid_of(hwnd)
            if pid is None:
                return True
            hosted = self.hosted_pid(int(hwnd), pid) is not None
            if not title_matches_app(self.window_title(int(hwnd), pid) or "", words, hosted=hosted):
                return True
            if self._window_hung(hwnd):
                self._note("refocus", target=words, result="window_hung")
                hung.append((int(hwnd), pid))
                return True
            found.append((int(hwnd), pid))
            return False

        w.user32.EnumWindows(w.enum_proc(visit), 0)
        if found:
            return found[0]
        if hung:
            self._note("refocus", target=words, result="window_hung_activated")
            return hung[0]
        return None

    def app_window_pids(self) -> set[int]:
        """The process ids of the top-level app windows on the desktop now
        (visible, unowned, `_app_window`): the pool a Start-menu launch adds a
        new pid to (Brain._wait_started_app's new-window fallback). Empty on
        any error."""
        try:
            w = _win32()
            pids: set[int] = set()

            def visit(hwnd, _):
                if w.user32.IsWindowVisible(hwnd) and not w.user32.GetWindow(hwnd, GW_OWNER):
                    if self._app_window(hwnd):
                        pid = self._pid_of(hwnd)
                        if pid is not None:
                            pids.add(int(pid))
                return True

            w.user32.EnumWindows(w.enum_proc(visit), 0)
            return pids
        except Exception:
            return set()

    def bundle_id(self, pid: int) -> str | None:
        """The executable's file name, lowercased (`notepad.exe`)."""
        try:
            w = _win32()
            handle = w.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                size = w.wintypes.DWORD(32768)
                buf = w.ctypes.create_unicode_buffer(size.value)
                if not w.kernel32.QueryFullProcessImageNameW(handle, 0, buf, w.ctypes.byref(size)):
                    return None
            finally:
                w.kernel32.CloseHandle(handle)
        except Exception:
            return None
        return buf.value.rsplit("\\", 1)[-1].lower() or None

    def app_name(self, pid: int) -> str | None:
        return None  # the prompt names the app by its executable (bundle_id)

    def transient_front(self) -> str | None:
        """Public #3172: the foreground is a surface that closes when the user
        clicks elsewhere. "menu": its thread is in menu mode (a menu bar or
        context menu is open) or the window is a menu. "search": the Start
        menu or its search (`WINDOWS_TRANSIENT_EXES`). "popup": a shell flyout,
        or an owned or tool window with the popup style and no title bar (a
        drop-down list, an app's own menu). A dialog has a title bar and an
        app's main window has no owner, so neither counts. None otherwise or
        when it cannot be read."""
        try:
            w = _win32()
            hwnd = w.user32.GetForegroundWindow()
            if not hwnd:
                return None
            thread = w.user32.GetWindowThreadProcessId(hwnd, None)
            info = w.GUITHREADINFO(cbSize=w.ctypes.sizeof(w.GUITHREADINFO))
            if thread and w.user32.GetGUIThreadInfo(thread, w.ctypes.byref(info)):
                if info.flags & (GUI_INMENUMODE | GUI_POPUPMENUMODE):
                    return "menu"
            buf = w.ctypes.create_unicode_buffer(256)
            if w.user32.GetClassNameW(hwnd, buf, 256) and buf.value == MENU_CLASS:
                return "menu"
            pid = self._pid_of(hwnd)
            kind = WINDOWS_TRANSIENT_EXES.get(self.bundle_id(pid) or "") if pid else None
            if kind is not None:
                return kind
            style = w.user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
            ex = w.user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            owned = bool(w.user32.GetWindow(hwnd, GW_OWNER)) or bool(ex & WS_EX_TOOLWINDOW)
            if style & WS_POPUP and not style & WS_CAPTION and owned:
                return "popup"
        except Exception:
            return None
        return None

    # Public #3172, the planned window: an HWND and its process.
    def _app_window(self, hwnd) -> bool:
        """A window a line can be planned for: not a taskbar or the desktop,
        not a menu, not a popup (no title bar, owned or a tool window), and
        not the Start menu, its search or a shell flyout."""
        w = _win32()
        buf = w.ctypes.create_unicode_buffer(256)
        if not w.user32.GetClassNameW(hwnd, buf, 256) or buf.value in SHELL_CLASSES or buf.value == MENU_CLASS:
            return False
        style = w.user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
        ex = w.user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        owned = bool(w.user32.GetWindow(hwnd, GW_OWNER)) or bool(ex & WS_EX_TOOLWINDOW)
        if style & WS_POPUP and not style & WS_CAPTION and owned:
            return False
        pid = self._pid_of(hwnd)
        return pid is not None and (self.bundle_id(pid) or "") not in WINDOWS_TRANSIENT_EXES

    def window_at(self, x: float, y: float) -> tuple[int, int] | None:
        try:
            w = _win32()
            hwnd = w.user32.WindowFromPoint(w.wintypes.POINT(int(round(x)), int(round(y))))
            root = w.user32.GetAncestor(hwnd, GA_ROOT) if hwnd else None
            if not root or not self._app_window(root):
                return None
            pid = self._pid_of(root)
            return (int(root), pid) if pid else None
        except Exception:
            return None

    def shell_at(self, x: float, y: float) -> bool:
        """Public #3172: the point is on the taskbar or the desktop
        (`SHELL_CLASSES`). A click there may restore a minimised window or
        open a thumbnail or a flyout: the screen moves under every line
        planned after it. False when it cannot be read."""
        try:
            w = _win32()
            hwnd = w.user32.WindowFromPoint(w.wintypes.POINT(int(round(x)), int(round(y))))
            root = w.user32.GetAncestor(hwnd, GA_ROOT) if hwnd else None
            if not root:
                return False
            buf = w.ctypes.create_unicode_buffer(256)
            return bool(w.user32.GetClassNameW(root, buf, 256)) and buf.value in SHELL_CLASSES
        except Exception:
            return False

    def run_box_front(self) -> bool:
        """Public #3172: the foreground is the Run box (win+r): a dialog
        (`DIALOG_CLASS`) of the shell's own process (explorer.exe). Return
        there closes it and may open an app. False when it cannot be read."""
        try:
            w = _win32()
            hwnd = w.user32.GetForegroundWindow()
            if not hwnd:
                return False
            buf = w.ctypes.create_unicode_buffer(256)
            if not w.user32.GetClassNameW(hwnd, buf, 256) or buf.value != DIALOG_CLASS:
                return False
            pid = self._pid_of(hwnd)
            return pid is not None and self.bundle_id(pid) == "explorer.exe"
        except Exception:
            return False

    def front_window(self) -> tuple[int, int] | None:
        try:
            hwnd = _win32().user32.GetForegroundWindow()
            pid = self._pid_of(hwnd) if hwnd else None
            return (int(hwnd), pid) if pid else None
        except Exception:
            return None

    def window_alive(self, win: int, pid: int) -> bool:
        try:
            w = _win32()
            return bool(w.user32.IsWindow(win)) and bool(w.user32.IsWindowVisible(win)) and self._pid_of(win) == pid
        except Exception:
            return False

    def activate_window(self, win: int, pid: int) -> bool:
        """`activate` for one HWND: restored if minimized, then
        SetForegroundWindow with the input thread attached for the call."""
        try:
            w = _win32()
            if not self.window_alive(win, pid):
                return False
            if w.user32.IsIconic(win):
                w.user32.ShowWindow(win, SW_RESTORE)
            me = w.kernel32.GetCurrentThreadId()
            front = w.user32.GetForegroundWindow()
            theirs = w.user32.GetWindowThreadProcessId(front, None) if front else 0
            attached = bool(theirs) and theirs != me and bool(w.user32.AttachThreadInput(me, theirs, True))
            try:
                return bool(w.user32.SetForegroundWindow(win))
            finally:
                if attached:
                    w.user32.AttachThreadInput(me, theirs, False)
        except Exception:
            return False

    def hosted_pid(self, win: int, pid: int) -> int | None:
        """#870: for a Store app's frame window (owned by a shared frame host,
        `WINDOWS_FRAME_HOSTS`), the process of the app it hosts, read from
        its CoreWindow child. None for any other window, or when the hosted
        app cannot be read (Windows moves the CoreWindow out of the frame
        while the app is minimized or suspended)."""
        try:
            if (self.bundle_id(pid) or "") not in WINDOWS_FRAME_HOSTS:
                return None
            child = _win32().user32.FindWindowExW(win, None, CORE_WINDOW_CLASS, None)
            hosted = self._pid_of(child) if child else None
            return hosted if hosted and hosted != pid else None
        except Exception:
            return None

    def window_title(self, win: int, pid: int) -> str | None:
        """The title bar text (GetWindowTextW, at most 255 characters)."""
        try:
            w = _win32()
            if not self.window_alive(win, pid):
                return None
            buf = w.ctypes.create_unicode_buffer(256)
            w.user32.GetWindowTextW(win, buf, 256)
            return buf.value
        except Exception:
            return None


WINDOW_READERS = ("window_at", "front_window", "window_alive", "activate_window", "window_title")


def window_readers(front: FrontApp | None) -> bool:
    """The front app reader reads windows, not only apps (public #3172)."""
    return front is not None and all(callable(getattr(front, name, None)) for name in WINDOW_READERS)


def bring_window_to_front(
    front,
    win: tuple[int, int],
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """`bring_to_front` for one window (public #3172; `front` has the window
    readers): returns how it got there ("already", "activate", "open") only
    once the window in front has been read back as `win`; None if the window
    is gone or never came."""
    if front.front_window() == win:
        return "already"
    if not front.window_alive(*win):
        return None

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_window() == win:
                return True
        return False

    if front.activate_window(*win) and read_back():
        return "activate"
    if front.open_app(win[1]) and read_back():
        return "open"
    return None


def bring_to_front(
    front: FrontApp,
    pid: int,
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Bring `pid` to the front and wait until it is frontmost. Returns how it
    got there ("already", "activate", "open") only once the frontmost app has
    been read back as `pid`; None if it never was (activation declined or not
    obeyed, and the `open -b` fallback did not bring it either)."""
    if front.front_pid() == pid:
        return "already"

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_pid() == pid:
                return True
        return False

    if front.activate(pid) and read_back():
        return "activate"
    if front.open_app(pid) and read_back():
        return "open"
    return None


def make_front_app() -> FrontApp | None:
    if sys.platform == "darwin":
        return MacFrontApp()
    return WindowsFrontApp() if sys.platform == "win32" else None
