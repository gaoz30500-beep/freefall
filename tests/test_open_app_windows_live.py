"""Public #3172: a Windows live run can bring a running app's window forward
with `open "msedge.exe"`, instead of needing the Freefall app client.

The app the task needs is often behind the terminal or minimized. A taskbar
click is refused (it lands on no app window) and the Start menu closes when
the user clicks the terminal to answer, so neither reaches the app; `open`
does, and nothing is typed into a window that was not checked.
"""

import asyncio

import pytest

from freefall.act.executor import Executor
from freefall.act.focus import _exe_key
from freefall.act.quartz import DryRunBackend
from freefall.brain.prompt import system_prompt
from freefall.clock import SessionClock
from freefall.commands import parse_line


def run(cmd, opener):
    executor = Executor(DryRunBackend(), SessionClock(), live=True)
    executor.open_app_named = opener
    return asyncio.run(executor.execute(parse_line(cmd), None))


def test_open_brings_a_running_app_forward():
    seen = []

    def opener(name):
        seen.append(name)
        return (66064, 4020)  # (window, pid) of the window it brought forward

    res = run('open "msedge.exe"', opener)
    assert seen == ["msedge.exe"]
    assert res.error is None
    assert res.opened_app == "msedge.exe"
    assert res.opened_kind == "app"
    assert res.posted_t is not None


def test_open_of_an_app_with_no_window_teaches_and_types_nothing():
    res = run('open "msedge.exe"', lambda name: None)
    assert res.opened_app is None
    assert res.opened_kind is None
    assert "no window of that app is running" in res.error
    assert "nothing was typed" in res.error
    # Nothing ran, so nothing may have run: the brain skips the rest of the
    # turn and goes on instead of ending the whole task after one line.
    assert res.soft_error is True
    assert res.events == []


@pytest.mark.parametrize("cmd", ['open "msedge.exe"', 'open "Microsoft Edge"', 'open "calc"'])
def test_an_app_name_is_not_mistaken_for_a_folder_or_a_file(cmd):
    seen = []
    res = run(cmd, lambda name: seen.append(name) or (66064, 4020))
    assert res.error is None and res.opened_app is not None
    assert seen == [parse_line(cmd).args["text"]]


@pytest.mark.parametrize(
    "name", ["下载", "桌面", "文档", "图片", "Downloads", "Desktop"]
)
def test_a_localized_folder_name_is_a_folder_not_an_app(name):
    """Explorer shows `下载` for the folder named Downloads on disk, so
    exists() and Path.home()/name see neither the word a plan writes nor a
    directory: `open "下载"` used to become a Start search (and a web page)."""
    from freefall.act.executor import looks_like_path

    assert looks_like_path(name) is True
    assert looks_like_path("msedge.exe") is False
    assert looks_like_path("Microsoft Edge") is False


@pytest.mark.parametrize("cmd", ['open "https://example.com"', 'open "mailto:user@example.com"'])
def test_a_link_still_needs_the_app_client(cmd):
    # A link names a resource, not an app window: opening it is the client's.
    res = run(cmd, lambda name: (66064, 4020))
    assert res.error == "open needs the Freefall app client"
    assert res.soft_error is False


@pytest.mark.parametrize(
    "cmd",
    [
        'open "Downloads"',
        'open "Desktop"',
        'open "2027 plan.txt"',
        'open "./build"',
        'open "~"',
        'open "report.pdf"',
        'open "build\\\\out"',
    ],
)
def test_a_folder_or_a_file_is_not_an_app_and_is_never_typed(cmd):
    """A path is neither an app window nor a Start-menu name: answering it
    here keeps `open "Downloads"` from becoming a Start search that types
    "Downloads" into whatever window has focus (and from there, into the
    not-a-running-app path that starts something)."""
    seen = []
    res = run(cmd, lambda name: seen.append(name) or None)
    assert "is a folder or a file, not an app" in res.error
    assert res.soft_error is False  # not the no-window answer: nothing is started
    assert seen == []  # the app lookup was never asked
    assert res.events == []


def test_without_the_windows_lookup_open_keeps_needing_the_app_client():
    res = run('open "msedge.exe"', None)
    assert res.error == "open needs the Freefall app client"


def test_dry_run_opens_nothing():
    executor = Executor(DryRunBackend(), SessionClock(), live=False)
    executor.open_app_named = lambda name: (66064, 4020)
    res = asyncio.run(executor.execute(parse_line('open "msedge.exe"'), None))
    assert res.error is None and res.opened_app is None and res.events == []


@pytest.mark.parametrize(
    "typed, key",
    [
        ("msedge", "msedge"),
        ("msedge.exe", "msedge"),
        ("MSEDGE.EXE", "msedge"),
        ("  Microsoft Edge ", "microsoft edge"),
        ("", ""),
    ],
)
def test_the_app_name_is_compared_as_the_prompt_writes_it(typed, key):
    assert _exe_key(typed) == key


