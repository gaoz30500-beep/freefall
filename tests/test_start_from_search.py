"""Public #3172, Windows live: `open` found no window of the app, so the run
starts it from the Start menu — asked once, before the menu opens.

Asked one line at a time, `press return` in the Start menu was refused with
`transient_target_closed` the moment the user clicked the terminal to answer
(run `20261227-130707`). One yes covers the whole search.

The prompt is answered while the terminal is in front, so `_ask_terminal`
records the terminal as the target and the app answered in. After a no, or a
search that started nothing, that record is dropped (`no_target` on the next
keyboard line), never left as target == answered_in; after a yes the started
app's window is waited for and recorded as the next keyboard line's target,
so a slow cold start does not leave the terminal or the search as the target.
No real input or window: fake front app, fake executor, no plain sleep.
"""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.brain import loop as loop_mod
from freefall.brain.loop import TARGET_NOT_IN_FRONT, Brain
from freefall.commands import Command, parse_line

FRAME = SimpleNamespace(width=1920, height=1080)
TERMINAL, SEARCH, APP = 999, 4242, 4020


class Stub:
    """Only the surface `_start_from_search` touches."""

    def __init__(self, answer=True, app_client=False):
        self.gate = SimpleNamespace(confirm=self._confirm)
        self.cfg = SimpleNamespace(app_client=app_client)
        self.front_app = self
        self.killswitch = SimpleNamespace(stopped=False)
        self.interrupted_flag = False
        self.interrupted = SimpleNamespace(is_set=lambda: self.interrupted_flag)
        self.clock = SimpleNamespace(now=lambda: 100.0)
        self.ring = SimpleNamespace(newest=lambda: None)
        self.executor = SimpleNamespace(execute=self._execute)
        self._refocus_due = False
        self._refocus_target = None
        self._target_kind = None
        self._target_pending = False
        self._bound = None
        self._off_task = False
        self._unbound_win = None
        self._answered_in = None
        self._surface_closed = False
        self._last_refusal = None
        self._target_win = None
        self.answer = answer
        self.started_pid = APP  # the app the search brings forward
        self.search_shows = True
        self.start_delay = 0  # _read_front polls before the app is in front
        self.window_pids = {TERMINAL}  # app windows before the Return
        self.title = None  # the front window's title (for the Start-name match)
        self.front = TERMINAL
        self.kind = None
        self.pending = None
        self.polls = 0
        self.ran = []
        self.logs = []
        self.printed = []
        self.asks = []
        self.into = None
        self._refused_stops = []

    # front app
    def front_pid(self):
        if self.pending is not None:
            self.polls += 1
            if self.polls > self.start_delay:
                self.front, self.kind, self.pending = self.pending, None, None
        return self.front

    def transient_front(self):
        return self.kind

    def app_window_pids(self):
        return set(self.window_pids)

    def _read_front(self):
        return self.front_pid(), self.kind

    def _front_kind(self):
        return self.kind

    async def _wait_search_front(self):
        return await Brain._wait_search_front(self)

    async def _wait_started_app(self, cmd, app, known_pids=None, name=None):
        return await Brain._wait_started_app(self, cmd, app, known_pids, name)

    async def _front_title_matches(self, words):
        return await Brain._front_title_matches(self, words)

    async def _fresh_frame_after(self, t):
        return await Brain._fresh_frame_after(self, t)

    async def _front_window_of(self, pid):
        return await Brain._front_window_of(self, pid)

    def _windows_on(self):
        return Brain._windows_on(self)

    async def _app_window_pids(self):
        return await Brain._app_window_pids(self)

    def _drop_prompt_target(self, cmd):
        return Brain._drop_prompt_target(self, cmd)

    def _stopping(self):
        return False

    def _refuse_keys(self, cmd, result):
        self._refused_stops.append(result)
        return "target app is not in front; nothing was typed"

    def front_window(self):
        return (100, self.front)

    def window_title(self, win, pid):
        return self.title if pid == self.front else None

    async def _confirm(self, cmd, verdict):
        return self.answer

    async def _execute(self, cmd, frame):
        self.ran.append(cmd.as_written)
        if cmd.as_written == "press win" and self.search_shows:
            self.front, self.kind = SEARCH, "search"
        elif cmd.as_written == "press return" and self.started_pid is not None:
            if self.start_delay:
                # The search closes, the app is still starting: the search
                # surface stays in front until the app's window is.
                self.pending, self.polls = self.started_pid, 0
            else:
                self.front, self.kind = self.started_pid, None
        return SimpleNamespace(error=None)

    async def _ask_terminal(self, confirm, c, v):
        # The record the real _ask_terminal leaves: the app in front when the
        # prompt opens and the one the user answered in are the terminal.
        self.asks.append(v.reason)
        self.into = v.into
        self._refocus_due = True
        self._refocus_target = self.front
        self._target_kind = self.kind
        self._answered_in = self.front
        return await confirm(c, v)

    def _log(self, name, **fields):
        self.logs.append((name, fields))

    def print(self, line):
        self.printed.append(line)

    def _answers_at_terminal(self):
        return True


