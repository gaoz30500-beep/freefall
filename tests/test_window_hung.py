"""Windows live: an already-open app whose window is hung is not activated.

`open "msedge.exe"` and the Start-menu start look a running app's window up by
its executable name. A hung window (IsHungAppWindow: its thread is not
answering messages) would take SetForegroundWindow and then swallow every key
of the approved line. Such a window is now skipped (logged as refocus result
`window_hung`) and the app's next usable window is taken; when no usable
window is left the lookup returns None and `open` follows the Start-menu
path. Offline: fake Win32, no real window is touched.
"""

import asyncio
import ctypes
from types import SimpleNamespace
from ctypes import wintypes

from freefall.act import focus
from freefall.brain.loop import ActionTiming
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider

from brain_host import as_brain_host
from test_brain import make

MSEDGE, NOTEPAD, CHROME = 100, 200, 300
EXES = {MSEDGE: "msedge.exe", NOTEPAD: "notepad.exe", CHROME: "chrome.exe"}


class FakeUser32:
    """One desktop of visible, unowned top-level windows (top of the z-order
    first) and which of them are hung."""

    def __init__(self, windows, hung=()):
        self.windows = list(windows)  # [(hwnd, pid)]
        self.hung = set(hung)

    def EnumWindows(self, visit, lparam):
        for hwnd, _pid in self.windows:
            if not visit(hwnd, lparam):
                return 0
        return 1

    def IsWindowVisible(self, hwnd):
        return 1

    def IsHungAppWindow(self, hwnd):
        return 1 if hwnd in self.hung else 0

    def GetWindow(self, hwnd, cmd):
        return 0  # unowned

    def GetClassNameW(self, hwnd, buf, n):
        buf.value = "Chrome_WidgetWin_1"
        return len(buf.value)

    def GetWindowLongW(self, hwnd, index):
        return 0

    def GetWindowThreadProcessId(self, hwnd, pid_ref):
        pid = dict(self.windows)[hwnd]
        if pid_ref is not None:
            pid_ref._obj.value = pid
        return 7


def fake_front(monkeypatch, windows, hung=()):
    """A real WindowsFrontApp over a fake user32 and fake bundle_id; its
    activation only records what it was asked to bring forward."""
    user32 = FakeUser32(windows, hung)
    fake = SimpleNamespace(
        ctypes=ctypes, wintypes=wintypes, user32=user32, kernel32=SimpleNamespace(), enum_proc=lambda f: f
    )
    monkeypatch.setattr(focus, "_win32", lambda: fake)
    app = focus.WindowsFrontApp()
    app.bundle_id = lambda pid: EXES.get(pid)
    activated = []
    app.activate_window = lambda win, pid: (activated.append((win, pid)) or True)
    events = []
    app.log_event = lambda type_, **kw: events.append((type_, kw))
    return app, activated, events


def test_a_hung_window_is_skipped_for_the_apps_next_usable_window(monkeypatch):
    # Two windows of the app: the top one is hung, the second answers.
    windows = [(11, MSEDGE), (12, MSEDGE), (21, NOTEPAD)]
    app, activated, events = fake_front(monkeypatch, windows, hung={11})

    assert app.open_named("msedge.exe") == (12, MSEDGE)
    assert activated == [(12, MSEDGE)]  # the hung 11 was never activated
    assert ("refocus", {"line": "open", "result": "window_hung"}) in events


def test_a_hung_window_of_another_app_is_not_skipped_as_this_apps(monkeypatch):
    # The hung window belongs to notepad; msedge has a usable window anyway.
    windows = [(11, NOTEPAD), (12, MSEDGE)]
    app, activated, events = fake_front(monkeypatch, windows, hung={11})

    assert app.open_named("msedge.exe") == (12, MSEDGE)
    assert activated == [(12, MSEDGE)]
    assert ("refocus", {"line": "open", "result": "window_hung"}) not in events


def test_open_with_only_a_hung_window_finds_nothing_to_activate(monkeypatch):
    # The app has only a hung window: nothing is activated and the lookup
    # returns None, so `open` follows the Start-menu path.
    windows = [(11, MSEDGE), (21, NOTEPAD)]
    app, activated, events = fake_front(monkeypatch, windows, hung={11})

    assert app.open_named("msedge.exe") is None
    assert activated == []
    assert ("refocus", {"line": "open", "result": "window_hung"}) in events


def test_open_dispatch_skips_the_hung_window_and_logs_it_in_the_brain(monkeypatch):
    # Through Brain._dispatch: `open "msedge.exe"` activates the usable
    # window, not the hung one, and the run log records window_hung.
    as_brain_host(monkeypatch, "windows")
    windows = [(11, MSEDGE), (12, MSEDGE)]
    app, activated, _events = fake_front(monkeypatch, windows, hung={11})
    app.log_event = None
    brain, _provider, _backend, _decider = make(
        'done "x"\n', decider=FakeDecider({"risk": 0}), dry_run=False, max_turns=1, platform="windows"
    )
    logged = []
    brain.telemetry = SimpleNamespace(event=lambda type_, **kw: logged.append((type_, kw)))
    brain.front_app = app
    app.log_event = brain._log
    brain.executor.live = True
    brain.executor.open_app_named = app.open_named
    brain.task = "bring the browser back"
    cmd = parse_line('open "msedge.exe"')
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))

    assert activated == [(12, MSEDGE)]
    assert brain._opened == "msedge.exe"
    assert ("refocus", {"line": "open", "result": "window_hung"}) in logged
    assert "error" not in t.extra and not brain.killswitch.stopped
