"""中断、時間切れ、シグナルの保留のテスト。CLI の終了状態は別プロセスで確かめる。"""

import io
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from repo_support import (
    ECHO_CONFIG,
    SCRIPT_CONFIG,
    is_running,
    leftovers,
    make_repo,
    start_cli,
    stored_results,
    wait_for,
)

from local_ci import cli, process, report, runner
from local_ci.security import Redactor

INT, TERM, HUP = signal.SIGINT, signal.SIGTERM, signal.SIGHUP


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("LOCAL_CI_HOME", str(path))
    return path


@pytest.fixture
def raising_handlers() -> Iterator[dict[signal.Signals, process.SignalHandler]]:
    """終了系シグナルで KeyboardInterrupt を出すハンドラを入れ、終わったら元に戻す。"""
    original = {item: signal.getsignal(item) for item in process.TERMINATION_SIGNALS}

    def handler(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    installed: dict[signal.Signals, process.SignalHandler] = {}
    for item in original:
        signal.signal(item, handler)
        installed[item] = handler
    yield installed
    for item, previous in original.items():
        signal.signal(item, previous)


def _sleeper(marker: Path, seconds: float = 30) -> str:
    return (
        "import os, time\n"
        f"open({str(marker)!r}, 'w').write(str(os.getpid()))\n"
        f"time.sleep({seconds})\n"
    )


def _after(started: Path, finished: Path, seconds: float = 0.6) -> str:
    return (
        "import time\n"
        f"open({str(started)!r}, 'w').write('1')\n"
        f"time.sleep({seconds})\n"
        f"open({str(finished)!r}, 'w').write('1')\n"
    )


AFTER_CONFIG = "after:\n  - name: stop\n    run: python3 after.py\n"


@pytest.mark.parametrize("number", [INT, TERM, HUP])
def test_signal_stops_job_and_cleans_up(number: signal.Signals, home: Path, tmp_path: Path) -> None:
    files = {
        "ci.py": _sleeper(tmp_path / "pid"),
        "after.py": _after(tmp_path / "in", tmp_path / "out", 0),
    }
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG + AFTER_CONFIG, files)
    child = start_cli("run", str(repo), "--quiet")
    job = int(wait_for(tmp_path / "pid"))
    child.send_signal(number)
    child.communicate(timeout=20)
    assert child.returncode == -number
    assert leftovers(home, repo) == (0, 0)
    assert stored_results(home, "repo")[0]["status"] == "interrupted"
    assert (tmp_path / "out").exists()
    assert not is_running(job)


def test_ignored_hangup_stays_ignored(home: Path, tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "repo", SCRIPT_CONFIG, {"ci.py": _sleeper(tmp_path / "pid", seconds=0.8)}
    )
    child = start_cli("run", str(repo), "--quiet", hangup="SIG_IGN")
    wait_for(tmp_path / "pid")
    child.send_signal(HUP)
    child.communicate(timeout=20)
    assert child.returncode == 0


@pytest.mark.parametrize(
    ("first", "during_after", "expected", "after_finishes"),
    [
        (INT, [TERM], -INT, True),
        (TERM, [TERM, HUP], -TERM, True),
        (INT, [INT], -INT, False),
        (TERM, [INT], -TERM, False),
    ],
)
def test_first_signal_decides_exit_status(
    first: signal.Signals,
    during_after: list[signal.Signals],
    expected: int,
    after_finishes: bool,
    home: Path,
    tmp_path: Path,
) -> None:
    seconds = 0.8 if after_finishes else 30
    files = {
        "ci.py": _sleeper(tmp_path / "pid"),
        "after.py": _after(tmp_path / "in", tmp_path / "out", seconds),
    }
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG + AFTER_CONFIG, files)
    child = start_cli("run", str(repo), "--quiet")
    wait_for(tmp_path / "pid")
    child.send_signal(first)
    wait_for(tmp_path / "in")
    for number in during_after:
        child.send_signal(number)
        time.sleep(0.05)
    child.communicate(timeout=20)
    assert child.returncode == expected
    assert leftovers(home, repo) == (0, 0)
    assert stored_results(home, "repo")[0]["status"] == "interrupted"
    assert (tmp_path / "out").exists() is after_finishes


