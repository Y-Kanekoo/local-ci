"""一時 git リポジトリと CLI の別プロセス起動。ネットワークは使わない。"""

import json
import os
import subprocess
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