def ok(cmd_text='open "msedge.exe"'):
    cmd = parse_line(cmd_text)
    assert isinstance(cmd, Command)
    return cmd


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def asleep(_s):
        return None

    monkeypatch.setattr(loop_mod.asyncio, "sleep", asleep)


def start(stub, cmd=None):
    return asyncio.run(Brain._start_from_search(stub, cmd or ok(), FRAME))


def dropped(stub):
    return (
        stub._refocus_target is None
        and stub._target_kind is None
        and stub._target_pending is False
        and stub._bound is None
        and stub._off_task is False
        and stub._unbound_win is None
    )


def test_one_yes_covers_press_win_type_and_return():
    stub = Stub()
    assert start(stub) is True
    assert stub.ran == ["press win", 'type "msedge"', "press return"]
    assert stub.asks == ["start it from the Start menu: press win, type msedge, press return"]
    assert stub.into == "the Start menu search"
    asked = [f for n, f in stub.logs if n == "confirm_asked"]
    assert asked == [{"line": 'open "msedge.exe"', "ok": True}]
    assert [f["line"] for n, f in stub.logs if n == "start_search"] == [
        "press win",
        'type "msedge"',
        "press return",
    ]
    # The next keyboard line goes to what the search started, not the terminal.
    assert stub._refocus_due is True
    assert stub._refocus_target == APP and stub._answered_in == TERMINAL
    assert (
        "refocus",
        {"line": "open", "result": "started_from_search", "pid": APP, "via": "new_window"},
    ) in stub.logs


def test_a_slow_app_keeps_being_waited_for():
    stub = Stub()
    stub.start_delay = 5  # in front only after five polls
    assert start(stub) is True
    assert stub._refocus_target == APP
    assert stub._refocus_due is True


def test_no_answers_nothing_and_drops_the_prompt_target():
    stub = Stub(answer=False)
    assert start(stub) is False
    assert stub.ran == []
    assert dropped(stub)
    assert stub._refocus_due is True  # the next keyboard line is refused, not sent
    assert [f for n, f in stub.logs if n == "confirm_asked"] == [{"line": 'open "msedge.exe"', "ok": False}]
    assert ("refocus", {"line": "open", "result": "start_target_dropped"}) in stub.logs
    # With no target the next keyboard line is refused (no_target), never the terminal.
    assert asyncio.run(Brain._refocus(stub, parse_line("press win"))) == TARGET_NOT_IN_FRONT
    assert stub._refused_stops == ["no_target"]


def test_no_terminal_no_prompt():
    stub = Stub()
    stub._answers_at_terminal = lambda: False
    assert start(stub) is None
    assert stub.asks == []
    assert stub.ran == []