def test_interrupt_after_jobs_finished_keeps_result(home: Path, tmp_path: Path) -> None:
    files = {"after.py": _after(tmp_path / "in", tmp_path / "out")}
    repo = make_repo(tmp_path / "repo", ECHO_CONFIG + AFTER_CONFIG, files)
    child = start_cli("run", str(repo), "--quiet")
    wait_for(tmp_path / "in")
    child.send_signal(TERM)
    child.communicate(timeout=20)
    assert child.returncode == -TERM
    stored = stored_results(home, "repo")[0]
    assert stored["status"] == "success"
    assert [hook["status"] for hook in stored["hooks"]] == ["success"]
    assert (tmp_path / "out").exists()
    assert leftovers(home, repo) == (0, 0)


def test_output_is_flushed_before_signal_exit(home: Path) -> None:
    setup = (
        "import os\nfrom local_ci import cli\n"
        "def command(args):\n"
        "    print('buffered')\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return 0\n"
        "cli._logs_command = command\n"
    )
    child = start_cli("logs", "x", setup=setup)
    output, _ = child.communicate(timeout=20)
    assert (child.returncode, output) == (-TERM, "buffered\n")


@pytest.mark.parametrize("numbers", [[INT], [TERM], [INT, TERM]])
def test_run_all_interrupt_stops_running_and_pending(
    numbers: list[signal.Signals], home: Path, tmp_path: Path
) -> None:
    script = "import os, time\nopen({!r} + str(os.getpid()), 'w').write('1')\ntime.sleep(30)\n"
    for index in range(4):
        files = {"ci.py": script.format(str(tmp_path / "pid-"))}
        make_repo(tmp_path / "root" / f"r{index}", SCRIPT_CONFIG, files)
    summary = home / "summary" / "latest.json"
    summary.parent.mkdir(parents=True)
    summary.write_text("以前の集計", encoding="utf-8")
    child = start_cli("run-all", "--root", str(tmp_path / "root"), "--jobs", "2", "--quiet")
    deadline = time.monotonic() + 15
    while len(list(tmp_path.glob("pid-*"))) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    started = time.monotonic()
    for number in numbers:
        child.send_signal(number)
        time.sleep(0.05)
    child.communicate(timeout=20)
    assert child.returncode == -numbers[0]
    assert time.monotonic() - started < 10
    assert len(list((home / "runs").iterdir())) == 2
    assert not list((home / "worktrees").iterdir())
    assert summary.read_text(encoding="utf-8") == "以前の集計"
    for path in tmp_path.glob("pid-*"):
        assert not is_running(int(path.name.removeprefix("pid-")))


def test_cancel_event_stops_run_in_worker_thread(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG, {"ci.py": _sleeper(tmp_path / "pid")})
    cancel = threading.Event()
    caught: list[BaseException] = []

    def work() -> None:
        try:
            runner.run(repo, quiet=True, cancel=cancel)
        except BaseException as error:
            caught.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    wait_for(tmp_path / "pid")
    cancel.set()
    thread.join(15)
    assert [type(error) for error in caught] == [KeyboardInterrupt]
    assert stored_results(home, "repo")[0]["status"] == "interrupted"
    assert leftovers(home, repo) == (0, 0)
    with pytest.raises(KeyboardInterrupt):
        runner.run(repo, quiet=True, cancel=cancel)
    assert len(stored_results(home, "repo")) == 1


def _timeout_job(home: Path, tmp_path: Path, script: str) -> dict[str, object]:
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG + "    timeout: 1\n", {"ci.py": script})
    runner.run(repo, quiet=True)
    job: dict[str, object] = stored_results(home, "repo")[0]["jobs"][0]
    return job


def test_timeout_lets_job_handle_sigterm(home: Path, tmp_path: Path) -> None:
    script = (
        "import signal, sys, time\n"
        "def stop(*args):\n"
        f"    open({str(tmp_path / 'graceful')!r}, 'w').write('1')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "time.sleep(30)\n"
    )
    job = _timeout_job(home, tmp_path, script)
    assert (job["status"], job["exit_code"]) == ("timeout", 0)
    assert (tmp_path / "graceful").exists()