def test_a_start_app_is_matched_by_exe_name_or_display_name(monkeypatch):
    from freefall.act import focus

    apps = (
        ("Microsoft Edge", "MSEdge"),
        ("Google Chrome", "Chrome"),
        ("计算器", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
        ("Notepad", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"),
    )
    assert focus.match_start_app("calc.exe", apps) == "计算器"
    assert focus.match_start_app("CalculatorApp.exe", apps) == "计算器"
    assert focus.match_start_app("chrome.exe", apps) == "Google Chrome"
    assert focus.match_start_app("MSEDGE.EXE", apps) == "Microsoft Edge"
    assert focus.match_start_app("Notepad", apps) == "Notepad"
    assert focus.match_start_app("nonexistent.exe", apps) is None
    assert focus.match_start_app("", apps) is None
    # The Start-apps lookup is injected on Windows live; without it (or when
    # it finds nothing) the exe stem is typed as before.
    monkeypatch.setattr(focus, "start_apps", lambda: ())
    assert focus.start_app_search("calc.exe") is None


# The Start list of one real machine (2027-01-01), cut to the rows that make
# the point: document shortcuts, and AppIDs that carry another app's word.
REAL_ROWS = (
    ("7-Zip File Manager", "E:\\7-ZIP\\7zFM.exe"),
    ("Git Release Notes", "E:\\Git\\ReleaseNotes.html"),
    ("Documentation for UWP Apps", "E:\\Windows Kits\\10\\Shortcuts\\UWPAppsDocumentation.url"),
    ("FAQ", "https://github.com/tesseract-ocr/tesseract/wiki/FAQ"),
    ("便笺", "Microsoft.MicrosoftStickyNotes_8wekyb3d8bbwe!App"),
    ("Onenote", "Microsoft.Office.ONENOTE.EXE.15"),
    ("Access", "Microsoft.Office.MSACCESS.EXE.15"),
    ("AdsPower Browser", "com.adspower.global"),
    ("参考文档", "http://docs.oracle.com/javase/22/index.html"),
)


@pytest.mark.parametrize(
    "query",
    ["browser.exe", "note.exe", "office.exe", "app.exe", "music.exe", "player.exe"],
)
def test_a_generic_word_or_two_candidates_start_nothing(query):
    """Starting the wrong app is worse than keeping the exe name the model
    wrote: `browser.exe` matched AdsPower Browser (the only Start name with
    "browser"), `note.exe` matched Git Release Notes, `office.exe` matched
    Access — all with no second candidate to warn anyone."""
    from freefall.act import focus

    assert focus.match_start_app(query, REAL_ROWS) is None


@pytest.mark.parametrize("query", ["7zFM.exe", "7-Zip File Manager", "onenote.exe", "msaccess.exe"])
def test_a_real_app_still_matches_by_exe_name(query):
    from freefall.act import focus

    assert focus.match_start_app(query, REAL_ROWS) is not None


@pytest.mark.parametrize("query", ["Mail", "mail.exe", "Chat", "chat.exe", "Player", "player.exe"])
def test_an_app_named_exactly_like_a_kind_of_app_is_still_found(query):
    """`mail`, `chat` and `player` are words for a kind of app, but Mail, Chat
    and Player are also apps: an exact Start Name or AppID wins over the
    generic-word refusal (it used to return None before looking at any row)."""
    from freefall.act import focus

    rows = [
        ("Mail", "Microsoft.WindowsMail_8wekyb3d8bbwe!App"),
        ("Chat", "Microsoft.WindowsChat_8wekyb3d8bbwe!App"),
        ("Player", "Microsoft.ZuneMusic_8wekyb3d8bbwe!App"),
    ]
    assert focus.match_start_app(query, rows) == query.split(".")[0].capitalize()


def test_a_document_shortcut_is_never_the_start_name(monkeypatch):
    """`Git Release Notes`'s AppID is a .html file and `FAQ`'s is a URL: they
    are things to read, and the words they contain belong to no app. `notes`
    still finds 便笺 (Sticky Notes), the app whose AppID holds the word."""
    from freefall.act import focus

    assert focus.match_start_app("release", REAL_ROWS) is None
    assert focus.match_start_app("faq", REAL_ROWS) is None
    assert focus.match_start_app("notes", REAL_ROWS) == "便笺"
    assert focus.match_start_app("documentation", REAL_ROWS) is None


def test_the_windows_prompt_offers_open_and_warns_off_the_taskbar():
    for app_client in (False, True):
        prompt = system_prompt(platform="windows", app_client=app_client)
        assert 'open "<its exe name>"' in prompt
        # The example must not read as "always Edge": a browser that is
        # already open is that browser, not another one, when the task names
        # no browser (even if another is the system default); a browser the
        # task names by name is the one to use.
        assert "chrome.exe for Chrome" in prompt
        assert "When the task does not name the app" in prompt
        assert "even if another is the system default" in prompt
        assert "a browser already in the taskbar is that browser" in prompt
        assert "An app the task names by name is the one to use" in prompt
        assert "Do not click the taskbar for it" in prompt
        assert "do not press win and search yourself" in prompt
        # When the open app does not respond: F5 once, then a new tab; a
        # named app is never swapped for another one; an unnamed browser is
        # swapped at most once and only after a separate confirmation.
        assert "two consecutive actions leave the screen unchanged" in prompt
        assert "press F5 once" in prompt
        assert "ctrl+l" in prompt and "ctrl+t" in prompt
        assert "When the task names the app, never switch to another app" in prompt
        assert "Only when the task names no app" in prompt
        assert "at most once" in prompt
        assert "ask the user in a separate confirmation" in prompt
        assert 'type the expression directly (type "100+300")' in prompt


def test_the_macos_terminal_prompt_is_unchanged():
    # The terminal runner on macOS still has no open command (public #3172).
    prompt = system_prompt(platform="macos")
    assert "cmd+space opens Spotlight" in prompt
    assert 'open "<its exe name>"' not in prompt
