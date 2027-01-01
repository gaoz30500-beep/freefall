"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .keys import KEY_CODES
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}
# A link or a draft names a resource, not an app to bring to the front.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:(//)?")
# A folder or a document names a resource too: `open "Downloads"` is not an
# app, and must not become a Start-menu search that types the word into
# whatever window has focus. `.exe` is not here: `open "calc.exe"` is an app.
_DOC_SUFFIX = re.compile(
    r"\.(txt|md|rtf|pdf|docx?|xlsx?|pptx?|csv|json|log|ini|ya?ml|png|jpe?g|gif|bmp|webp|svg|"
    r"html?|url|chm|lnk|zip|7z|rar|tar|gz|mp3|mp4|avi|mkv|wav)$",
    re.IGNORECASE,
)
# The folder names users and plans use for the known folders. On a localized
# Windows the folder on disk keeps its English name (下载 is displayed for
# `Downloads`), so neither exists() nor Path.home()/name sees the word the
# task wrote: `open "下载"` became a Start search.
_KNOWN_FOLDERS = frozenset(
    {
        # English / the names on disk
        "downloads",
        "desktop",
        "documents",
        "pictures",
        "videos",
        "music",
        "favorites",
        "public",
        "onedrive",
        "my documents",
        "my pictures",
        "my music",
        "my videos",
        # Simplified Chinese (Explorer's display names)
        "下载",
        "桌面",
        "文档",
        "图片",
        "视频",
        "音乐",
        "收藏夹",
        "我的文档",
        "我的图片",
        "我的视频",
        "我的音乐",
        "最近使用",
        "此电脑",
        "网上邻居",
    }
)


def looks_like_path(text: str) -> bool:
    """Is `open`'s text a folder or a file rather than an app to bring
    forward? A link (`https:`, `mailto:`) is not: that is the scheme branch's
    business. A separator, a `.`/`~` start, a document suffix, a known folder
    name (Downloads, Desktop, 下载), or a name that exists in the run's
    directory or in the user's home says yes. A bare app name (`msedge.exe`,
    `Microsoft Edge`) says no — unless a folder of that name happens to sit in
    the run's directory, which is accepted: a plan naming `notes` is far more
    likely to mean a folder than an app, and Start is not typed into for it."""
    t = (text or "").strip().strip('"')
    if not t or _SCHEME.match(t):
        return False
    if "\\" in t or "/" in t:
        return True
    if t.startswith((".", "~")):
        return True
    if _DOC_SUFFIX.search(t):
        return True
    if t.lower() in _KNOWN_FOLDERS:
        return True
    try:
        if os.path.exists(t):
            return True
        return (Path.home() / t).exists()
    except (OSError, ValueError):
        return False