def test_app_client_is_left_alone():
    stub = Stub(app_client=True)
    assert start(stub) is None
    assert stub.asks == []
    assert stub.ran == []


def test_a_url_is_not_an_app():
    assert start(Stub(), ok('open "https://example.com"')) is None
    assert start(Stub()) is True  # the app path still works


def test_exe_suffix_is_dropped_for_the_search():
    stub = Stub()
    assert start(stub, ok('open "notepad.exe"')) is True
    assert stub.ran == ["press win", 'type "notepad"', "press return"]


def test_a_failed_line_in_the_search_stops_it():
    stub = Stub()

    async def boom(cmd, frame):
        stub.ran.append(cmd.as_written)
        return SimpleNamespace(error="no keyboard")

    stub.executor.execute = boom
    assert start(stub) is False
    assert stub.ran == ["press win"]
    assert dropped(stub)


def test_a_search_that_never_shows_is_not_typed_into():
    stub = Stub()
    stub.search_shows = False  # the Start search never came to the front
    assert start(stub) is False
    assert stub.ran == ["press win"]  # the name was not typed into the old window
    assert dropped(stub)


def test_a_search_that_started_nothing_is_not_reported_as_started():
    stub = Stub()
    stub.started_pid = None  # the search stays in front afterwards
    assert start(stub) is False
    assert stub.ran == ["press win", 'type "msedge"', "press return"]
    assert "STARTED" not in " ".join(stub.printed)
    assert dropped(stub)


# ---------------------------------------- through the real prompt answer
class FakeFront:
    """A fake frontmost app: the terminal the user answered in (999), the
    Start search (4242) and the started app (4020)."""

    def __init__(self, started_pid=APP, search_shows=True, start_delay=0):
        self.front = TERMINAL
        self.kind = None
        self.started_pid = started_pid
        self.search_shows = search_shows
        self.start_delay = start_delay
        self.pending = None
        self.polls = 0
        self.window_pids = {TERMINAL}
        self.titles = {}

    def front_pid(self):
        if self.pending is not None:
            self.polls += 1
            if self.polls > self.start_delay:
                self.front, self.kind, self.pending = self.pending, None, None
        return self.front

    def transient_front(self):
        return self.kind

    def app_window_pids(self):
        return set(self.window_pids)

    def front_window(self):
        return (100, self.front_pid())

    def window_title(self, win, pid):
        return self.titles.get(pid) if win == 100 else None

    def activate(self, pid):
        self.front = pid
        return True

    def open_app(self, pid):
        return False

    def bundle_id(self, pid):
        return None

    def app_name(self, pid):
        return None

    def after_line(self, text):
        if text == "press win" and self.search_shows:
            self.front, self.kind = SEARCH, "search"
        elif text == "press return" and self.started_pid is not None:
            if self.start_delay:
                # The search closes, the app is still starting: the search
                # surface stays in front until the app's window is.
                self.pending, self.polls = self.started_pid, 0
            else:
                self.front, self.kind = self.started_pid, None


def real_brain(
    monkeypatch,
    answer=True,
    started_pid=APP,
    search_shows=True,
    start_delay=0,
    lookup=None,
    finder=None,
    script='done "x"\n',
    after_answer=None,
    kill_on_answer=False,
    max_turns=1,
):
    from brain_host import as_brain_host
    from test_brain import make

    as_brain_host(monkeypatch, "windows")
    brain, _provider, _backend, _decider = make(
        script, platform="windows", early_done_threshold=None, verify_done=False, max_turns=max_turns
    )
    front = FakeFront(started_pid=started_pid, search_shows=search_shows, start_delay=start_delay)
    brain.front_app = front
    brain._answers_at_terminal = lambda: True
    asked = []

    async def confirm(cmd, verdict):
        asked.append(verdict.reason)
        if after_answer is not None:
            after_answer()
        if kill_on_answer:
            brain.killswitch.trigger("Esc pressed twice")
        return answer

    brain.gate.confirm = confirm
    orig = brain.executor.execute
    ran = []

    async def execute(cmd, frame):
        ran.append(cmd.as_written)
        res = await orig(cmd, frame)
        front.after_line(cmd.as_written)
        return res

    brain.executor.execute = execute
    if lookup is not None:
        brain.executor.open_app_named = lookup
    if finder is not None:
        brain.executor.start_app_search = finder
    return brain, front, asked, ran


