"""外部から渡された ref が、git のオプションや書き込み先として解釈されないことのテスト。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from repo_support import (
    ECHO_CONFIG,
    branches,
    commit,
    git,
    install_command,
    leftovers,
    make_repo,
    prepend_path,
    stored_results,
)

from local_ci import cli, process, runner

REFSPECS = ["main:refs/heads/victim", "+main:victim", "+main", "^main", "main:"]
OPTIONS = ["--upload-pack=touch pwned", "-h", "--output=pwned"]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """gh の代用品と、origin が自分自身のリポジトリを用意する。"""
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("LOCAL_CI_HOME", str(path))
    install_command(tmp_path / "bin", "gh", f"echo called >> '{tmp_path}/gh-calls'\necho '[]'\n")
    monkeypatch.setenv("PATH", prepend_path(tmp_path / "bin"))
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "repo")
    git(path, "remote", "add", "origin", str(path))
    return path


@pytest.mark.parametrize("value", [None, "", 1.0, "-x", "--all", "a\0b"])
def test_validate_ref_rejects_options_and_non_strings(value: object) -> None:
    with pytest.raises(ValueError, match="不正な ref"):
        process.validate_ref(value)
    with pytest.raises(ValueError, match="不正な ref"):
        process.validate_fetch_ref(value)


@pytest.mark.parametrize("value", REFSPECS)
def test_validate_fetch_ref_rejects_refspecs(value: str) -> None:
    with pytest.raises(ValueError, match="不正な ref"):
        process.validate_fetch_ref(value)


@pytest.mark.parametrize("value", ["main", "feature/x+y", "refs/pull/3/head", "v1.0", "HEAD~1"])
def test_valid_fetch_refs_are_returned_unchanged(value: str) -> None:
    assert process.validate_fetch_ref(value) == value


def test_separator_stops_options_even_without_validation(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """検証が将来外れても、区切りだけで任意コマンドの実行を防ぐ。"""
    monkeypatch.setattr(process, "validate_fetch_ref", str)
    with pytest.raises(subprocess.CalledProcessError):
        process.fetch_commit(repo, f"--upload-pack=touch {tmp_path}/pwned")
    assert not (tmp_path / "pwned").exists()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(process, "git", lambda _repo, *args: calls.append(args))
    process.local_commit(repo, "--all")
    assert calls == [("rev-parse", "--verify", "--end-of-options", "--all^{commit}")]


@pytest.mark.parametrize("value", [*REFSPECS, *OPTIONS])
def test_watch_rejects_bad_branch_before_touching_anything(
    value: str,
    home: Path,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (home / "config.yml").write_text(f"watch_repos: ['{repo}']\n", encoding="utf-8")
    (home / "state.json").write_text("[]", encoding="utf-8")
    assert cli.main(["watch", "--once", "--branches", "main", f"--branches={value}"]) == 1
    assert "不正な ref" in capsys.readouterr().err
    assert branches(repo) == ["main"]
    assert not (tmp_path / "pwned").exists() and not (repo / "pwned").exists()
    assert not (tmp_path / "gh-calls").exists()
    assert not (home / "runs").exists()
    assert [path.name for path in home.glob("state.json*")] == ["state.json"]
    assert (home / "state.json").read_text(encoding="utf-8") == "[]"


def test_watch_rejects_bad_branch_even_without_repositories(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    arguments = ["watch", "--once", "--root", str(empty), "--branches"]
    assert cli.main([*arguments, "main:refs/heads/victim"]) == 1
    assert "不正な ref" in capsys.readouterr().err
    assert cli.main([*arguments, "main"]) == 0


@pytest.mark.parametrize("value", ["'main:refs/heads/victim'", "1.0"])
def test_watch_validates_branches_from_config(value: str, home: Path, repo: Path) -> None:
    config = f"watch_repos: ['{repo}']\nbranches: [{value}]\n"
    (home / "config.yml").write_text(config, encoding="utf-8")
    assert cli.main(["watch", "--once"]) == 1
    assert branches(repo) == ["main"]


def test_watch_still_accepts_normal_branch(home: Path, repo: Path) -> None:
    (home / "config.yml").write_text(f"watch_repos: ['{repo}']\n", encoding="utf-8")
    assert cli.main(["watch", "--once", "--branches", "main"]) == 0
    assert stored_results(home, "repo")[0]["status"] == "success"


@pytest.mark.parametrize("value", ["main:refs/heads/victim", "+main:victim", "--upload-pack=x"])
def test_run_and_plan_do_not_create_branches(value: str, home: Path, repo: Path) -> None:
    assert cli.main(["run", str(repo), f"--ref={value}"]) == 1
    assert cli.main(["plan", str(repo), f"--ref={value}"]) == 1
    assert branches(repo) == ["main"]
    assert not (home / "runs").exists()


def test_local_revision_may_contain_colon(home: Path, repo: Path) -> None:
    first = commit(repo, {}, "fix: 最初")
    commit(repo, {}, "次")
    assert runner.resolve_sha(repo, "HEAD^{/fix: 最初}") == (first, "HEAD^{/fix: 最初}")


@pytest.mark.parametrize("number", ["0", "-1"])
def test_non_positive_pr_does_not_start_gh(
    number: str, home: Path, repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["run", str(repo), "--pr", number]) == 1
    assert "正の整数" in capsys.readouterr().err
    assert not (tmp_path / "gh-calls").exists()


def test_pr_head_sha_from_gh_is_validated(home: Path, repo: Path, tmp_path: Path) -> None:
    answer = json.dumps({"headRefOid": "--output=pwned"})
    install_command(tmp_path / "bin", "gh", f"echo '{answer}'\n")
    with pytest.raises(ValueError, match="不正な ref"):
        runner.resolve_sha(repo, pr=1)


def test_pr_head_is_fetched_when_missing_locally(home: Path, tmp_path: Path) -> None:
    origin = make_repo(tmp_path / "origin")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    sha = commit(origin, {}, "PR の先頭")
    git(origin, "update-ref", "refs/pull/7/head", sha)
    install_command(tmp_path / "bin", "gh", f'echo \'{{"headRefOid": "{sha}"}}\'\n')
    assert runner.resolve_sha(clone, pr=7) == (sha, "PR #7")


@pytest.mark.parametrize("side", ["--base", "--head"])
def test_compare_rejects_options_on_both_sides(
    side: str, home: Path, repo: Path, tmp_path: Path
) -> None:
    other = "--head" if side == "--base" else "--base"
    target = tmp_path / "pwned"
    assert cli.main(["compare", str(repo), f"{side}=--output={target}", other, "HEAD"]) == 1
    assert not list(tmp_path.glob("pwned*"))
    assert not (home / "runs").exists()


@pytest.mark.parametrize("head", ["--bad", "missing-branch", "main:refs/heads/victim"])
def test_compare_with_config_fails_before_any_run(
    head: str, home: Path, repo: Path, tmp_path: Path
) -> None:
    config = tmp_path / "fixed.yml"
    config.write_text(ECHO_CONFIG, encoding="utf-8")
    arguments = ["compare", str(repo), "--base", "main", f"--head={head}", "--quiet"]
    assert cli.main([*arguments, "--config", str(config)]) == 1
    assert not (home / "runs").exists()
    assert branches(repo) == ["main"]


def test_compare_uses_config_of_remote_only_head(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    origin = make_repo(tmp_path / "origin")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(origin, "checkout", "-q", "-b", "feature")
    commit(origin, {".local-ci.yml": "jobs:\n  lint:\n    run: echo remote\n"})
    real_git = shutil.which("git")
    install_command(
        tmp_path / "bin",
        "git",
        f"case \" $* \" in *' fetch '*) echo x >> '{tmp_path}/fetches';; esac\n"
        f'exec {real_git} "$@"\n',
    )
    arguments = ["compare", str(clone), "--base", "main", "--head", "feature"]
    assert cli.main([*arguments, "--json", "--quiet"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["config"] == "feature:.local-ci.yml"
    assert [job["name"] for job in shown["jobs"]] == ["lint"]
    assert (shown["base"]["ref"], shown["head"]["ref"]) == ("main", "feature")
    assert {result["ref"] for result in stored_results(home, "clone")} == {"main", "feature"}
    assert (tmp_path / "fetches").read_text(encoding="utf-8").split() == ["x"]
    assert leftovers(home, clone) == (0, 0)
