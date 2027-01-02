"""git / gh の起動と ref の検証。"""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from local_ci.security import Redactor

# 対象リポジトリの位置や内容を変える変数。git フックの中から起動されると継承する。
# 認証に使う GIT_CONFIG_PARAMETERS / GIT_CONFIG_COUNT や GIT_SSH_COMMAND は含めない。
GIT_ISOLATION_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_QUARANTINE_PATH",
    "GIT_SUPER_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_GRAFT_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
)
GH_TIMEOUT_SECONDS = 30


class _ToolError(subprocess.CalledProcessError):
    """str() に失敗理由（stderr）を含め、全体をマスクする。"""

    def __str__(self) -> str:
        message = super().__str__()
        detail = str(self.stderr or "").strip()
        return Redactor().redact(f"{message}: {detail}" if detail else message)


class GitError(_ToolError):
    pass


class GhError(_ToolError):
    pass


def clean_git_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """対象リポジトリを変える変数を除いた複製を返す。"""
    env = dict(os.environ if environ is None else environ)
    for name in GIT_ISOLATION_ENV_VARS:
        env.pop(name, None)
    return env


def git(repo: Path, *args: str, timeout: float | None = None, detached: bool = False) -> str:
    """git を起動し、前後の空白を除いた標準出力を返す。

    detached は別セッションで起動し、端末の Ctrl-C を git に届かせない（後始末用）。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
            env=clean_git_env(),
            timeout=timeout,
            start_new_session=detached,
        )
    except subprocess.CalledProcessError as error:
        raise GitError(error.returncode, error.cmd, error.output, error.stderr) from None
    return result.stdout.strip()


def gh(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["gh", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            env=clean_git_env(),
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as error:
        raise GhError(error.returncode, error.cmd, error.output, error.stderr) from None
    return result.stdout


def validate_ref(ref: object) -> str:
    """git のオプションとして解釈され得る値を拒否する。"""
    if not isinstance(ref, str) or not ref or ref.startswith("-") or "\0" in ref:
        raise ValueError("不正な ref です")
    return ref


def validate_fetch_ref(ref: object) -> str:
    """validate_ref に加えて、ローカルの ref を書き換える refspec（src:dst など）を拒否する。

    HEAD^{/fix: x} のようにローカルで解決できる指定は : を含み得るため、fetch の前だけで使う。
    """
    name = validate_ref(ref)
    if ":" in name or name.startswith(("+", "^")):
        raise ValueError("不正な ref です")
    return name


def local_commit(repo: Path, ref: str) -> str:
    """ローカルにある ref のコミット SHA を返す。"""
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def fetch_commit(repo: Path, ref: object) -> str:
    """origin から 1 つの ref を取得し、コミットの SHA を返す。ローカルのブランチは更新しない。"""
    git(repo, "fetch", "--", "origin", validate_fetch_ref(ref))
    return local_commit(repo, "FETCH_HEAD")
