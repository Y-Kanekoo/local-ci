"""継承した git 環境変数からの隔離と、git / gh の失敗理由のテスト。"""

import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from repo_support import (
    branches,
    commit,
    git,
    install_command,
    leftovers,
    make_repo,
    prepend_path,
    stored_results,
)

from local_ci import cli, process, report, runner
from local_ci.config import Job
from local_ci.security import Redactor

SOURCE = Path(process.__file__).parent
KEPT_VARIABLES = {
    "GIT_CONFIG_PARAMETERS": "'user.name'='T'",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "test.key",
    "GIT_CONFIG_VALUE_0": "value",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_SSH_COMMAND": "ssh",
    "GIT_ASKPASS": "askpass",
    "GIT_TERMINAL_PROMPT": "0",
}
ISOLATED_VARIABLES = (
    "GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_PREFIX GIT_OBJECT_DIRECTORY "
    "GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_IMPLICIT_WORK_TREE GIT_QUARANTINE_PATH "
    "GIT_SUPER_PREFIX GIT_SHALLOW_FILE GIT_GRAFT_FILE GIT_NO_REPLACE_OBJECTS "
    "GIT_REPLACE_REF_BASE GIT_NAMESPACE GIT_CONFIG"
).split()
# core.hooksPath を外すのは、ジョブの commit が同じフックを再帰的に呼ばないようにするため。
COMMIT_SCRIPT = """import subprocess
identity = ["-c", "user.name=J", "-c", "user.email=j@example.com"]
command = ["git", "-c", "core.hooksPath=/dev/null", *identity, "commit"]
subprocess.run([*command, "--allow-empty", "-qm", "job"], check=True)
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("LOCAL_CI_HOME", str(path))
    return path


def test_isolation_list_follows_installed_git(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    listed = set(git(repo, "rev-parse", "--local-env-vars").split())
    assert set(process.GIT_ISOLATION_ENV_VARS) == set(ISOLATED_VARIABLES)
    assert listed - set(ISOLATED_VARIABLES) <= {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"}


@pytest.mark.parametrize("name", ISOLATED_VARIABLES)
def test_each_inherited_variable_is_ignored(
    name: str, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/owner/name.git")
    monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
    assert runner.run(repo, quiet=True)["status"] == "success"
    assert runner.plan(repo)["ref"] == "HEAD"
    assert report._remote(repo) == "owner/name"
    assert name not in runner._child_env(Job("t", ["echo"], "test"))


def test_authentication_variables_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in KEPT_VARIABLES.items():
        monkeypatch.setenv(name, value)
    child = runner._child_env(Job("t", ["echo"], "test"))
    cleaned = process.clean_git_env()
    for name, value in KEPT_VARIABLES.items():
        assert (child[name], cleaned[name]) == (value, value)


def test_clean_git_env_copies_and_job_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    original = {"GIT_DIR": "x", "A": "1"}
    assert process.clean_git_env(original) == {"A": "1"}
    assert original == {"GIT_DIR": "x", "A": "1"}
    assert process.clean_git_env({}) == {}
    monkeypatch.setenv("WANTED", "explicit")
    job = Job("t", ["echo"], "test", env={"GIT_DIR": "${WANTED}"})
    assert runner._child_env(job)["GIT_DIR"] == "explicit"


@pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
def test_run_inside_real_hook_does_not_move_user_branch(
    hook: str, home: Path, tmp_path: Path
) -> None:
    repo = make_repo(
        tmp_path / "repo", "jobs:\n  test:\n    run: python3 ci.py\n", {"ci.py": COMMIT_SCRIPT}
    )
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))
    hooks = tmp_path / "hooks"
    install_command(
        hooks, hook, f"exec '{sys.executable}' -m local_ci.cli run '{linked}' --quiet >&2\n"
    )
    git(repo, "config", "core.hooksPath", str(hooks))
    before = git(repo, "rev-parse", "feature")
    if hook == "pre-commit":
        git(linked, "commit", "-q", "--allow-empty", "-m", "利用者")
        assert git(repo, "log", "-1", "--format=%s", "feature") == "利用者"
        assert git(repo, "rev-parse", "feature~1") == before
    else:
        git(linked, "push", "-q", str(remote), "feature")
        assert git(repo, "rev-parse", "feature") == before
    assert stored_results(home, "linked")[0]["status"] == "success"
    assert branches(repo) == ["feature", "main"]


def test_git_error_shows_masked_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(process.GitError, match="missing-ref"):
        process.local_commit(repo, "missing-ref")
    monkeypatch.setenv("X_TOKEN", "opaque-value")
    url = "https://" + "opaque-user@example.com/x"
    error = process.GitError(128, ["git", "fetch", url], "", f"fatal: {url} opaque-value denied")
    assert "fatal" in str(error) and "128" in str(error)
    assert "opaque" not in str(error)
    assert "opaque" not in str(process.GhError(1, ["gh", "opaque-value"]))


def test_git_timeout_is_subprocess_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_command(tmp_path / "bin", "git", "exec sleep 5\n")
    monkeypatch.setenv("PATH", prepend_path(tmp_path / "bin"))
    with pytest.raises(subprocess.SubprocessError):
        process.git(tmp_path, "status", timeout=0.2)


def test_gh_failure_reason_is_shown(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    install_command(tmp_path / "bin", "gh", "echo 'HTTP 401: Bad credentials' >&2\nexit 1\n")
    monkeypatch.setenv("PATH", prepend_path(tmp_path / "bin"))
    assert cli.main(["run", str(repo), "--pr", "3"]) == 1
    assert "HTTP 401" in capsys.readouterr().err


def test_gh_timeout_is_warning_for_report_and_watch(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/owner/name.git")
    install_command(tmp_path / "bin", "gh", "exec sleep 8\n")
    monkeypatch.setenv("PATH", prepend_path(tmp_path / "bin"))
    monkeypatch.setattr(process, "GH_TIMEOUT_SECONDS", 0.3)
    started = time.monotonic()
    report.Reporter(repo, "a" * 40, 1, "status", False, Redactor({})).status("t", "success", "d")
    assert "GitHub 報告に失敗" in capsys.readouterr().err
    home.mkdir()
    (home / "config.yml").write_text(f"watch_repos: ['{repo}']\n", encoding="utf-8")
    assert cli.main(["watch", "--once"]) == 0
    assert "PR 取得に失敗" in capsys.readouterr().err
    assert cli.main(["run", str(repo), "--pr", "3"]) == 1
    assert time.monotonic() - started < 5


def test_watch_continues_after_branch_fetch_timeout(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    sha = commit(repo, {}, "次")

    def fetch(_repo: Path, ref: object) -> str:
        if ref == "slow":
            raise subprocess.TimeoutExpired(["git", "fetch"], 1)
        return sha

    monkeypatch.setattr(cli, "gh", lambda *_args: "[]")
    monkeypatch.setattr(cli, "fetch_commit", fetch)
    results = cli._watch_repo(repo, ["slow", "main"], "none", {}, home / "state.json")
    assert [result["status"] for result in results] == ["success"]
    assert "slow を取得できません" in capsys.readouterr().err
    assert leftovers(home, repo) == (0, 0)


def test_git_and_gh_are_started_only_from_process_module() -> None:
    direct = re.compile(r"\[\s*[\"'](?:git|gh)[\"']")
    offenders = [
        path.name
        for path in SOURCE.glob("*.py")
        if path.name != "process.py" and direct.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
