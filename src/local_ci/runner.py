"""専用 worktree でのジョブ実行と結果保存。"""

import codecs
import json
import os
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from local_ci.config import STAGE_ORDER, STAGES, Config, Job, command_args, load_config
from local_ci.notify import FAILED, stage_summary
from local_ci.process import (
    atomic_write_text,
    clean_git_env,
    defer_signals,
    fetch_commit,
    gh,
    git,
    local_commit,
    run_shielded,
    validate_ref,
)
from local_ci.security import RESULT_KEYS, Redactor

if TYPE_CHECKING:
    from local_ci.report import Reporter


class NoJobsError(ValueError):
    """選択条件に合うジョブがない。同じコミットで再試行しても結果は変わらない。"""


_COMPLETED = frozenset({"success", "failure"})
_TERM_GRACE_SECONDS = 1.0
_REMOVE_DELAYS = (0.0, 0.2, 1.0)
_REMOVE_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class _CommandEnvironment:
    cwd: Path
    env: dict[str, str]


@dataclass(frozen=True)
class _JobContext:
    worktree: Path
    run_dir: Path
    redactor: Redactor
    template: dict[str, str] | None = None
    progress_name: str | None = None
    quiet: bool = False
    cancel: threading.Event | None = None


@dataclass(frozen=True)
class _RunOptions:
    only: set[str] | None = None
    skip: set[str] | None = None
    keep_worktree: bool = False
    report: str = "none"
    dry_run_report: bool = False
    quiet: bool = False
    progress_repo: bool = False
    stages: set[str] | None = None
    fail_fast: bool | None = None
    config_path: Path | None = None
    cancel: threading.Event | None = None
    ref_label: str | None = None


def _check_cancel(cancel: threading.Event | None) -> None:
    """run-all の中断を、シグナルが届かないワーカースレッドに伝える。"""
    if cancel is not None and cancel.is_set():
        raise KeyboardInterrupt


def home() -> Path:
    return Path(os.environ.get("LOCAL_CI_HOME", Path.home() / ".local-ci")).expanduser().resolve()


def repo_name(repo: Path) -> str:
    return repo.name.replace("/", "_")


def resolve_sha(repo: Path, ref: str | None = None, pr: int | None = None) -> tuple[str, str]:
    if pr is not None:
        if pr <= 0:
            raise ValueError("--pr は正の整数で指定してください")
        info = json.loads(gh(repo, "pr", "view", str(pr), "--json", "headRefOid"))
        sha = validate_ref(info["headRefOid"])
        try:
            return local_commit(repo, sha), f"PR #{pr}"
        except subprocess.CalledProcessError:
            return fetch_commit(repo, f"refs/pull/{pr}/head"), f"PR #{pr}"
    label = validate_ref(ref or "HEAD")
    try:
        return local_commit(repo, label), label
    except subprocess.CalledProcessError:
        return fetch_commit(repo, label), label


def _tool_available(args: list[str], cwd: Path, env: dict[str, str]) -> bool:
    executable = args[0]
    if "/" in executable:
        path = (
            (cwd / executable).resolve() if not Path(executable).is_absolute() else Path(executable)
        )
        return path.is_file() and os.access(path, os.X_OK)
    return shutil.which(executable, path=env.get("PATH")) is not None


def _remove_virtualenv_from_path(env: dict[str, str]) -> None:
    virtual_env = env.get("VIRTUAL_ENV")
    if virtual_env and "PATH" in env:
        virtual_bin = os.path.normpath(os.path.join(virtual_env, "bin"))
        env["PATH"] = os.pathsep.join(
            part for part in env["PATH"].split(os.pathsep) if os.path.normpath(part) != virtual_bin
        )


