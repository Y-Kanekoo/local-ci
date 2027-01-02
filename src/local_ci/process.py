"""git / gh の起動、ref の検証、シグナルの保留、原子的な書き込み。"""

import os
import secrets
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import FrameType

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
TERMINATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
SignalHandler = Callable[[int, FrameType | None], object] | int | None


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


def restore_signals(previous: Mapping[signal.Signals, SignalHandler]) -> None:
    """ハンドラを登録と逆の順（SIGINT が最後）に戻す。

    戻したばかりのハンドラは、次を戻す前に例外を出し得る。残りが一時的なハンドラのままに
    ならないよう、全部を戻し終えてから最初の例外を送出する。
    """
    remaining = list(previous.items())
    interrupt: BaseException | None = None
    while remaining:
        try:
            signal.signal(*remaining[-1])
            remaining.pop()
        except BaseException as error:
            interrupt = interrupt or error
    if interrupt is not None:
        raise interrupt


@contextmanager
def defer_signals(*signals: signal.Signals) -> Iterator[None]:
    """シグナル（省略時は終了系すべて）を保留し、抜けるときに最初の 1 つを届け直す。

    メインスレッド以外では何もしない。無視されているシグナルは変えず、nohup を維持する。
    pthread_sigmask は子プロセスに継承され、ジョブに SIGTERM が届かなくなるため使わない。
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[int] = []
    previous: dict[signal.Signals, SignalHandler] = {}
    try:
        for item in signals or TERMINATION_SIGNALS:
            handler = signal.getsignal(item)
            if handler is None or handler is signal.SIG_IGN:
                continue
            previous[item] = handler
            signal.signal(item, lambda signum, _frame: pending.append(signum))
        yield
    finally:
        try:
            restore_signals(previous)
        finally:
            if pending:
                signal.raise_signal(pending[0])


def run_shielded(action: Callable[[], None]) -> None:
    """action を最後まで実行してから、途中で届いた割り込みを送出する。

    保留を設定する直前に割り込まれると action をやり直すので、action は 2 回実行しても
    安全に作る。
    """
    interrupt: KeyboardInterrupt | None = None
    finished = False
    while not finished:
        try:
            with defer_signals():
                try:
                    action()
                finally:
                    finished = True
        except KeyboardInterrupt as error:
            interrupt = interrupt or error
        except Exception as error:
            if interrupt is None:
                raise
            raise interrupt from error
    if interrupt is not None:
        raise interrupt


def atomic_write_text(path: Path, text: str, mode: int = 0o666) -> None:
    """同じディレクトリの一時ファイルに書いてから置き換える。失敗しても元の内容は変わらない。

    mode には umask が適用される。path がシンボリックリンクなら、リンク自体を置き換える。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with defer_signals():
        # 同名のファイルが既にあれば他者の物なので、自分が作った場合だけ消す。
        created = False
        try:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            created = True
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        except BaseException:
            if created:
                temp.unlink(missing_ok=True)
            raise