def test_timeout_kills_job_ignoring_sigterm(home: Path, tmp_path: Path) -> None:
    script = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)\n"
    job = _timeout_job(home, tmp_path, script)
    assert (job["status"], job["exit_code"]) == ("timeout", -signal.SIGKILL)


def test_timeout_applies_after_stdout_is_closed(home: Path, tmp_path: Path) -> None:
    script = "import os, time\nos.close(1)\nos.close(2)\ntime.sleep(5)\n"
    job = _timeout_job(home, tmp_path, script)
    assert job["status"] == "timeout"
    assert isinstance(job["duration"], float) and job["duration"] < 4


def test_timeout_stops_descendant_holding_output(home: Path, tmp_path: Path) -> None:
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(tmp_path / 'pid')!r}, 'w').write(str(child.pid))\n"
    )
    job = _timeout_job(home, tmp_path, script)
    assert job["status"] == "timeout"
    assert not is_running(int((tmp_path / "pid").read_text(encoding="utf-8")))


def test_reaped_process_is_not_signaled(monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    child.wait()
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda *args: calls.append(args))
    runner._kill_group(child)
    assert calls == []


def test_service_started_by_before_hook_survives_until_after(home: Path, tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    start = (
        "import subprocess, sys\n"
        "quiet = subprocess.DEVNULL\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
        " stdout=quiet, stderr=quiet)\n"
        f"open({str(pid)!r}, 'w').write(str(child.pid))\n"
    )
    check = f"import os\nos.kill(int(open({str(pid)!r}).read()), 0)\n"
    stop = f"import os\nos.kill(int(open({str(pid)!r}).read()), 9)\n"
    config = "before:\n  - name: start\n    run: python3 start.py\n" + SCRIPT_CONFIG + AFTER_CONFIG
    files = {"start.py": start, "ci.py": check, "after.py": stop}
    result = runner.run(make_repo(tmp_path / "repo", config, files), quiet=True)
    assert result["status"] == "success"
    assert [hook["status"] for hook in stored_results(home, "repo")[0]["hooks"]] == [
        "success",
        "success",
    ]


def test_long_line_is_complete_and_masked(home: Path, tmp_path: Path) -> None:
    script = "import sys\nsys.stdout.write('x' * (8 << 20) + ' ghp_' + 'abcdefgh1234')\n"
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG, {"ci.py": script})
    run_dir = Path(str(runner.run(repo, quiet=True)["run_dir"]))
    log = (run_dir / "test.log").read_text(encoding="utf-8")
    assert log.endswith("x ***") and log.count("x") >= 8 << 20


def test_partial_lines_are_joined_only_at_newline() -> None:
    pending: list[str] = []
    log = io.StringIO()
    redactor = Redactor({"X_TOKEN": "opaque-value"})
    for chunk in ("a opaq", "ue-", "value b"):
        assert runner._write_complete_lines(pending, chunk, log, redactor) == (False, False)
    assert log.getvalue() == ""
    runner._write_complete_lines(pending, "\nconfig.webServer\nrest", log, redactor)
    assert log.getvalue() == "a *** b\nconfig.webServer\n"
    assert pending == ["rest"]