def type_refusal(n: int, limit: int) -> str | None:
    """Why a type line of `n` characters is refused where one line types at
    most `limit`, else None."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    # The input went out but its effect could not be confirmed or ruled out
    # (a remote client's ack with observed.confirm "unconfirmed"): neither ok
    # nor failed, so the planner checks the screen instead of repeating it.
    unconfirmed: bool = False
    # True with `error`: the line had nothing to act on (no window of the app
    # is running), so nothing ran and nothing may have run. The brain skips
    # the rest of the turn but does not stop the run, and offers the Start
    # menu for an app.
    soft_error: bool = False
    # True with `error`: the line could not be tried at all and there is
    # nothing to offer instead (a folder or a file named to `open`, which this
    # computer opens apps by executable name). Like `soft_error` the brain
    # skips the rest of the turn and does not stop the run, but no Start
    # search is made: typing a folder's name into Start searches the web.
    skip_turn: bool = False
    opened_app: str | None = None
    # A remote client's AX read-back for the line (its ack's "observed"):
    # untrusted app text, read only by the safety gate and the brain.
    observed: dict | None = None
    # What an `open` opened, as the client reports it: app | folder | url | draft.
    opened_kind: str | None = None
    # How a remote client acted (its observed.via: pid-events, ax-press, ...).
    via: str | None = None
    # A type line the client sent but could not read back to show the text
    # arrived (observed.verified false): its observed.unverified code. Never
    # proof that the text is there (public #3454).
    unverified: str | None = None
    # The text the agent's own copy chord put on the clipboard, as the client
    # reported it (capped at MAX_COPIED_CHARS). Kept out of `observed`, which
    # test traces log; read only by the written done check (done_proof).
    copied_text: str | None = None
    # A remote client's refusal: its observed.detail, at most 200 characters
    # (untrusted text, read only by the brain to tell refusals apart).
    refusal_detail: str | None = None


MAX_COPIED_CHARS = 500


def take_copied_text(verb: str, observed: Any) -> str | None:
    """Takes the copied clipboard text out of a client's observed fields
    (it is never kept there: test traces log them) and returns it, capped at
    MAX_COPIED_CHARS, for a press line; anything else gives None."""
    copied = observed.pop("copied_text", None) if isinstance(observed, dict) else None
    if verb != "press" or not isinstance(copied, str) or not copied.strip():
        return None
    return copied[:MAX_COPIED_CHARS]


class Executor:
    def __init__(self, backend, clock: SessionClock, killswitch: KillSwitch | None = None, live: bool = False):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.user_event_count: Callable[[], int] | None = None
        # Windows live: `open "msedge.exe"` brings a running app to the front.
        # Set by the runner when the front app can find windows by executable
        # (act/focus.WindowsFrontApp.open_named); None everywhere else, where
        # `open` still needs the Freefall app client.
        self.open_app_named: Callable[[str], object] | None = None
        # Windows live: the words the Start menu finds an app by, from its exe
        # name or display name (act/focus.start_app_search: "calc.exe" ->
        # 计算器, public #3172). None: the exe name is typed as it is.
        self.start_app_search: Callable[[str], str | None] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None
        self.release_errors: list[str] = []

    async def _open_live(self, cmd: Command, res: ExecResult) -> ExecResult:
        """`open` without the app client. An app is brought to the front by
        its executable name when the front app can find it (Windows); a URL or
        a draft is still the app client's to open, and so is an app no window
        of is running: nothing is guessed and nothing is typed. A path (a
        folder, a document) is neither an app nor a Start-menu search: it is
        answered here and nothing is typed."""
        text = str(cmd.args.get("text", "")).strip()
        if looks_like_path(text):
            res.error = (
                f'open "{text}" is a folder or a file, not an app: nothing was opened and nothing was typed. '
                "This computer opens apps by their executable name; for a folder or a file, say so and let "
                "the user open it."
            )
            # Not a refusal: nothing was sent anywhere. The rest of the turn is
            # skipped and the run goes on (a failed `open` would stop it), and
            # no Start search is made for a folder's name.
            res.skip_turn = True
            return res
        if _SCHEME.match(text) or self.open_app_named is None:
            res.error = "open needs the Freefall app client"
            return res
        win = await asyncio.to_thread(self.open_app_named, text)
        if win is None:
            res.error = (
                f'open "{text}": no window of that app is running, so nothing was brought to the front '
                "and nothing was typed. Start it the way this computer starts apps (press win, type its "
                "name, press return), then open it again."
            )
            res.soft_error = True  # nothing ran, and the model can start the app another way
            return res
        res.posted_t = self.clock.now()
        res.opened_app = text
        res.opened_kind = "app"
        return res

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            # Only a client that sent the element table can act on its ids.
            res.error = "element commands need a client with an element table"
            return res
        if cmd.verb == "open" and self.live:
            return await self._open_live(cmd, res)
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the Freefall app client"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "type" and limit is not None:
            # A backend that types one character at a time (Windows, public
            # #1260) takes at most `limit` per line, as the Windows client.
            # The brain refuses such a line first (Brain.refuses) and goes on;
            # this is the backstop for any other caller.
            res.error = type_refusal(len(cmd.args.get("text", "")), limit)
            if res.error:
                return res
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        if sys.platform == "win32" and res.command.verb in {"press", "hold"} and not self.killswitch.stopped:
            # Check the whole shortcut first. Pressing and releasing Win alone can open Start.
            from .windows import virtual_key

            # A key Windows cannot press fails the line like a stop does: nothing
            # posted, and the run stops with the reason instead of an error.
            try:
                for ev in res.events:
                    if ev.kind == "key_down":
                        virtual_key(ev.key)
            except ValueError as exc:
                res.error = str(exc)
                return

        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is.

        Only events that post without error are returned and cleared from
        `self.held`; failures are recorded in `self.release_errors` while
        still attempting the remaining held inputs."""
        self.release_errors = []
        # A key name with no key code has nothing to let go of (public #2582):
        # forget it, so a retry is not stuck on it.
        self.held.keys = [k for k in self.held.keys if k in KEY_CODES]
        back = self.pressed_at if self.held.button else None
        evs = release_all(deepcopy(self.held))
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
        posted: list[OSEvent] = []
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception as exc:
                self.release_errors.append(f"{ev.describe()}: {exc}")
                continue
            posted.append(ev)
            if ev.kind == "mouse_drag" and back is not None:
                self.pointer = back
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
        return posted