def _child_env(job: Job) -> dict[str, str]:
    env = clean_git_env()
    _remove_virtualenv_from_path(env)
    for name in (
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "PYTHONHOME",
        "PYTHONPATH",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "UV_PROJECT_ENVIRONMENT",
    ):
        env.pop(name, None)
    for name in list(env):
        if name.startswith(("npm_config_", "npm_lifecycle_", "npm_package_")):
            env.pop(name)
    for name in list(env):
        if (name in {"GH_TOKEN", "GITHUB_TOKEN"} or "WEBHOOK" in name.upper()) and (
            name not in job.pass_env
        ):
            env.pop(name, None)
    env["CI"] = "1"
    if job.kind == "e2e":
        env["PLAYWRIGHT_FORCE_TTY"] = "0"
    for name, reference in job.env.items():
        source = reference[2:-1]
        if source not in os.environ:
            raise ValueError(f"環境変数 {source} が設定されていません")
        if source in {"GH_TOKEN", "GITHUB_TOKEN"} and source not in job.pass_env:
            raise ValueError(f"{source} の引き渡しには pass_env が必要です")
        env[name] = os.environ[source]
    return env


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """プロセスグループを SIGTERM で停止し、猶予の後に残りを SIGKILL で止める。"""
    # 回収済みの PID は再利用され得る。poll() は本体を回収してしまうので使わない。
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + _TERM_GRACE_SECONDS
        while time.monotonic() < deadline:
            # process.wait() は本体しか見ないため、グループの残りを直接調べる。
            os.killpg(process.pid, 0)
            time.sleep(0.02)
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # macOS は、残りが未回収の本体だけになると EPERM を返す。
        pass


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    _kill_group(process)
    process.wait()


def _write_complete_lines(
    pending: list[str], chunk: str, log: TextIO, redactor: Redactor
) -> tuple[bool, bool]:
    """chunk を pending に加え、改行まで揃った行をログに書く。

    行の途中は結合せずにためる。長い 1 行でも計算量が入力に比例し、秘密も分断されない。
    """
    browser_missing = False
    webserver_failed = False
    pending.append(chunk)
    if "\n" not in chunk:
        return browser_missing, webserver_failed
    lines = "".join(pending).split("\n")
    pending[:] = [lines.pop()]
    for line in lines:
        if "Executable doesn't exist" in line or "playwright install" in line:
            browser_missing = True
        if "config.webServer" in line:
            webserver_failed = True
        log.write(redactor.feed_line(line + "\n"))
    log.flush()
    return browser_missing, webserver_failed


def _wait_until(
    process: subprocess.Popen[bytes], deadline: float, cancel: threading.Event | None
) -> bool:
    """本体の終了を待つ。期限を過ぎたら偽を返す。"""
    while True:
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        try:
            process.wait(max(0.0, min(remaining, 0.2)))
            return True
        except subprocess.TimeoutExpired:
            if remaining <= 0:
                return False


