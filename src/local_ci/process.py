"""git の起動と ref の検証。"""

import subprocess
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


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
