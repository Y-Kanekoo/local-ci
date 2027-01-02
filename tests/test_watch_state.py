"""watch の記録（state.json）の読み書きと、記録する条件のテスト。"""

import json
import os
import secrets
import signal
import stat
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from repo_support import commit, git, leftovers, make_repo, stored_results

from local_ci import cli, process

NO_JOBS = "jobs: {}\ninclude_auto: false\n"
json_text = st.text(st.characters(exclude_categories=["Cs"]), max_size=20)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("LOCAL_CI_HOME", str(path))
    monkeypatch.setattr(cli, "gh", lambda *_args: "[]")
    return path


def _watched_repo(
    home: Path, tmp_path: Path, config: str = "jobs:\n  lint:\n    run: echo\n"
) -> Path:
    repo = make_repo(tmp_path / "repo", config)
    git(repo, "remote", "add", "origin", str(repo))
    settings_text = f"watch_repos: ['{repo}']\nbranches: [main]\n"
    (home / "config.yml").write_text(settings_text, encoding="utf-8")
    return repo


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


@settings(max_examples=50, deadline=None)
@given(st.dictionaries(json_text, json_text, max_size=5))
def test_p5_state_round_trip(
    tmp_path_factory: pytest.TempPathFactory, state: dict[str, str]
) -> None:
    path = tmp_path_factory.mktemp("state") / "state.json"
    cli._write_state(path, state)
    assert cli._load_state(path) == state
    assert _names(path.parent) == ["state.json"]


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        (b"[]", {}),
        (b"null", {}),
        (b'{"a": "b"', {}),
        (b"", {}),
        (b"\xff", {}),
        (b"[" * 200_000, {}),
        (b'{"keep": "abc", "bad": 1, "none": null}', {"keep": "abc"}),
    ],
    ids=["list", "null", "truncated", "empty", "encoding", "deep", "partial"],
)
def test_corrupt_state_is_quarantined_and_valid_entries_kept(
    raw: bytes, kept: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(raw)
    assert cli._load_state(path) == kept
    backup = next(tmp_path.glob("state.json.corrupt-*"))
    assert backup.read_bytes() == raw
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == kept
    warning = capsys.readouterr().err
    assert backup.name in warning and f"{len(kept)} 件" in warning
    assert cli._load_state(path) == kept
    assert len(_names(tmp_path)) == 2


def test_missing_state_starts_empty(tmp_path: Path) -> None:
    assert cli._load_state(tmp_path / "state.json") == {}
    assert _names(tmp_path) == []


def test_quarantine_warning_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "opaque-value"
    directory.mkdir()
    (directory / "state.json").write_text("[]", encoding="utf-8")
    monkeypatch.setenv("X_TOKEN", "opaque-value")
    cli._load_state(directory / "state.json")
    warning = capsys.readouterr().err
    assert "***/state.json が壊れていたため" in warning and "opaque-value" not in warning


def _fail_fsync(_descriptor: int) -> None:
    raise OSError("disk full")


def test_failed_quarantine_removes_partial_backup_and_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    path.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(os, "fsync", _fail_fsync)
    with pytest.raises(OSError, match="disk full"):
        cli._load_state(path)
    assert _names(tmp_path) == ["state.json"]
    assert path.read_text(encoding="utf-8") == "[]"


def test_quarantine_is_durable_before_state_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    path.write_text("[]", encoding="utf-8")
    events: list[str] = []
    fsync, write = os.fsync, cli._write_state
    original = signal.getsignal(signal.SIGTERM)

    def record_fsync(descriptor: int) -> None:
        events.append("fsync")
        assert signal.getsignal(signal.SIGTERM) is not original
        fsync(descriptor)

    def record_write(target: Path, state: dict[str, str]) -> None:
        backup = next(tmp_path.glob("state.json.corrupt-*"))
        events.append(f"write:{backup.read_text(encoding='utf-8')}")
        write(target, state)

    monkeypatch.setattr(os, "fsync", record_fsync)
    monkeypatch.setattr(cli, "_write_state", record_write)
    cli._load_state(path)
    assert events == ["fsync", "write:[]", "fsync"]
    assert signal.getsignal(signal.SIGTERM) is original


def test_unreadable_state_is_error_without_changes(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _watched_repo(home, tmp_path)
    path = home / "state.json"
    path.write_text("[]", encoding="utf-8")
    path.chmod(0)
    assert cli.main(["watch", "--once"]) == 1
    assert "エラー" in capsys.readouterr().err
    path.chmod(0o600)
    assert path.read_text(encoding="utf-8") == "[]"
    assert not list(home.glob("state.json.corrupt-*"))


def test_atomic_write_failure_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    process.atomic_write_text(path, "以前", 0o600)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", _fail_fsync)
        with pytest.raises(OSError, match="disk full"):
            process.atomic_write_text(path, "新しい内容")
    assert path.read_text(encoding="utf-8") == "以前"
    assert _names(tmp_path) == ["state.json"]


def test_atomic_write_never_deletes_file_it_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    monkeypatch.setattr(secrets, "token_hex", lambda _size: "fixed")
    other = tmp_path / f".state.json.{os.getpid()}.fixed.tmp"
    other.write_text("他者の内容", encoding="utf-8")
    with pytest.raises(FileExistsError):
        process.atomic_write_text(path, "x")
    assert other.read_text(encoding="utf-8") == "他者の内容"
    assert not path.exists()


def test_watch_recovers_and_records_private_state(home: Path, tmp_path: Path) -> None:
    repo = _watched_repo(home, tmp_path)
    path = home / "state.json"
    path.write_text('{"keep": "abc", "bad": 1}', encoding="utf-8")
    path.chmod(0o644)
    assert cli.main(["watch", "--once"]) == 0
    sha = git(repo, "rev-parse", "HEAD")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "keep": "abc",
        f"{repo}:branch:main": sha,
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = (path.stat().st_mtime_ns, path.stat().st_ino)
    assert cli.main(["watch", "--once"]) == 0
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == before
    assert len(stored_results(home, "repo")) == 1


def test_commit_without_jobs_is_reported_once(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _watched_repo(home, tmp_path, NO_JOBS)
    assert cli.main(["watch", "--once"]) == 0
    assert "実行対象のジョブが見つかりません" in capsys.readouterr().err
    assert cli.main(["watch", "--once"]) == 0
    assert "実行対象のジョブが見つかりません" not in capsys.readouterr().err
    assert len(stored_results(home, "repo")) == 1
    commit(repo, {".local-ci.yml": "jobs:\n  lint:\n    run: echo\n"})
    assert cli.main(["watch", "--once"]) == 0
    assert [entry["status"] for entry in stored_results(home, "repo")].count("success") == 1


def test_retryable_errors_are_not_recorded(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _watched_repo(home, tmp_path, "jobs: [\n")
    for _ in range(2):
        assert cli.main(["watch", "--once"]) == 0
        assert "警告" in capsys.readouterr().err
    assert len(stored_results(home, "repo")) == 2
    git(repo, "remote", "set-url", "origin", str(tmp_path / "missing"))
    assert cli.main(["watch", "--once"]) == 0
    assert "取得できません" in capsys.readouterr().err
    assert not (home / "state.json").exists()
    assert leftovers(home, repo) == (0, 0)


def test_pr_without_jobs_is_recorded(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo", NO_JOBS)
    sha = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(cli, "gh", lambda *_args: json.dumps([{"number": 3, "headRefOid": sha}]))
    monkeypatch.setattr("local_ci.runner.gh", lambda *_args: json.dumps({"headRefOid": sha}))
    state: dict[str, str] = {}
    for expected in (1, 0):
        assert len(cli._watch_repo(repo, [], "none", state, home / "state.json")) == expected
    assert state == {f"{repo}:pr:3": sha}


def test_result_files_follow_umask_and_leave_no_temporary_files(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    previous = os.umask(0o027)
    try:
        assert cli.main(["run", str(repo), "--quiet"]) == 0
    finally:
        os.umask(previous)
    run_dir = next((home / "runs" / "repo").iterdir())
    assert _names(run_dir) == ["result.json", "summary.md", "test.log"]
    assert stat.S_IMODE((run_dir / "result.json").stat().st_mode) == 0o640
