"""One reply that writes the same pointer action again and again.

A public review (Freefall on a local model) watched it press the
Text tool 115 times in about 16 seconds from one reply; the repeat guard only
compared whole turns, so every copy ran. Now, once SAME_LINE_LIMIT copies in
a row ran with no change on screen for SAME_LINE_QUIET_S, the next copy and
the rest of that reply are skipped. Fake provider and dry-run backend:
nothing real is clicked.
"""

import asyncio

from freefall.brain.loop import SAME_LINE_HARD_LIMIT, SAME_LINE_LIMIT, SAME_POINT_LIMIT
from freefall.decide.fake import FakeDecider
from freefall.types import Frame
from test_brain import DISPLAY, _clicks, _live, make


def _each_action_takes(brain, seconds, *, screen_moves=False):
    """Each executed line moves the brain's clock on by `seconds`; with
    `screen_moves`, a changed frame arrives after it (a stepper's "+")."""
    now = [brain.clock.now()]
    brain.clock.now = lambda: now[0]
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        now[0] += seconds
        if screen_moves:
            n = brain.ring.changes + 1
            brain.ring.push(Frame(b"\xff\xd8moved" + n.to_bytes(4, "big"), 1280, 831, now[0], display=DISPLAY))
        return res

    brain.executor.execute = execute


def _key_downs(backend):
    return sum(e.kind == "key_down" for e in backend.posted)


def test_115_identical_clicks_stop_after_the_limit_with_the_rest_of_the_reply():
    reply = "click 746 519\n" * 115 + "press return\n"
    brain, provider, backend, _ = _live([reply, "click 100 200\n"], max_turns=2)
    _each_action_takes(brain, 0.15)
    result = asyncio.run(brain.run("add the title"))
    # SAME_LINE_LIMIT copies ran; the Return planned after them did not; the
    # next turn's different click did.
    assert _clicks(backend) == SAME_LINE_LIMIT + 1, result
    assert _key_downs(backend) == 0
    assert sum(1 for t in result.timings if t.extra.get("repeat_skipped")) == 1
    told = provider.calls[1]["messages"][1].content
    assert "wrote click 746 519 again and again" in told
    assert "the next copy and the rest of that reply were skipped" in told


def test_a_click_that_changes_the_screen_every_time_always_runs():
    brain, _, backend, _ = _live(["click 746 519\n" * 20], max_turns=1)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("raise the count to 20"))
    assert _clicks(backend) == 20, result
    assert not [t for t in result.timings if t.extra.get("repeat_skipped")]


def test_a_fast_burst_of_the_same_click_runs_whole():
    """Twenty clicks in 0.2 s are over before a frame could show a change."""
    brain, _, backend, _ = _live(["click 746 519\n" * 20], max_turns=1)
    _each_action_takes(brain, 0.01)
    result = asyncio.run(brain.run("raise the count"))
    assert _clicks(backend) == 20, result


def test_keys_and_typing_are_never_cut_short():
    """A masked password field or an app behind the front window shows no
    change, so a slow burst of Backspace and the typing after it run whole."""
    reply = "press backspace\n" * 20 + 'type "hunter2"\n' * 10
    brain, _, backend, _ = _live([reply], max_turns=1)
    _each_action_takes(brain, 0.2)
    result = asyncio.run(brain.run("fix the password"))
    assert _key_downs(backend) >= 20, result
    assert [e.text for e in backend.posted if e.kind == "unicode"].count("hunter2") == 10
    assert not [t for t in result.timings if t.extra.get("repeat_skipped")]


def test_a_different_line_in_between_starts_a_new_count():
    reply = ("click 746 519\n" * 5 + "click 30 30\n") * 4
    brain, _, backend, _ = _live([reply], max_turns=1)
    _each_action_takes(brain, 0.3)
    result = asyncio.run(brain.run("step through the form"))
    assert _clicks(backend) == 24, result


def test_dry_run_shows_every_line():
    brain, _, _, _ = make(["click 746 519\n" * 30], decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=1)
    _each_action_takes(brain, 0.15)
    result = asyncio.run(brain.run("add the title"))
    assert not [t for t in result.timings if t.extra.get("repeat_skipped")]
    assert sum(t.command == "click 746 519" for t in result.timings) == 30


def test_the_same_capped_reply_every_turn_still_ends_as_stuck():
    """Review: the turn guard used to see only the copies up to the cap, so
    the copies after them ran again and the run burned every turn. The
    same-point count (SAME_POINT_LIMIT) carries over the turn boundary, so
    the third reply is cut earlier than the per-reply cap would."""
    brain, provider, backend, _ = _live(["click 746 519\n" * 115], max_turns=6)
    _each_action_takes(brain, 0.15)
    result = asyncio.run(brain.run("add the title"))
    assert result.status == "stuck" and result.turns == 3, result
    assert 2 * SAME_LINE_LIMIT <= _clicks(backend) <= SAME_POINT_LIMIT
    assert len(provider.calls) == 3


def test_a_held_key_is_let_go_when_the_cap_stops_the_reply():
    brain, _, backend, _ = _live(["hold shift\n" + "click 746 519\n" * 20], max_turns=1)
    _each_action_takes(brain, 0.15)
    asyncio.run(brain.run("select the rows"))
    assert _clicks(backend) == SAME_LINE_LIMIT
    assert not brain.gate.held_keys()


def test_a_scroll_that_moves_nothing_is_capped_too():
    brain, _, backend, _ = _live(["scroll 640 400 0 120\n" * 30], max_turns=1)
    _each_action_takes(brain, 0.15)
    result = asyncio.run(brain.run("scroll to the end"))
    assert sum(e.kind == "scroll" for e in backend.posted) == SAME_LINE_LIMIT, result


