"""Public #3172, Windows live: `open` found no window of the app, so the run
starts it from the Start menu — asked once, before the menu opens.

Asked one line at a time, `press return` in the Start menu was refused with
`transient_target_closed` the moment the user clicked the terminal to answer
(run `20261227-130707`). One yes covers the whole search.
"""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.brain import loop as loop_mod
from freefall.brain.loop import Brain
from freefall.commands import Command, parse_line

FRAME = SimpleNamespace(width=1920, height=1080)


class Stub:
    """Only the surface `_start_from_search` touches."""

    def __init__(self, answer=True, app_client=False):
        self.gate = SimpleNamespace(confirm=self._confirm)
        self.cfg = SimpleNamespace(app_client=app_client)
        self.front_app = object()
        self.killswitch = SimpleNamespace(stopped=False)
        self.interrupted = SimpleNamespace(is_set=lambda: False)
        self.ring = SimpleNamespace(newest=lambda: None)
        self.executor = SimpleNamespace(execute=self._execute)
        self._refocus_due = False
        self.answer = answer
        self._answered_in = 999  # the terminal the user answered in
        self._refocus_target = 999
        self.started_pid = 4020  # the app the search brought forward
        self.ran = []
        self.logs = []
        self.printed = []
        self.retargeted = []
        self.asks = []

    async def _confirm(self, cmd, verdict):
        return self.answer

    async def _execute(self, cmd, frame):
        self.ran.append(cmd.as_written)
        return SimpleNamespace(error=None)

    async def _ask_terminal(self, confirm, c, v):
        self.asks.append(v.reason)
        self.into = v.into
        return await confirm(c, v)

    def _log(self, name, **fields):
        self.logs.append((name, fields))

    def print(self, line):
        self.printed.append(line)

    def _answers_at_terminal(self):
        return True

    async def _retarget(self, cmd):
        self.retargeted.append(cmd.as_written)
        self._refocus_target = self.started_pid or self._refocus_target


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
    assert stub.retargeted == ['open "msedge.exe"']


def test_no_answers_nothing():
    stub = Stub(answer=False)
    assert start(stub) is False
    assert stub.ran == []
    assert stub.retargeted == []
    assert [f for n, f in stub.logs if n == "confirm_asked"] == [
        {"line": 'open "msedge.exe"', "ok": False}
    ]


def test_no_terminal_no_prompt():
    stub = Stub()
    stub._answers_at_terminal = lambda: False
    assert start(stub) is False
    assert stub.asks == []
    assert stub.ran == []


def test_app_client_is_left_alone():
    stub = Stub(app_client=True)
    assert start(stub) is False
    assert stub.asks == []
    assert stub.ran == []


def test_a_url_is_not_an_app():
    assert start(Stub(), ok('open "https://example.com"')) is False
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
    assert stub.retargeted == []


def test_a_search_that_started_nothing_is_not_reported_as_started():
    stub = Stub()
    stub.started_pid = None  # the terminal is still in front afterwards
    assert start(stub) is False
    assert stub.ran == ["press win", 'type "msedge"', "press return"]
    assert "STARTED" not in " ".join(stub.printed)
