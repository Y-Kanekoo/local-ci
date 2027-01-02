"""自分が作った worktree だけを、どの終わり方でも残さず削除することのテスト。"""

import os
import shutil
import signal
import stat
import time
from pathlib import Path

import pytest
from repo_support import (
    SCRIPT_CONFIG,
    git,
    install_command,
    leftovers,
    make_repo,
    prepend_path,
    start_cli,
    stored_results,
    wait_for,
)

from local_ci import cli, runner
from local_ci.security import Redactor


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("LOCAL_CI_HOME", str(path))
    return path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("command", ["plan", "run"])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_interrupt_during_worktree_add(
    command: str, number: signal.Signals, home: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    hooks = repo / ".git" / "hooks"
    install_command(hooks, "post-checkout", f"echo 1 > '{tmp_path}/started'\nsleep 1\n")
    child = start_cli(command, str(repo))
    wait_for(tmp_path / "started")
    child.send_signal(number)
    child.communicate(timeout=20)
    assert child.returncode == -number
    assert leftovers(home, repo) == (0, 0)


def test_terminal_interrupt_does_not_stop_cleanup(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    real_git = shutil.which("git")
    install_command(
        tmp_path / "bin",
        "git",
        "case \" $* \" in *' worktree remove '*)"
        f" echo 1 >> '{tmp_path}/removing'; sleep 0.6;; esac\nexec {real_git} \"$@\"\n",
    )
    monkeypatch.setenv("PATH", prepend_path(tmp_path / "bin"))
    child = start_cli("run", str(repo), "--quiet")
    wait_for(tmp_path / "removing")
    # 端末の Ctrl-C と同じく、プロセスグループ全体へ送る。
    os.killpg(child.pid, signal.SIGINT)
    _, errors = child.communicate(timeout=20)
    assert child.returncode == -signal.SIGINT
    assert leftovers(home, repo) == (0, 0)
    assert "警告" not in errors
    # git が止められると再試行で 2 回になる。
    assert (tmp_path / "removing").read_text(encoding="utf-8").split() == ["1"]


@pytest.mark.parametrize("name", ["_summary", "load_config"])
def test_failure_to_save_or_load_still_removes_worktree(
    name: str, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(runner, name, fail)
    with pytest.raises(OSError, match="disk full"):
        runner.run(repo, quiet=True)
    assert leftovers(home, repo) == (0, 0)


def test_failed_worktree_add_leaves_nothing(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    install_command(repo / ".git" / "hooks", "post-checkout", "exit 1\n")
    assert cli.main(["run", str(repo), "--quiet"]) == 1
    assert cli.main(["plan", str(repo)]) == 1
    assert leftovers(home, repo) == (0, 0)


def test_signals_while_saving_result(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    setup = (
        "import os\nfrom local_ci import runner\n"
        "original = runner._summary\n"
        "def summary(*args):\n"
        "    os.kill(os.getpid(), signal.SIGINT)\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return original(*args)\n"
        "runner._summary = summary\n"
    )
    child = start_cli("run", str(repo), "--quiet", setup=setup)
    child.communicate(timeout=20)
    assert child.returncode == -signal.SIGINT
    assert leftovers(home, repo) == (0, 0)
    assert stored_results(home, "repo")[0]["status"] == "success"
    assert list((home / "runs" / "repo").glob("*/summary.md"))


def test_read_only_directories_are_removed_without_touching_outside(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep", encoding="utf-8")
    shared = tmp_path / "shared"
    shared.write_text("shared", encoding="utf-8")
    shared.chmod(0o444)
    outside.chmod(0o555)
    script = (
        "import os\n"
        "os.makedirs('m/a/b')\nopen('m/a/b/f', 'w').write('x')\n"
        f"os.link({str(shared)!r}, 'm/a/hard')\nos.symlink({str(outside)!r}, 'm/link')\n"
        "os.mkdir('m/z')\nopen('m/z/f', 'w').write('x')\n"
        "os.chmod('m/a/b', 0o555)\nos.chmod('m/a', 0o555)\nos.chmod('m/z', 0)\n"
    )
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG, {"ci.py": script})
    try:
        assert cli.main(["run", str(repo), "--quiet"]) == 0
        assert leftovers(home, repo) == (0, 0)
        assert (_mode(outside), _mode(shared)) == (0o555, 0o444)
        assert (outside / "keep").exists()
        assert "警告" not in capsys.readouterr().err
    finally:
        outside.chmod(0o755)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "file", "dangling"])
def test_replaced_worktree_root_is_unlinked_only(kind: str, home: Path, tmp_path: Path) -> None:
    """worktree 自体が置き換えられても、置き換えた物だけを消し、実体の権限を変えない。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    shared = outside / "shared"
    shared.write_text("shared", encoding="utf-8")
    shared.chmod(0o444)
    outside.chmod(0o555)
    action = {
        "symlink": f"os.symlink({str(outside)!r}, root)",
        "hardlink": f"os.link({str(shared)!r}, root)",
        "file": "open(root, 'w').write('x')",
        "dangling": "os.symlink('/nonexistent-local-ci', root)",
    }[kind]
    script = (
        f"import os, shutil\nroot = os.getcwd()\nos.chdir('/')\nshutil.rmtree(root)\n{action}\n"
    )
    repo = make_repo(tmp_path / "repo", SCRIPT_CONFIG, {"ci.py": script})
    try:
        assert runner.run(repo, quiet=True)["status"] == "success"
        assert list((home / "worktrees").iterdir()) == []
        assert leftovers(home, repo) == (0, 0)
        assert (_mode(outside), _mode(shared)) == (0o555, 0o444)
        assert shared.read_text(encoding="utf-8") == "shared"
    finally:
        outside.chmod(0o755)


def test_other_registrations_are_kept(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    missing = tmp_path / "missing"
    git(repo, "worktree", "add", "-q", "-b", "other", str(missing))
    missing.rename(tmp_path / "moved")
    runner.run(repo, quiet=True)
    runner.plan(repo)
    assert leftovers(home, repo) == (0, 1)


def test_cleanup_failure_is_warning_and_keeps_result(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    monkeypatch.setenv("X_TOKEN", "opaque-value")
    attempts = []

    def fail(*_args: object) -> None:
        attempts.append(1)
        raise OSError(f"opaque-value {len(attempts)}")

    monkeypatch.setattr(runner, "_REMOVE_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(runner, "_unregister_worktree", fail)
    monkeypatch.setattr(shutil, "rmtree", fail)
    assert cli.main(["run", str(repo), "--quiet"]) == 0
    warning = capsys.readouterr().err
    assert "worktree を削除できません" in warning and "*** 1" in warning
    assert "opaque-value" not in warning
    assert len(attempts) == 6
    assert stored_results(home, "repo")[0]["status"] == "success"


@pytest.mark.parametrize("name", ["worktrees", "elsewhere"])
def test_path_outside_worktrees_is_never_removed(
    name: str,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = make_repo(tmp_path / "repo")
    target = home / name
    target.mkdir(parents=True)
    (target / "keep").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(runner, "_REMOVE_DELAYS", (0.0,))
    runner._remove_worktree(repo, target, Redactor({}))
    assert (target / "keep").exists()
    assert "外のため削除しません" in capsys.readouterr().err


def test_finalize_is_safe_to_repeat(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    worktree = home / "worktrees" / "twice"
    worktree.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    started = time.monotonic()
    for _ in range(2):
        runner._remove_worktree(repo, worktree, Redactor({}))
    assert leftovers(home, repo) == (0, 0)
    assert capsys.readouterr().err == ""
    assert time.monotonic() - started < 2


def test_keep_worktree_option_still_keeps(home: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    runner.run(repo, quiet=True, keep_worktree=True)
    assert leftovers(home, repo) == (1, 1)