def test_a_screen_changing_click_repeated_74_times_stops_at_the_hard_limit():
    """Run 20261230-170955: a reply wrote click 295 518 74 times in a row at
    a Calculator keypad, each click changing the screen; the quiet-screen
    rule never fired and 44 clicks ran before Esc. The hard limit stops the
    rest of the reply even while the screen keeps changing."""
    reply = "click 746 519\n" * 74 + "press return\n"
    brain, provider, backend, _ = _live([reply, "click 100 200\n"], max_turns=2)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("type 100+300 in Calculator"))
    assert _clicks(backend) == SAME_LINE_HARD_LIMIT + 1, result  # + the next turn's click
    assert _key_downs(backend) == 0  # the Return planned after the burst did not run
    assert sum(1 for t in result.timings if t.extra.get("repeat_skipped")) == 1
    told = provider.calls[1]["messages"][1].content
    assert "wrote click 746 519 again and again" in told
    assert f"ran {SAME_LINE_HARD_LIMIT} times in a row in one reply" in told
    assert "the next copy and the rest of that reply were skipped" in told


def test_six_copies_a_reply_at_one_point_stop_across_replies():
    """Run 20261231-123404: a calculator keypad click (110 500) went six
    times at the end of five replies in a row, each click changing the
    display, so the per-reply limits never fired. The same-point count does,
    on the reply that passes SAME_POINT_LIMIT."""
    reply = "click 110 500\n" * 6
    brain, provider, backend, _ = _live([reply] * 6, max_turns=6)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("add 100 and 300 in Calculator"))
    assert _clicks(backend) == SAME_POINT_LIMIT, result
    assert result.status == "max_turns", result  # every click changed the screen: no repeat streak
    told = provider.calls[-1]["messages"][1].content
    assert "The same point was clicked again and again" in told
    assert f"{SAME_POINT_LIMIT} times over the last replies" in told


def test_a_click_one_pixel_away_is_the_same_point():
    """The model that jitters the coordinate is still on one keypad key."""
    reply = "click 110 500\nclick 111 500\n" * 4
    brain, _, backend, _ = _live([reply] * 6, max_turns=6)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("add 100 and 300 in Calculator"))
    assert _clicks(backend) == SAME_POINT_LIMIT, result


def test_the_point_buckets_round_so_a_jitter_stays_one_point():
    """Bands are rounded, not floored: 110, 111 and 112 are one bucket, where
    floor() split 111 from 112 (a one-pixel jitter that broke the count)."""
    from freefall.brain.loop import SAME_POINT_GRID
    from freefall.commands import Command

    brain, _, _, _ = _live(["noop\n"], max_turns=1)
    keys = {
        brain._pointer_point_key(Command("click", {"x": x, "y": 500}, f"click {x} 500"))
        for x in (110, 111, 112)
    }
    assert len(keys) == 1, keys
    # Two buckets apart is not the same point.
    far = Command("click", {"x": 110 + 2 * SAME_POINT_GRID, "y": 500}, "x")
    assert brain._pointer_point_key(far) not in keys


def test_a_drag_is_its_start_point_and_joins_a_click_there():
    """`drag` names `x1 y1 x2 y2`, not `x y`: the point guard read nothing for
    it, so a model dragging from one spot every turn was never caught. A drag
    started at the point a click is stuck on is the same point."""
    reply = "drag 110 500 200 600\nclick 111 500\n" * 3
    brain, _, backend, _ = _live([reply] * 6, max_turns=6)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("drag the icon to the folder"))
    dragged = len([e for e in backend.posted if e.kind == "drag"])
    clicked = _clicks(backend)
    # The drags before the cap plus the clicks before it are SAME_POINT_LIMIT
    # pointer actions at one point, and the rest were skipped.
    assert dragged + clicked == SAME_POINT_LIMIT, (dragged, clicked, result)


def test_the_button_does_not_split_the_point():
    """A left click, a right click and a double at one point are one point
    hammered: the key leaves the button and the verb out."""
    from freefall.commands import Command

    brain, _, _, _ = _live(["noop\n"], max_turns=1)
    keys = {
        brain._pointer_point_key(Command("click", {"x": 110, "y": 500}, "click 110 500")),
        brain._pointer_point_key(Command("click", {"x": 110, "y": 500, "button": "right"}, "r")),
        brain._pointer_point_key(Command("double", {"x": 112, "y": 500}, "double 112 500")),
        brain._pointer_point_key(Command("drag", {"x1": 111, "y1": 500, "x2": 900, "y2": 700}, "drag")),
    }
    assert keys == {"14 62"}, keys


def test_a_key_between_the_copies_does_not_clear_the_point():
    """click, press esc, click is the same stuck point, not progress."""
    reply = "click 110 500\npress esc\n" * 3
    brain, _, backend, _ = _live([reply] * 8, max_turns=8)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("add 100 and 300 in Calculator"))
    assert _clicks(backend) == SAME_POINT_LIMIT, result


def test_a_scroll_at_one_point_is_never_the_stuck_point():
    """Reading a long page scrolls at the same point many times: that is
    progress, and every scroll moves the screen."""
    brain, _, _, _ = _live(["scroll 640 400 0 120\n"] * 4, max_turns=8)
    _each_action_takes(brain, 0.15, screen_moves=True)
    result = asyncio.run(brain.run("read the page to the end"))
    assert not [t for t in result.timings if t.extra.get("repeat_skipped")]
