"""Windows low-level input hooks: parsing logic + hook install/stop smoke test.

No user input is synthesized; the hook is installed and immediately removed.
"""

from __future__ import annotations

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


def test_keyboard_event_filtering():
    from freefall._win32 import OUR_TAG
    from freefall.act.interrupt_win import WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, KBDLLHOOKSTRUCT, key_event

    info = KBDLLHOOKSTRUCT(0x1B, 1, 0, 0, 0)
    assert key_event(WM_KEYDOWN, info) == ("key_down", 0x1B, False)
    assert key_event(WM_SYSKEYDOWN, info) == ("key_down", 0x1B, False)
    assert key_event(WM_KEYUP, info) is None
    info.dwExtraInfo = OUR_TAG
    assert key_event(WM_KEYDOWN, info) == ("key_down", 0x1B, True)


def test_mouse_event_filtering():
    from ctypes import wintypes

    from freefall._win32 import OUR_TAG
    from freefall.act import interrupt_win as I

    info = I.MSLLHOOKSTRUCT(wintypes.POINT(10, 20), 0, 0, 0, 0)
    assert I.mouse_event(I.WM_MOUSEMOVE, info) == ("mouse_move", False)
    assert I.mouse_event(I.WM_LBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_RBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_MBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_XBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_MOUSEWHEEL, info) == ("scroll", False)
    assert I.mouse_event(I.WM_MOUSEHWHEEL, info) == ("scroll", False)
    assert I.mouse_event(0x0202, info) is None  # button up: not part of the tap
    info.dwExtraInfo = OUR_TAG
    assert I.mouse_event(I.WM_MOUSEMOVE, info) == ("mouse_move", True)


def test_esc_keycode_is_windows_vk_escape():
    from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
    from freefall.safety.killswitch import KillSwitch

    assert ESC_KEYCODE == 0x1B
    ks = KillSwitch()
    mon = UserInputMonitor(ks)
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=0.0)
    assert not ks.stopped
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=0.5)
    assert ks.stopped


def test_an_event_keeps_the_time_it_happened():
    """The hook hands a batch over late (770 moves in one burst, run
    20270101-144616); each event carries its own tick, anchored on the tick
    and the monotonic clock read now, so a move made 0.77 s before the
    callback is stamped 0.77 s earlier."""
    from freefall.act.interrupt_win import event_time

    assert event_time(49_230, now=100.0, tick_now=50_000) == pytest.approx(99.23)


def test_a_zeroed_or_ancient_tick_is_the_time_now():
    from freefall.act.interrupt_win import event_time

    assert event_time(0, now=100.0, tick_now=5_000_000) == 100.0  # 83 min back
    assert event_time(50_000, now=100.0, tick_now=50_000) == 100.0  # now


def test_a_tick_that_wrapped_still_reads_as_just_before_now():
    """The 32-bit tick wraps every 49.7 days: 0.8 s before a wrapped 500 is
    2**32 - 300, not 49 days ago."""
    from freefall.act.interrupt_win import TICK_WRAP_MS, event_time

    assert event_time(TICK_WRAP_MS - 300, now=100.0, tick_now=500) == pytest.approx(99.2)


def test_a_tick_from_the_future_is_the_time_now():
    from freefall.act.interrupt_win import event_time

    assert event_time(60_000, now=100.0, tick_now=50_000) == 100.0


def test_hooks_install_and_stop_cleanly():
    from freefall.act.interrupt import UserInputMonitor
    from freefall.safety.killswitch import KillSwitch

    mon = UserInputMonitor(KillSwitch()).start()
    try:
        assert mon.error is None
    finally:
        mon.stop()
    assert not mon._thread.is_alive()