def test_a_real_prompt_answer_yes_leaves_the_app_as_the_next_target(monkeypatch):
    brain, _front, asked, _ran = real_brain(monkeypatch, answer=True, start_delay=3)
    assert asyncio.run(brain._start_from_search(ok(), brain.ring.newest())) is True
    assert asked == ["start it from the Start menu: press win, type msedge, press return"]
    # The terminal is the app answered in, the started app is the target.
    assert brain._answered_in == TERMINAL
    assert brain._refocus_target == APP and brain._refocus_target != brain._answered_in
    # The next keyboard line is allowed: the refocus reads the started app in front.
    assert asyncio.run(brain._refocus(parse_line("press ctrl+l"))) is None
    assert brain._refocus_due is False


def test_a_real_prompt_answer_no_drops_the_terminal_target(monkeypatch):
    brain, _front, _asked, _ran = real_brain(monkeypatch, answer=False)
    assert asyncio.run(brain._start_from_search(ok(), brain.ring.newest())) is False
    assert brain._refocus_target is None and brain._target_kind is None
    assert brain._target_pending is False and brain._bound is None
    # A keyboard line after the no is refused (no_target), never sent to the terminal.
    assert asyncio.run(brain._refocus(parse_line("press win"))) == TARGET_NOT_IN_FRONT


def test_a_real_search_that_starts_nothing_drops_the_target(monkeypatch):
    brain, _front, _asked, _ran = real_brain(monkeypatch, answer=True, started_pid=None)
    assert asyncio.run(brain._start_from_search(ok(), brain.ring.newest())) is False
    assert brain._refocus_target is None
    assert asyncio.run(brain._refocus(parse_line("press win"))) == TARGET_NOT_IN_FRONT


def test_the_start_search_name_comes_from_the_start_apps_lookup():
    stub = Stub()
    stub.executor.start_app_search = lambda query: "计算器" if query == "calc.exe" else None
    assert start(stub, ok('open "calc.exe"')) is True
    assert stub.asks == ["start it from the Start menu: press win, type 计算器, press return"]
    assert stub.ran == ["press win", 'type "计算器"', "press return"]


def test_an_unmatched_start_name_falls_back_to_the_exe_stem():
    stub = Stub()
    stub.executor.start_app_search = lambda query: None
    assert start(stub, ok('open "calc.exe"')) is True
    assert stub.ran == ["press win", 'type "calc"', "press return"]


def test_a_new_window_pid_is_taken_when_the_exe_name_lookup_misses():
    stub = Stub()
    stub.executor.open_app_named = lambda name: None
    assert start(stub, ok('open "calc.exe"')) is True
    assert stub._refocus_target == APP
    assert (
        "refocus",
        {"line": "open", "result": "started_from_search", "pid": APP, "via": "new_window"},
    ) in stub.logs


def test_an_existing_window_is_not_taken_as_the_started_app():
    stub = Stub()
    stub.window_pids = {TERMINAL, APP}  # APP was already on screen before the Return
    stub.executor.open_app_named = lambda name: None
    assert start(stub, ok('open "calc.exe"')) is False
    assert "STARTED" not in " ".join(stub.printed)
    assert dropped(stub)