@pytest.mark.parametrize("raised", [KeyboardInterrupt, OSError])
def test_report_failure_after_completion(
    raised: type[BaseException], home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """結果が決まった後の通知で中断しても、後始末を終えてから実際の結果を送る。"""
    repo = make_repo(tmp_path / "repo")
    sent: list[tuple[str, str, tuple[int, int]]] = []

    def status(_self: report.Reporter, name: str, state: str, _description: str) -> None:
        if name == "overall":
            sent.append((name, state, leftovers(home, repo)))
            if len(sent) == 2:
                raise raised

    monkeypatch.setattr(report.Reporter, "status", status)
    with pytest.raises(raised):
        runner.run(repo, quiet=True)
    expected = "success" if raised is KeyboardInterrupt else "error"
    assert sent[-1] == ("overall", expected, (0, 0))
    assert stored_results(home, "repo")[0]["status"] == "success"


def test_deferred_signal_is_delivered_once_after_block(
    raising_handlers: dict[signal.Signals, process.SignalHandler],
) -> None:
    steps = []
    with pytest.raises(KeyboardInterrupt):
        with process.defer_signals():
            signal.raise_signal(TERM)
            signal.raise_signal(INT)
            steps.append("完了")
    assert steps == ["完了"]
    assert {item: signal.getsignal(item) for item in raising_handlers} == raising_handlers


@pytest.mark.parametrize("arriving", [INT, TERM, HUP])
@pytest.mark.parametrize("after_restoring", [INT, TERM, HUP])
def test_signal_during_restoration_leaves_no_temporary_handler(
    arriving: signal.Signals,
    after_restoring: signal.Signals,
    raising_handlers: dict[signal.Signals, process.SignalHandler],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = signal.signal
    order: list[signal.Signals] = []

    def patched(item: signal.Signals, handler: process.SignalHandler) -> process.SignalHandler:
        result = original(item, handler)
        if handler is raising_handlers[item]:
            order.append(item)
            if item == after_restoring and order.count(item) == 1:
                signal.raise_signal(arriving)
        return result

    with pytest.raises(KeyboardInterrupt):
        with process.defer_signals():
            monkeypatch.setattr(signal, "signal", patched)
        # まだ保留中のシグナルが届いた場合は、ここで届け直される。
    monkeypatch.undo()
    assert order[-1] == INT
    assert {item: signal.getsignal(item) for item in raising_handlers} == raising_handlers


def test_defer_signals_keeps_ignored_handler_and_is_inert_in_threads(
    raising_handlers: dict[signal.Signals, process.SignalHandler],
) -> None:
    signal.signal(HUP, signal.SIG_IGN)
    with process.defer_signals():
        assert signal.getsignal(HUP) is signal.SIG_IGN
        assert signal.getsignal(TERM) is not raising_handlers[TERM]
    seen: list[object] = []

    def work() -> None:
        with process.defer_signals():
            seen.append(signal.getsignal(TERM))

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert seen == [raising_handlers[TERM]]


def test_run_shielded_finishes_action_before_interrupt(
    raising_handlers: dict[signal.Signals, process.SignalHandler],
) -> None:
    steps: list[str] = []

    def action() -> None:
        os.kill(os.getpid(), TERM)
        time.sleep(0.01)
        steps.append("完了")

    with pytest.raises(KeyboardInterrupt):
        process.run_shielded(action)
    assert steps == ["完了"]

    def failing() -> None:
        signal.raise_signal(TERM)
        steps.append("失敗")
        raise OSError("disk full")

    with pytest.raises(KeyboardInterrupt) as caught:
        process.run_shielded(failing)
    assert isinstance(caught.value.__context__, OSError)
    assert steps == ["完了", "失敗"]


def test_run_shielded_retries_when_interrupted_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = process.defer_signals
    calls: list[str] = []

    def patched() -> object:
        calls.append("保留")
        if len(calls) == 1:
            raise KeyboardInterrupt
        return original()

    monkeypatch.setattr(process, "defer_signals", patched)
    with pytest.raises(KeyboardInterrupt):
        process.run_shielded(lambda: calls.append("実行"))
    assert calls == ["保留", "保留", "実行"]
    calls.clear()

    def failing() -> None:
        raise OSError("disk full")

    with pytest.raises(KeyboardInterrupt) as caught:
        process.run_shielded(failing)
    assert isinstance(caught.value.__cause__, OSError)
    monkeypatch.undo()
    with pytest.raises(OSError, match="disk full"):
        process.run_shielded(failing)


def test_cli_leaves_caller_handlers_untouched(
    raising_handlers: dict[signal.Signals, process.SignalHandler],
) -> None:
    with cli._signals_as_interrupt():
        assert signal.getsignal(TERM) is raising_handlers[TERM]
    signal.signal(TERM, signal.SIG_DFL)
    with cli._signals_as_interrupt():
        assert signal.getsignal(TERM) is not signal.SIG_DFL
    assert signal.getsignal(TERM) is signal.SIG_DFL
