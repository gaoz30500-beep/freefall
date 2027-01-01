"""Windows live: an already-open app whose window is hung.

`open "msedge.exe"` and the Start-menu start look a running app's window up by
its executable name. A hung window (IsHungAppWindow: its thread is not
answering messages) would take SetForegroundWindow and then swallow every key
of the approved line. Such a window is passed over for one of the app that
answers, and logged as refocus result `window_hung`. When every window of the
app is hung the topmost one is activated anyway (`window_hung_activated`):
activating a slow window costs a turn, but returning None sends `open` to the
Start menu, which starts one more copy of an app that is already running. Off
line: fake Win32, no real window is touched.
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
FRAMEHOST, CALC = 400, 401
EXES = {MSEDGE: "msedge.exe", NOTEPAD: "notepad.exe", CHROME: "chrome.exe"}


class FakeUser32:
    """One desktop of visible, unowned top-level windows (top of the z-order
    first) and which of them are hung."""

    def __init__(self, windows, hung=(), titles=None, child_pids=None):
        self.windows = list(windows)  # [(hwnd, pid)]
        self.hung = set(hung)
        self.titles = dict(titles or {})
        self.child_pids = dict(child_pids or {})  # top hwnd -> (CoreWindow child, app pid)

    def EnumWindows(self, visit, lparam):
        for hwnd, _pid in self.windows:
            if not visit(hwnd, lparam):
                return 0
        return 1

    def IsWindowVisible(self, hwnd):
        return 1

    def IsWindow(self, hwnd):
        pids = dict(self.windows)
        pids.update({child: pid for child, pid in self.child_pids.values()})
        return 1 if hwnd in pids else 0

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
        pids = dict(self.windows)
        pids.update({child: pid for child, pid in self.child_pids.values()})
        pid = pids[hwnd]
        if pid_ref is not None:
            pid_ref._obj.value = pid
        return 7

    def FindWindowExW(self, parent, child_after, cls, title):
        found = self.child_pids.get(parent)
        return found[0] if found is not None and cls == focus.CORE_WINDOW_CLASS else 0

    def GetWindowTextW(self, hwnd, buf, n):
        buf.value = self.titles.get(hwnd, "")
        return len(buf.value)


def fake_front(monkeypatch, windows, hung=(), titles=None, exes=None, child_pids=None, start_app=None):
    """A real WindowsFrontApp over a fake user32 and fake bundle_id; its
    activation only records what it was asked to bring forward."""
    user32 = FakeUser32(windows, hung, titles=titles, child_pids=child_pids)
    fake = SimpleNamespace(
        ctypes=ctypes, wintypes=wintypes, user32=user32, kernel32=SimpleNamespace(), enum_proc=lambda f: f
    )
    monkeypatch.setattr(focus, "_win32", lambda: fake)
    monkeypatch.setattr(focus, "start_app_search", lambda q: start_app)
    app = focus.WindowsFrontApp()
    app.bundle_id = lambda pid: (exes or EXES).get(pid)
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
    assert ("refocus", {"target": "msedge", "result": "window_hung"}) in events


def test_a_hung_window_of_another_app_is_not_skipped_as_this_apps(monkeypatch):
    # The hung window belongs to notepad; msedge has a usable window anyway.
    windows = [(11, NOTEPAD), (12, MSEDGE)]
    app, activated, events = fake_front(monkeypatch, windows, hung={11})

    assert app.open_named("msedge.exe") == (12, MSEDGE)
    assert activated == [(12, MSEDGE)]
    assert ("refocus", {"target": "msedge", "result": "window_hung"}) not in events


def test_open_with_only_a_hung_window_activates_it_instead_of_starting_a_copy(monkeypatch):
    # The app's only window is hung: it is activated anyway and logged as
    # window_hung_activated. Returning None would send `open` to the Start
    # menu and start a second copy of an app that is already running.
    windows = [(11, MSEDGE), (21, NOTEPAD)]
    app, activated, events = fake_front(monkeypatch, windows, hung={11})

    assert app.open_named("msedge.exe") == (11, MSEDGE)
    assert activated == [(11, MSEDGE)]
    assert ("refocus", {"target": "msedge", "result": "window_hung"}) in events
    assert ("refocus", {"target": "msedge", "result": "window_hung_activated"}) in events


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
    assert ("refocus", {"target": "msedge", "result": "window_hung"}) in logged
    assert "error" not in t.extra and not brain.killswitch.stopped


def test_open_calc_finds_a_running_store_app_by_start_name_and_window_title(monkeypatch):
    # Calculator behind ApplicationFrameHost.exe: calc.exe names neither the
    # host nor the package exe (CalculatorApp.exe), so the Start-menu display
    # name (计算器) is matched against the window title.
    windows = [(31, FRAMEHOST), (21, NOTEPAD)]
    titles = {31: "计算器", 21: "无标题 - 记事本"}
    app, activated, events = fake_front(
        monkeypatch,
        windows,
        titles=titles,
        exes={FRAMEHOST: "applicationframehost.exe", CALC: "CalculatorApp.exe", NOTEPAD: "notepad.exe"},
        child_pids={31: (99, CALC)},
        start_app="计算器",
    )

    assert app.open_named("calc.exe") == (31, FRAMEHOST)
    assert activated == [(31, FRAMEHOST)]
    assert events == []


def test_open_calculator_app_exe_matches_the_store_app_behind_the_frame_host(monkeypatch):
    # The package's own exe name (CalculatorApp.exe) is the hosted pid's
    # bundle_id, through the frame host window (hosted_pid, #870).
    windows = [(31, FRAMEHOST), (21, NOTEPAD)]
    app, activated, _events = fake_front(
        monkeypatch,
        windows,
        titles={31: "计算器", 21: "无标题 - 记事本"},
        exes={FRAMEHOST: "applicationframehost.exe", CALC: "CalculatorApp.exe", NOTEPAD: "notepad.exe"},
        child_pids={31: (99, CALC)},
        start_app="计算器",
    )

    assert app.open_named("CalculatorApp.exe") == (31, FRAMEHOST)
    assert activated == [(31, FRAMEHOST)]


def test_a_document_title_containing_the_start_name_is_not_the_calculator(monkeypatch):
    # Notepad editing 计算器.txt: the title contains 计算器 but is not that app.
    windows = [(21, NOTEPAD)]
    app, activated, _events = fake_front(
        monkeypatch,
        windows,
        titles={21: "计算器.txt - 记事本"},
        exes={FRAMEHOST: "applicationframehost.exe", CALC: "CalculatorApp.exe", NOTEPAD: "notepad.exe"},
        start_app="计算器",
    )

    assert app.open_named("calc.exe") is None
    assert activated == []


def test_a_browser_page_titled_like_the_app_is_not_the_store_app(monkeypatch):
    # A Chrome page titled 计算器 - Google Chrome matches the first title
    # part only: a non-hosted window is named by its last part.
    windows = [(41, CHROME)]
    app, activated, _events = fake_front(
        monkeypatch,
        windows,
        titles={41: "计算器 - Google Chrome"},
        exes={FRAMEHOST: "applicationframehost.exe", CALC: "CalculatorApp.exe", CHROME: "chrome.exe"},
        start_app="计算器",
    )

    assert app.open_named("calc.exe") is None
    assert activated == []


def test_a_hosted_store_window_matches_any_title_part(monkeypatch):
    # A frame-hosted Store app (hosted_pid known) may carry a section in its
    # title (计算器 - 标准): any part naming the app counts.
    windows = [(31, FRAMEHOST)]
    app, activated, _events = fake_front(
        monkeypatch,
        windows,
        titles={31: "计算器 - 标准"},
        exes={FRAMEHOST: "applicationframehost.exe", CALC: "CalculatorApp.exe"},
        child_pids={31: (99, CALC)},
        start_app="计算器",
    )

    assert app.open_named("calc.exe") == (31, FRAMEHOST)
    assert activated == [(31, FRAMEHOST)]