def test_open_calc_uses_the_start_name_and_the_new_window_as_target(monkeypatch):
    brain, _front, asked, ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "计算器"
    )
    events = []
    brain.telemetry = SimpleNamespace(event=lambda t, **kw: events.append((t, kw)))
    assert asyncio.run(brain._start_from_search(ok('open "calc.exe"'), brain.ring.newest())) is True
    assert asked == ["start it from the Start menu: press win, type 计算器, press return"]
    assert ran == ["press win", 'type "计算器"', "press return"]
    assert brain._refocus_target == 5555 and brain._answered_in == TERMINAL
    assert (
        "refocus",
        {"line": "open", "result": "started_from_search", "pid": 5555, "via": "new_window"},
    ) in events
    assert asyncio.run(brain._refocus(parse_line("press ctrl+a"))) is None


def test_an_open_with_no_usable_window_takes_the_start_menu_path(monkeypatch):
    # The lookup returned None (no window of the app running, or only a hung
    # window skipped): the open line is a soft error and the start-from-search
    # confirmation path runs (one yes, then press win / type / press return).
    from freefall.brain.loop import ActionTiming

    brain, _front, asked, ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "Microsoft Edge"
    )
    brain.executor.live = True
    brain.task = "open the browser"
    cmd = ok('open "msedge.exe"')
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))
    assert asked == ["start it from the Start menu: press win, type Microsoft Edge, press return"]
    assert ran == ['open "msedge.exe"', "press win", 'type "Microsoft Edge"', "press return"]
    assert t.extra.get("started_from_search") is True and "error" not in t.extra
    assert brain._refocus_target == 5555 and not brain.killswitch.stopped
    # The error note already in `confirmed` told the model to start the app
    # itself ("press win, type its name, press return"): after the start it is
    # replaced, so the next turn does not search Start again (172220).
    assert brain.confirmed[-1] == (
        'open "msedge.exe" (started from the Start menu; opening now, do not search Start yourself)'
    )
    assert "press win" not in brain.confirmed[-1] and "Start it the way" not in brain.confirmed[-1]
    assert any("do not search Start yourself" in f for f in brain.feedback)


def test_an_open_of_a_folder_or_a_file_never_reaches_the_start_search(monkeypatch):
    """`open "Downloads"` is not an app with no window: nothing may be typed
    into the Start search for it. It answers with an error and the run goes
    on (the rest of the turn is not skipped)."""
    from freefall.brain.loop import ActionTiming

    brain, _front, asked, ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "Downloads"
    )
    brain.executor.live = True
    brain.task = "open my downloads folder"
    cmd = ok('open "Downloads"')
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))
    assert asked == []  # no "start it from the Start menu" prompt
    assert ran == ['open "Downloads"']  # no press win, no typing
    assert "is a folder or a file, not an app" in (t.extra.get("error") or "")
    assert t.extra.get("started_from_search") is None
    assert '"Downloads" is a folder or a file, not an app' in brain.feedback[-1]
    # Nothing was sent anywhere: this is not a refused line, so the run goes
    # on instead of being stopped for it (a mutating line that failed stops
    # the run).
    assert brain.killswitch.stopped is False
    assert brain._soft_turn is True


def test_a_soft_error_turn_is_not_counted_as_a_refused_turn(monkeypatch):
    """`open` of an app with no window skips the rest of its turn like a
    refused line, but nothing was refused. Counting these turns as refusals
    stopped the run after three turns of "no window of that app" with
    "nothing ran" — the answer this branch exists to avoid."""
    from freefall.brain.loop import REFUSED_TURNS_LIMIT, RunResult

    brain, _front, _asked, _ran = real_brain(monkeypatch)
    brain._turn_actions = []
    brain._refused_turn = True
    brain._soft_turn = True
    brain._refused_streak = REFUSED_TURNS_LIMIT - 1
    result = RunResult("max_turns")
    assert brain._repeat_check(None, result) is False
    assert brain._refused_streak == REFUSED_TURNS_LIMIT - 1
    assert result.status == "max_turns"
    # A real refusal still counts, and still ends the run at the limit.
    brain._soft_turn = False
    assert brain._repeat_check(None, result) is True
    assert result.status == "stuck"