def _execute(
    command: str,
    environment: _CommandEnvironment,
    timeout: float,
    log: TextIO,
    redactor: Redactor,
    cancel: threading.Event | None = None,
) -> tuple[str, int | None, bool, bool]:
    args = command_args(command)
    if not _tool_available(args, environment.cwd, environment.env):
        log.write(redactor.redact(f"ツールが見つかりません: {args[0]}\n"))
        return "skipped", None, False, False
    log.write(redactor.redact(f"$ {command}\n"))
    log.flush()
    redactor = redactor.stream()
    process: subprocess.Popen[bytes] | None = None
    selector = selectors.DefaultSelector()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending: list[str] = []
    deadline = time.monotonic() + timeout
    timed_out = False
    browser_missing = False
    webserver_failed = False
    try:
        # 起動してから変数に入るまでの間に割り込まれると、子を停止できなくなる。
        with defer_signals():
            process = subprocess.Popen(
                args,
                cwd=environment.cwd,
                env=environment.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        assert process.stdout is not None
        output = process.stdout
        selector.register(output, selectors.EVENT_READ)
        while selector.get_map():
            _check_cancel(cancel)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if not selector.select(min(remaining, 0.2)):
                continue
            chunk = os.read(output.fileno(), 4096)
            if not chunk:
                selector.unregister(output)
                continue
            chunk_browser_missing, chunk_webserver_failed = _write_complete_lines(
                pending, decoder.decode(chunk), log, redactor
            )
            browser_missing = browser_missing or chunk_browser_missing
            webserver_failed = webserver_failed or chunk_webserver_failed
        # 出力が閉じても本体が動いていれば、期限まで待つ。
        if timed_out or not _wait_until(process, deadline, cancel):
            timed_out = True
            _stop_process(process)
        rest = "".join(pending) + decoder.decode(b"", final=True)
        if rest:
            if "config.webServer" in rest:
                webserver_failed = True
            log.write(redactor.feed_line(rest))
        if timed_out:
            log.write("タイムアウトしました\n")
    except BaseException:
        if process is not None:
            run_shielded(partial(_stop_process, process))
        raise
    finally:
        selector.close()
        if process is not None and process.stdout is not None:
            process.stdout.close()
    return (
        "timeout" if timed_out else "success" if process.returncode == 0 else "failed",
        process.returncode,
        browser_missing,
        webserver_failed,
    )


def _safe_log_name(name: str) -> str:
    return "".join(char if char.isalnum() or char in "-_." else "__" for char in name) + ".log"


def _expand_command(command: str, template: dict[str, str]) -> str:
    for key, value in template.items():
        command = command.replace("{" + key + "}", shlex.quote(value))
    return command


def _record_playwright_diagnostics(
    job: Job,
    result: dict[str, object],
    log: TextIO,
    browser_missing: bool,
    webserver_failed: bool,
) -> None:
    status = result["status"]
    if job.kind == "e2e" and status == "failed" and browser_missing:
        log.write(
            "Playwright のブラウザが未導入です。"
            "setup で npx playwright install chromium を指定してください。\n"
        )
    if job.kind == "e2e" and status in {"failed", "timeout"} and webserver_failed:
        result["hint"] = (
            "webServer 起動失敗の場合は DB 等の依存サービスを before フックで起動してください"
        )


def _run_job(
    job: Job,
    context: _JobContext,
    forced_skip: str | None = None,
) -> dict[str, object]:
    start = time.monotonic()
    redactor = context.redactor
    log_name = f"{job.kind}:{job.name}" if job.kind in {"before", "after"} else job.name
    log_path = context.run_dir / _safe_log_name(log_name)
    result: dict[str, object] = {
        "name": job.name,
        "kind": job.kind,
        "stage": job.stage,
        "status": "skipped",
        "exit_code": None,
        "duration": 0.0,
        "log_path": str(log_path),
        "allow_failure": job.allow_failure,
    }
    if job.kind in {"before", "after"}:
        result["phase"] = job.kind
    with log_path.open("w", encoding="utf-8") as log:
        if forced_skip or job.skip or job.needs_services:
            reason = forced_skip or (
                (job.skip_reason or "設定によりスキップしました")
                if job.skip
                else job.skip_reason or "外部サービスが必要なためスキップしました"
            )
            result["skip_reason"] = reason
            log.write(redactor.redact(reason + "\n"))
        else:
            cwd = (context.worktree / job.workdir).resolve()
            if not cwd.is_relative_to(context.worktree.resolve()) or not cwd.is_dir():
                result["status"] = "failed"
                log.write("workdir が worktree 内のディレクトリではありません\n")
            else:
                try:
                    environment = _CommandEnvironment(cwd, _child_env(job))
                    for command in job.run:
                        if context.template:
                            command = _expand_command(command, context.template)
                        remaining = job.timeout - (time.monotonic() - start)
                        if remaining <= 0:
                            result["status"] = "timeout"
                            log.write("タイムアウトしました\n")
                            break
                        status, code, browser_missing, webserver_failed = _execute(
                            command, environment, remaining, log, redactor, context.cancel
                        )
                        result["status"], result["exit_code"] = status, code
                        _record_playwright_diagnostics(
                            job, result, log, browser_missing, webserver_failed
                        )
                        if status != "success":
                            break
                except ValueError as error:
                    result["status"] = "failed"
                    log.write(redactor.redact(f"設定エラー: {error}\n"))
                except OSError as error:
                    result["status"] = "failed"
                    log.write(redactor.redact(f"実行エラー: {error}\n"))
    result["duration"] = round(time.monotonic() - start, 3)
    return result


def _summary(result: dict[str, object], redactor: Redactor) -> str:
    lines = [
        f"# local-ci: {result['repo']}",
        "",
        f"- ref: `{result['ref']}`",
        f"- SHA: `{result['sha']}`",
        f"- config_source: `{result['config_source']}`",
        f"- 結果: **{result['status']}**",
        "",
        "## ステージ別",
        "",
        "| ステージ | 結果 | ジョブ | 成功 | 失敗 | スキップ | スキップ理由 |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for entry in result.get("stages") or stage_summary(result["jobs"]):
        reasons = " / ".join(entry["skip_reasons"]) or "-"
        lines.append(
            f"| {entry['stage']} | {entry['status']} | {entry['jobs']} | {entry['success']} "
            f"| {entry['failed']} | {entry['skipped']} | {reasons} |"
        )
    lines.extend(
        [
            "",
            "## ジョブ",
            "",
            "| ジョブ | ステージ | 種類 | 結果 | 秒 | ログ |",
            "|---|---|---|---|---:|---|",
        ]
    )
    before = [hook for hook in result["hooks"] if hook["phase"] == "before"]
    after = [hook for hook in result["hooks"] if hook["phase"] == "after"]
    hints = []
    for job in [*before, *result["jobs"], *after]:
        status = (
            "failed (allowed)"
            if job["status"] == "failed" and job["allow_failure"]
            else job["status"]
        )
        cells = [
            job["name"],
            job.get("stage", job["kind"]),
            job["kind"],
            status,
            job["duration"],
            f"`{job['log_path']}`",
        ]
        lines.append("| " + " | ".join(str(cell) for cell in cells) + " |")
        if job.get("hint"):
            hints.append(str(job["hint"]))
    lines.extend(["", *hints])
    return redactor.redact("\n".join(lines) + "\n")


def _progress(job: Job, result: dict[str, object] | None, context: _JobContext) -> None:
    if context.quiet:
        return
    repo = context.progress_name
    prefix = f"[local-ci] {repo}: " if repo else "[local-ci] "
    if result is None:
        message = f"{prefix}▶ {job.name}"
    else:
        status = result["status"]
        symbol = "-" if status == "skipped" else "✓" if status == "success" else "✗"
        suffix = " failed (allowed)" if status == "failed" and job.allow_failure else ""
        message = f"{prefix}{symbol} {job.name} ({result['duration']:.1f}s){suffix}"
    print(context.redactor.redact(message), file=sys.stderr, flush=True)


def _planned_job(job: Job, worktree: Path) -> dict[str, object]:
    reason = None
    if job.skip:
        reason = job.skip_reason or "設定によりスキップします"
    elif job.needs_services:
        reason = job.skip_reason or "外部サービスが必要なためスキップします"
    else:
        cwd = (worktree / job.workdir).resolve()
        if cwd.is_relative_to(worktree.resolve()) and cwd.is_dir():
            try:
                env = _child_env(job)
            except ValueError:
                env = dict(os.environ)
            for command in job.run:
                args = command_args(command)
                if not _tool_available(args, cwd, env):
                    reason = f"ツールが見つかりません: {args[0]}"
                    break
    return {
        "name": job.name,
        "kind": job.kind,
        "stage": job.stage,
        "workdir": job.workdir,
        "run": job.run,
        "skip": reason is not None,
        "skip_reason": reason,
    }


def _registered(repo: Path, worktree: Path) -> bool:
    listing = git(repo, "worktree", "list", "--porcelain", detached=True)
    return f"worktree {worktree}" in listing.splitlines()


def _make_directories_writable(root: Path) -> None:
    """削除に必要なディレクトリだけを書き込み可にする。リンク先はたどらない。

    ファイルは変えない。共有キャッシュへのハードリンクだと、キャッシュ側の権限も変わる。
    """
    os.chmod(root, 0o700)
    for directory, names, _ in os.walk(root, followlinks=False):
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)


def _unregister_worktree(repo: Path, path: Path) -> None:
    # 端末の Ctrl-C は同じグループの全プロセスに届くため、別セッションで起動する。
    git(
        repo,
        "worktree",
        "remove",
        "--force",
        "--force",
        "--",
        str(path),
        timeout=_REMOVE_TIMEOUT_SECONDS,
        detached=True,
    )


def _remove_worktree(repo: Path, worktree: Path, redactor: Redactor) -> None:
    """自分が作った worktree だけを登録ごと削除する。失敗は警告し、例外にしない。

    git worktree prune は、利用者の登録まで消し得るので使わない。
    """
    first_error: str | None = None
    for delay in _REMOVE_DELAYS:
        time.sleep(delay)
        try:
            root = (home() / "worktrees").resolve()
            path = worktree.parent.resolve() / worktree.name
            if path == root or not path.is_relative_to(root):
                raise OSError(f"worktrees の外のため削除しません: {path}")
            # ジョブが worktree をリンクやファイルに置き換えた場合は、それだけを消す。
            # chmod すると、リンク先やハードリンク元の権限まで変わる。
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                path.unlink()
            if not path.exists() and not _registered(repo, path):
                return
            try:
                _unregister_worktree(repo, path)
            except (OSError, subprocess.SubprocessError) as error:
                first_error = first_error or str(error)
            if path.exists():
                _make_directories_writable(path)
                shutil.rmtree(path)
            if _registered(repo, path):
                _unregister_worktree(repo, path)
            if not path.exists():
                return
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            first_error = first_error or str(error)
    print(
        redactor.redact(f"警告: worktree を削除できません: {worktree}: {first_error}"),
        file=sys.stderr,
    )


def plan(repo: Path, ref: str | None = None) -> dict[str, object]:
    repo = Path(git(repo.expanduser().resolve(), "rev-parse", "--show-toplevel"))
    sha, label = resolve_sha(repo, ref)
    root = home()
    (root / "worktrees").mkdir(parents=True, exist_ok=True)
    redactor = Redactor()
    temp = tempfile.TemporaryDirectory(
        prefix="plan-", dir=root / "worktrees", ignore_cleanup_errors=True
    )
    worktree = Path(temp.name) / "source"

    def clean_up() -> None:
        _remove_worktree(repo, worktree, redactor)
        temp.cleanup()

    try:
        git(repo, "worktree", "add", "--detach", "--", str(worktree), sha)
        config = load_config(worktree, root / "repos" / f"{repo_name(repo)}.yml")
        jobs = list(config.jobs)
        if config.setup:
            jobs.insert(0, Job("setup", config.setup, "setup"))
        result = {
            "repo": repo_name(repo),
            "ref": label,
            "sha": sha,
            "config_source": config.source,
            "fail_fast": config.fail_fast,
            "jobs": [_planned_job(job, worktree) for job in jobs],
            "before": [_planned_job(job, worktree) for job in config.before],
            "after": [_planned_job(job, worktree) for job in config.after],
        }
        masked: dict[str, object] = redactor.redact_data(result, preserve_keys=RESULT_KEYS)
        return masked
    finally:
        run_shielded(clean_up)


def _select_jobs(config: Config, options: _RunOptions) -> list[Job]:
    only, skip, stages = options.only, options.skip, options.stages
    selected = [
        job
        for job in config.jobs
        if job.kind != "setup"
        if (only is None or job.kind in only) and (skip is None or job.kind not in skip)
        if stages is None or job.stage in stages
    ]
    jobs = [
        job
        for job in config.jobs
        if (job.kind != "setup" and job in selected)
        or (
            job.kind == "setup"
            and (skip is None or "setup" not in skip)
            and (selected or (only is None and stages is None) or (only and "setup" in only))
        )
    ]
    if not jobs:
        raise NoJobsError("実行対象のジョブが見つかりません")
    return jobs


def _run_before(
    hooks: list[Job], context: _JobContext, results: list[dict[str, object]]
) -> str | None:
    forced_skip = None
    for hook in hooks:
        _check_cancel(context.cancel)
        _progress(hook, None, context)
        hook_result = _run_job(hook, context, forced_skip)
        results.append(hook_result)
        _progress(hook, hook_result, context)
        if hook_result["status"] != "success":
            forced_skip = "before フックが失敗したためスキップしました"
    return forced_skip


def _run_jobs(
    jobs: list[Job],
    context: _JobContext,
    reporter: "Reporter",
    result: dict[str, object],
    before_skip: str | None,
) -> None:
    failed_stage: str | None = None
    for job in jobs:
        _check_cancel(context.cancel)
        reporter.status(job.name, "pending", "ジョブを実行中")
        _progress(job, None, context)
        forced_skip = before_skip
        if (
            forced_skip is None
            and failed_stage is not None
            and STAGE_ORDER.get(job.stage, 99) > STAGE_ORDER.get(failed_stage, 99)
        ):
            forced_skip = f"前のステージ {failed_stage} が失敗したためスキップしました（fail_fast）"
        job_result = _run_job(job, context, forced_skip)
        result["jobs"].append(job_result)
        if (
            result["fail_fast"]
            and failed_stage is None
            and job_result["status"] in FAILED
            and not job.allow_failure
        ):
            failed_stage = job.stage
        _progress(job, job_result, context)
        state = (
            "success"
            if job_result["status"] in {"success", "skipped"} or job.allow_failure
            else "failure"
        )
        reporter.status(job.name, state, f"ジョブ結果: {job_result['status']}")
    result["status"] = (
        "failure"
        if before_skip is not None
        or any(
            job["status"] in {"failed", "timeout"} and not job["allow_failure"]
            for job in result["jobs"]
        )
        else "success"
    )


def _run_after(hooks: list[Job], context: _JobContext, results: list[dict[str, object]]) -> None:
    for hook in hooks:
        _progress(hook, None, context)
        try:
            hook_result = _run_job(hook, context)
            results.append(hook_result)
            _progress(hook, hook_result, context)
        except Exception as error:
            results.append(
                {
                    "name": hook.name,
                    "kind": "after",
                    "phase": "after",
                    "status": "failed",
                    "exit_code": None,
                    "duration": 0.0,
                    "log_path": str(context.run_dir / _safe_log_name(f"after:{hook.name}")),
                    "allow_failure": False,
                    "error": context.redactor.redact(str(error)),
                }
            )


def _run_configured_jobs(
    config: Config,
    jobs: list[Job],
    context: _JobContext,
    reporter: "Reporter",
    result: dict[str, object],
) -> None:
    try:
        before_skip = _run_before(config.before, context, result["hooks"])
        _run_jobs(jobs, context, reporter, result, before_skip)
    finally:
        result["stages"] = stage_summary(result["jobs"])
        # SIGTERM / SIGHUP は after を終えてから扱う。Ctrl-C は長い after を打ち切れる。
        with defer_signals(signal.SIGTERM, signal.SIGHUP):
            _run_after(config.after, replace(context, cancel=None), result["hooks"])


def _run_paths(repo: Path, sha: str) -> tuple[Path, Path, Path]:
    short = sha[:7]
    stamp = datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S")
    unique = datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S-%f")
    root = home()
    run_dir = root / "runs" / repo_name(repo) / f"{stamp}-{short}"
    if run_dir.exists():
        run_dir = root / "runs" / repo_name(repo) / f"{unique}-{short}"
    worktree = root / "worktrees" / f"{repo_name(repo)}-{short}-{unique}"
    run_dir.mkdir(parents=True)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    return root, run_dir, worktree


def run(
    repo: Path, ref: str | None = None, pr: int | None = None, *args, **kwargs
) -> dict[str, object]:
    """ref の専用 worktree でジョブを実行する。

    config_path を指定すると、ref の .local-ci.yml や外部設定の代わりにその設定を使う。

    stages を指定すると、その段階（static・unit・api・e2e）のジョブと setup だけを実行する。
    fail_fast（None なら設定の fail_fast）が真なら、許可されていない失敗が出た段階より
    後の段階のジョブを理由付きでスキップする。同じ段階の残りのジョブは実行する。

    cancel がセットされると、実行中のジョブを止め、after を実行してから
    KeyboardInterrupt を送出する。
    ref_label を指定すると、結果の ref に解決前の名前を表示する（compare が SHA で実行するため）。
    """
    from local_ci.report import Reporter

    # 実行オプションは従来どおり位置引数でもキーワード引数でも受け取る。
    options = _RunOptions(*args, **kwargs)
    if options.stages is not None and (not options.stages or set(options.stages) - set(STAGES)):
        raise ValueError(f"stage は {', '.join(STAGES)} から指定してください")
    repo = repo.expanduser().resolve()
    repo = Path(git(repo, "rev-parse", "--show-toplevel"))
    _check_cancel(options.cancel)
    sha, label = resolve_sha(repo, ref, pr)
    label = options.ref_label or label
    root, run_dir, worktree = _run_paths(repo, sha)
    redactor = Redactor()
    result: dict[str, object] = {
        "repo": repo_name(repo),
        "ref": label,
        "sha": sha,
        "pr": pr,
        "status": "error",
        "jobs": [],
        "hooks": [],
        "config_source": "auto",
    }
    reporter: Reporter | None = None
    notice: tuple[str, str] | None = None

    def finalize() -> None:
        try:
            data = redactor.redact_data(result, preserve_keys=RESULT_KEYS)
            atomic_write_text(
                run_dir / "result.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            )
            atomic_write_text(run_dir / "summary.md", _summary(result, redactor))
        finally:
            if not options.keep_worktree:
                _remove_worktree(repo, worktree, redactor)

    try:
        _check_cancel(options.cancel)
        git(repo, "worktree", "add", "--detach", "--", str(worktree), sha)
        _check_cancel(options.cancel)
        config = load_config(
            worktree, root / "repos" / f"{repo_name(repo)}.yml", options.config_path
        )
        result["config_source"] = config.source
        template = {
            "repo": repo_name(repo),
            "sha": sha,
            "short_sha": sha[:7],
            "worktree": str(worktree),
        }
        jobs = _select_jobs(config, options)
        reporter = Reporter(repo, sha, pr, options.report, options.dry_run_report, redactor)
        reporter.status("overall", "pending", "local-ci を実行中")
        if config.setup and (options.skip is None or "setup" not in options.skip):
            jobs.insert(0, Job("setup", config.setup, "setup"))
        context = _JobContext(
            worktree,
            run_dir,
            redactor,
            template,
            progress_name=repo_name(repo) if options.progress_repo else None,
            quiet=options.quiet,
            cancel=options.cancel,
        )
        result["fail_fast"] = config.fail_fast if options.fail_fast is None else options.fail_fast
        _run_configured_jobs(config, jobs, context, reporter, result)
        reporter.status("overall", result["status"], f"local-ci: {result['status']}")
        reporter.comment(result, run_dir)
    except KeyboardInterrupt:
        # 成否が決まった後の中断では、実際の結果を上書きしない。
        if result["status"] in _COMPLETED:
            notice = (str(result["status"]), f"local-ci: {result['status']}")
        else:
            result["status"] = "interrupted"
            notice = ("error", "local-ci は中断されました")
        raise
    except Exception as error:
        result["error"] = redactor.redact(str(error))
        notice = ("error", "local-ci の実行エラー")
        raise
    finally:
        # launchd は SIGTERM の 20 秒後に SIGKILL を送る。手元の後始末を先に終え、
        # 時間のかかり得る GitHub 報告は最後にする。
        try:
            run_shielded(finalize)
        finally:
            if reporter is not None and notice is not None:
                reporter.status("overall", *notice)
    result["run_dir"] = str(run_dir)
    return result
