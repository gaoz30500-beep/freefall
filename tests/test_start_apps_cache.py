"""Windows live: the Start-apps table is read once and kept on disk.

Get-StartApps is a PowerShell launch and took 5.1 s on one machine (211
rows). It was read inside the turn that needed a Start name — the turn that
`open` found no window in — so the run stalled there. The table is now kept
under LOCALAPPDATA for START_APPS_CACHE_S and the runner loads it in the
background at start. Offline: the PowerShell call is faked.
"""

import json
import time
from types import SimpleNamespace

import pytest

from freefall.act import focus

ROWS = [{"Name": "计算器", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"}]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """`start_apps` on a fake Windows with the cache in a temp directory; the
    PowerShell call is counted, not run."""
    path = tmp_path / "start-apps.json"
    monkeypatch.setattr(focus, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(focus, "start_apps_cache_path", lambda: path)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps(ROWS).encode("utf-8"))

    monkeypatch.setattr(focus.subprocess, "run", run)
    focus.start_apps.cache_clear()
    yield path, calls
    focus.start_apps.cache_clear()


def test_the_table_is_read_once_and_then_kept_on_disk(cache):
    path, calls = cache
    assert focus.start_apps() == (("计算器", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),)
    assert len(calls) == 1 and path.exists()
    focus.start_apps.cache_clear()  # a new run, same machine
    assert focus.start_apps()  == (("计算器", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),)
    assert len(calls) == 1  # read from the file: no second PowerShell launch


def test_an_old_table_is_read_again(cache, monkeypatch):
    path, calls = cache
    path.write_text(
        json.dumps({"t": time.time() - focus.START_APPS_CACHE_S - 60, "rows": [["旧", "Old.App"]]}),
        encoding="utf-8",
    )
    assert focus.start_apps()[0][0] == "计算器"
    assert len(calls) == 1  # the stale file was not used


def test_a_broken_file_is_read_again(cache):
    path, calls = cache
    path.write_text("{not json", encoding="utf-8")
    assert focus.start_apps()[0][0] == "计算器"
    assert len(calls) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["rows"][0][0] == "计算器"


def test_off_windows_there_is_no_table(cache, monkeypatch):
    _, calls = cache
    monkeypatch.setattr(focus, "sys", SimpleNamespace(platform="darwin"))
    focus.start_apps.cache_clear()
    assert focus.start_apps() == ()
    assert calls == []


def test_two_loads_at_once_launch_powershell_once(cache, monkeypatch):
    """The runner loads the table in the background while the first turn may
    need a name: functools.cache does not merge concurrent first calls, so
    without the lock both would launch PowerShell and both write the file."""
    from concurrent.futures import ThreadPoolExecutor

    path, calls = cache
    slow = focus.subprocess.run

    def run(argv, **kwargs):
        time.sleep(0.3)  # a cold Get-StartApps
        return slow(argv, **kwargs)

    monkeypatch.setattr(focus.subprocess, "run", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        both = list(pool.map(lambda _: focus.start_apps(), range(2)))
    assert both[0] == both[1] and both[0]
    assert len(calls) == 1
    assert not path.with_name(path.name + ".tmp").exists()  # moved into place


def test_a_stamp_in_the_future_is_not_trusted(cache):
    path, calls = cache
    path.write_text(
        json.dumps({"t": time.time() + 3600, "rows": [["旧", "Old.App"]]}), encoding="utf-8"
    )
    assert focus.start_apps()[0][0] == "计算器"
    assert len(calls) == 1  # a clock that went back cannot pin the file forever