def test_three_folder_turns_do_not_stop_the_run_as_nothing_ran(monkeypatch):
    """A folder named to `open` never reaches the screen, so the run may not
    end on it as a refusal: three such turns used to stop the run (a failed
    `open` is a mutating line that stops it)."""
    brain, _front, asked, ran = real_brain(
        monkeypatch,
        answer=True,
        started_pid=5555,
        lookup=lambda name: None,
        finder=lambda q: "Downloads",
        script=['open "Downloads"\n'] * 3,
        max_turns=3,
    )
    brain.executor.live = True
    result = asyncio.run(brain.run("open my downloads folder"))
    assert asked == []  # no Start search for a folder's name
    assert ran and set(ran) == {'open "Downloads"'}  # nothing typed, nothing pressed
    assert brain.killswitch.stopped is False
    assert "nothing ran" not in (result.error or "")
    assert result.status in ("max_turns", "stuck"), result
    if result.status == "stuck":
        # The same three lines in three turns: the repeat guard (#936), not a
        # refusal, is what may end it.
        assert "same actions" in (result.error or "")


def test_declining_the_start_twice_ends_as_stuck_not_as_nothing_ran(monkeypatch):
    """Two declined starts in a row are the same actions: the repeat guard
    ends the run as stuck (upstream #936), not as "every line was refused"."""
    brain, _front, asked, ran = real_brain(
        monkeypatch,
        answer=False,
        started_pid=5555,
        lookup=lambda name: None,
        finder=lambda q: "Ghost",
        script=['open "ghost.exe"\n'] * 4,
        max_turns=4,
    )
    brain.executor.live = True
    result = asyncio.run(brain.run("open Ghost"))
    assert asked and ran  # it asked and was declined, and ran nothing more
    assert result.status == "stuck", result
    assert "nothing ran" not in (result.error or "")
    assert "same actions" in (result.error or "")


def test_a_browser_web_result_is_not_taken_as_the_started_app(monkeypatch):
    """A name the Start index does not know searches the web: the browser
    window that shows the result is new too, and typing into it is worse
    than no target."""
    brain, front, _asked, _ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "计算器"
    )
    front.bundle_id = lambda pid: "chrome.exe"
    events = []
    brain.telemetry = SimpleNamespace(event=lambda t, **kw: events.append((t, kw)))
    assert asyncio.run(brain._start_from_search(ok('open "calc.exe"'), brain.ring.newest())) is False
    assert brain._refocus_target is None
    assert ("start_search", {"line": "new_window_unverified", "app": "计算器"}) in events


def test_a_browser_the_search_was_asked_for_is_taken(monkeypatch):
    brain, front, _asked, _ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "Microsoft Edge"
    )
    front.bundle_id = lambda pid: "msedge.exe"
    assert asyncio.run(brain._start_from_search(ok('open "msedge.exe"'), brain.ring.newest())) is True
    assert brain._refocus_target == 5555


def test_another_apps_new_window_is_still_taken(monkeypatch):
    """The guard judges a browser only: an app whose window title differs
    from its Start name (终端, "Windows PowerShell") is still the target."""
    brain, front, _asked, _ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "终端"
    )
    front.bundle_id = lambda pid: "windowsterminal.exe"
    assert asyncio.run(brain._start_from_search(ok('open "wt.exe"'), brain.ring.newest())) is True
    assert brain._refocus_target == 5555


def test_a_browser_named_by_its_display_name_is_the_app_not_a_web_result(monkeypatch):
    """A task writes `open "Microsoft Edge"` too, and the fallback runs for a
    display-name request as well (the title lookup failed). `_exe_key` of a
    display name is `microsoft edge`, which is in neither BROWSER_EXES nor the
    exe the window reports: the guard called the asked-for Edge a Bing result
    and left the run with no target."""
    for asked, exe in (("Microsoft Edge", "msedge.exe"), ("Google Chrome", "chrome.exe")):
        brain, front, _asked, _ran = real_brain(
            monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q, a=asked: a
        )
        front.bundle_id = lambda pid, e=exe: e
        line = f'open "{asked}"'
        assert asyncio.run(brain._start_from_search(ok(line), brain.ring.newest())) is True, asked
        assert brain._refocus_target == 5555, asked


