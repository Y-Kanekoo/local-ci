"""一時 git リポジトリと CLI の別プロセス起動。ネットワークは使わない。"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ECHO_CONFIG = "jobs:\n  test:\n    run: echo ok\n"
SCRIPT_CONFIG = "jobs:\n  test:\n    run: python3 ci.py\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str = "変更") -> str:
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def make_repo(path: Path, config: str = ECHO_CONFIG, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    # 利用者のグローバルなフックをテスト用リポジトリで動かさない。
    git(path, "config", "core.hooksPath", str(path / ".git" / "hooks"))
    commit(path, {".local-ci.yml": config, **(files or {})}, "初期設定")
    return path


def branches(repo: Path) -> list[str]:
    return git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def stored_results(home: Path, name: str) -> list[dict[str, Any]]:
    paths = sorted((home / "runs" / name).glob("*/result.json"))
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def leftovers(home: Path, repo: Path) -> tuple[int, int]:
    """残った worktree のディレクトリ数と、repo に残った登録数を返す。"""
    root = home / "worktrees"
    directories = len(list(root.iterdir())) if root.exists() else 0
    registered = git(repo, "worktree", "list", "--porcelain").count("worktree ") - 1
    return directories, registered


def install_command(directory: Path, name: str, script: str) -> None:
    """PATH の先頭に置く代用コマンドを作る。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
    path.chmod(0o755)


def prepend_path(directory: Path) -> str:
    return f"{directory}{os.pathsep}{os.environ['PATH']}"


def start_cli(*args: str, setup: str = "", hangup: str = "SIG_DFL") -> subprocess.Popen[str]:
    """CLI を別プロセスで起動する。

    launchd や nohup の下では SIGHUP の無視が継承されるため、ハンドラを明示する。
    setup には、CLI を呼ぶ前に子プロセスで実行するコードを渡す。
    """
    code = (
        "import signal, sys\n"
        f"signal.signal(signal.SIGHUP, signal.{hangup})\n"
        "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        f"{setup}\n"
        "from local_ci.cli import main\n"
        "sys.exit(main(sys.argv[1:]))\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def wait_for(path: Path, seconds: float = 15.0) -> str:
    """ファイルに内容が書かれるまで待つ。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and (text := path.read_text(encoding="utf-8")):
            return text
        time.sleep(0.02)
    raise AssertionError(f"時間内に作られませんでした: {path}")


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