def test_a_kind_word_is_still_a_web_result(monkeypatch):
    """`open "浏览器"` names any browser, so a browser that comes forward is
    the search's web page, not the app: it stays no target."""
    brain, front, _asked, _ran = real_brain(
        monkeypatch, answer=True, started_pid=5555, lookup=lambda name: None, finder=lambda q: "浏览器"
    )
    front.bundle_id = lambda pid: "chrome.exe"
    assert asyncio.run(brain._start_from_search(ok('open "浏览器"'), brain.ring.newest())) is False
    assert brain._refocus_target is None


def test_a_web_result_seen_twice_ends_the_wait_early(monkeypatch):
    """The page that stays in front is judged again on the next poll: no app
    is coming, so the wait ends instead of reading the same pid 60 times."""
    brain, front, _asked, _ran = real_brain(
        monkeypatch, answer=True, started_pid=7777, lookup=lambda name: None, finder=lambda q: "Ghost"
    )
    reads = []

    def bundle(pid):
        reads.append(pid)
        return "chrome.exe"

    front.bundle_id = bundle
    assert asyncio.run(brain._start_from_search(ok('open "Ghost"'), brain.ring.newest())) is False
    assert len(reads) <= 3, reads  # not START_APP_WAIT_TRIES = 60


def test_a_started_app_waits_for_a_fresh_screenshot():
    # The frame in the ring may still be the Start-menu search screen from
    # before the launch (runs 20261230-172347 / 174329): the next turn waits
    # for a frame captured after the app came forward.
    stub = Stub()
    waits = []

    class Ring:
        def newest(self):
            return None

        async def wait_for(self, predicate, timeout):
            waits.append(timeout)
            frame = SimpleNamespace(t=stub.clock.now())
            assert predicate(frame)
            return frame

    stub.ring = Ring()
    assert start(stub, ok('open "calc.exe"')) is True
    assert waits == [loop_mod.SCREEN_FRAME_WAIT_S]
    assert stub._refocus_target == APP


def test_a_running_store_app_is_claimed_by_the_window_title():
    # Calculator is already open behind ApplicationFrameHost.exe: its pid is
    # in the pre-Return pool and calc.exe names neither the host nor
    # CalculatorApp.exe. The Start-menu display name (计算器) matches the
    # front window title, so it is claimed instead of waiting for a new pid.
    stub = Stub()
    host = 4021
    stub.started_pid = host
    stub.window_pids = {TERMINAL, host}
    stub.executor.start_app_search = lambda q: "计算器"
    stub.title = "计算器"
    assert start(stub, ok('open "calc.exe"')) is True
    assert stub.ran == ["press win", 'type "计算器"', "press return"]
    assert stub._refocus_target == host
    assert (
        "refocus",
        {"line": "open", "result": "started_from_search", "pid": host, "via": "window_title"},
    ) in stub.logs


def test_a_started_app_records_its_exact_window(monkeypatch):
    # With window readers the target needs its exact window handle, not only
    # its pid (the Store app and the frame host share the pid; #870).
    import freefall.brain.loop as loop_mod

    stub = Stub()
    host = 4022
    stub.started_pid = host
    stub.window_pids = {TERMINAL, host}
    stub.executor.start_app_search = lambda q: "计算器"
    stub.title = "计算器"
    monkeypatch.setattr(loop_mod, "window_readers", lambda app: True)
    assert start(stub, ok('open "calc.exe"')) is True
    assert stub._target_win == (100, host)
    assert stub._surface_closed is False


def test_an_already_open_store_app_is_claimed_by_the_front_window_title(monkeypatch):
    from freefall.brain.loop import ActionTiming

    host = 4500
    brain, front, asked, ran = real_brain(
        monkeypatch, answer=True, started_pid=host, lookup=lambda name: None, finder=lambda q: "计算器"
    )
    front.window_pids = {TERMINAL, host}
    front.titles = {host: "计算器"}
    events = []
    brain.telemetry = SimpleNamespace(event=lambda t, **kw: events.append((t, kw)))
    brain.executor.live = True
    brain.task = "open calculator"
    cmd = ok('open "calc.exe"')
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))

    assert asked == ["start it from the Start menu: press win, type 计算器, press return"]
    assert ran == ['open "calc.exe"', "press win", 'type "计算器"', "press return"]
    assert brain._refocus_target == host
    assert t.extra.get("started_from_search") is True and "error" not in t.extra
    assert (
        "refocus",
        {"line": "open", "result": "started_from_search", "pid": host, "via": "window_title"},
    ) in events


def test_a_takeover_during_the_start_steps_aborts_them():
    # #3172: the start sequence no longer ignores a takeover for 12 s. The
    # prompt's target is dropped, so the next keyboard line is refused.
    stub = Stub()
    stub.interrupted_flag = True
    assert start(stub) is False
    assert stub.ran == []  # no step was sent
    assert dropped(stub) and "STARTED" not in " ".join(stub.printed)
    assert ("start_search", {"line": "aborted", "error": "a takeover during the approved start"}) in stub.logs


def test_an_esc_kill_switch_mid_steps_aborts_the_start():
    stub = Stub()
    orig = stub.executor.execute

    async def execute(cmd, frame):
        res = await orig(cmd, frame)
        if cmd.as_written == "press win":
            stub.killswitch.stopped = True  # Esc twice while the steps run
        return res

    stub.executor.execute = execute
    assert start(stub) is False
    assert stub.ran == ["press win"]  # the remaining steps were never sent
    assert dropped(stub) and "STARTED" not in " ".join(stub.printed)


def test_a_mouse_tail_after_answering_stops_the_start(monkeypatch):
    from freefall.brain.loop import ActionTiming

    holder = {}
    brain, _front, asked, ran = real_brain(
        monkeypatch,
        answer=True,
        started_pid=5555,
        lookup=lambda name: None,
        finder=lambda q: "Microsoft Edge",
        after_answer=lambda: holder["brain"].interrupt("user mouse_move"),
    )
    holder["brain"] = brain
    events = []
    brain.telemetry = SimpleNamespace(event=lambda t, **kw: events.append((t, kw)))
    brain.executor.live = True
    brain.task = "open the browser"
    cmd = ok('open "msedge.exe"')
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))

    # #3172: only the click that answered the prompt is excused. A mouse_move
    # after the answer is a takeover, and the start steps do not run.
    assert ran == ['open "msedge.exe"']
    assert brain.takeovers == 1 and brain.interrupted.is_set()
    assert t.extra.get("started_from_search") is not True
    results = [kw.get("result") for ty, kw in events if ty == "refocus"]
    assert "started_from_search" not in results and "start_target_dropped" in results
    assert not brain.killswitch.stopped


def test_esc_twice_during_the_start_prompt_still_stops_the_run(monkeypatch):
    brain, _front, asked, ran = real_brain(
        monkeypatch,
        answer=True,
        started_pid=5555,
        lookup=lambda name: None,
        finder=lambda q: "Microsoft Edge",
        script='open "msedge.exe"\n',
        kill_on_answer=True,
    )
    brain.executor.live = True
    result = asyncio.run(brain.run("open the browser"))
    assert result.status == "stopped" and result.summary == "Esc pressed twice"
    assert ran == ['open "msedge.exe"']  # no start step ran after Esc
    assert brain._refocus_target is None
