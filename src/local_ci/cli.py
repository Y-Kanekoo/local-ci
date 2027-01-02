"""コマンドライン操作。"""

import argparse
import fnmatch
import json
import os
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from local_ci import compare as compare_module
from local_ci import gate_report as gate_report_module
from local_ci import notify
from local_ci.config import STAGES, parse_stages
from local_ci.process import (
    TERMINATION_SIGNALS,
    SignalHandler,
    atomic_write_text,
    defer_signals,
    fetch_commit,
    gh,
    restore_signals,
    run_shielded,
    validate_fetch_ref,
)
from local_ci.runner import NoJobsError, home, plan, run
from local_ci.security import Redactor


@contextmanager
def _signals_as_interrupt() -> Iterator[None]:
    """終了シグナルを KeyboardInterrupt に変え、後始末のあとで最初のシグナルにより終了する。"""
    received: list[int] = []
    previous: dict[signal.Signals, SignalHandler] = {}
    interrupt: KeyboardInterrupt | None = None

    def handler(signum: int, _frame: object) -> None:
        first = not received
        received.append(signum)
        # 2 回目以降の SIGTERM / SIGHUP は無視する。Ctrl-C は長い after を打ち切れる。
        if first or signum == signal.SIGINT:
            raise KeyboardInterrupt

    try:
        if threading.current_thread() is threading.main_thread():
            for item in TERMINATION_SIGNALS:
                current = signal.getsignal(item)
                # 無視（nohup）や、呼び出し元が設定したハンドラは変えない。
                if current in (signal.SIG_DFL, signal.default_int_handler):
                    previous[item] = current
                    signal.signal(item, handler)
        yield
    except KeyboardInterrupt as error:
        interrupt = error
    finally:
        try:
            restore_signals(previous)
        except KeyboardInterrupt as error:
            interrupt = interrupt or error
    if received and received[0] != signal.SIGINT:
        for stream in (sys.stdout, sys.stderr):
            with suppress(OSError, ValueError):
                stream.flush()
        os.kill(os.getpid(), received[0])
    if interrupt is not None:
        raise interrupt


def _global_config() -> dict[str, object]:
    path = home() / "config.yml"
    if not path.exists():
        return {}
    value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(value, dict):
        raise ValueError("グローバル設定はマッピングで指定してください")
    return value


def _patterns(value: object) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def scan_repos(
    root: Path, include: list[str] | None = None, exclude: list[str] | None = None
) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f"ルートディレクトリが見つかりません: {root}")
    found = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not (child / ".git").is_dir():
            continue
        if include and not any(fnmatch.fnmatch(child.name, pattern) for pattern in include):
            continue
        if exclude and any(fnmatch.fnmatch(child.name, pattern) for pattern in exclude):
            continue
        found.append(child)
    return found


def _publish(
    results: list[dict[str, object]],
    args: argparse.Namespace,
    config: dict[str, object],
    latest: bool = False,
) -> dict[str, object]:
    """集計結果をファイルと Discord に出力する。送信失敗は警告のみ。"""
    summary = notify.aggregate(results)
    redactor = Redactor()
    paths = []
    if latest:
        paths += [home() / "summary" / "latest.md", home() / "summary" / "latest.json"]
    output = getattr(args, "output", None) or config.get("output")
    if output:
        paths.append(Path(str(output)))
    for path in paths:
        written = notify.write_output(path, summary, redactor)
        if not getattr(args, "quiet", False):
            print(redactor.redact(f"集計を書き出しました: {written}"), file=sys.stderr)
    if getattr(args, "discord", False) or config.get("discord") is True:
        env_name = str(config.get("discord_webhook_env") or notify.DEFAULT_WEBHOOK_ENV)
        try:
            notify.send_discord(summary, env_name, redactor)
            if not getattr(args, "quiet", False):
                print("Discord に送信しました", file=sys.stderr)
        except (OSError, ValueError) as error:
            print(redactor.redact(f"警告: {error}"), file=sys.stderr)
    return summary


def _error_result(name: str, error: Exception) -> dict[str, object]:
    return {"repo": name, "status": "error", "error": Redactor().redact(str(error)), "jobs": []}


def _run_all(args: argparse.Namespace) -> int:
    config = _global_config()
    root = Path(args.root or config.get("root") or "~/Projects").expanduser()
    include = args.include or _patterns(config.get("include"))
    exclude = args.exclude or _patterns(config.get("exclude"))
    report = args.report or str(config.get("report", "none"))
    workers = args.jobs or int(config.get("jobs", 1))
    if workers < 1:
        raise ValueError("--jobs は 1 以上を指定してください")
    repos = scan_repos(root, include, exclude)
    stages = parse_stages(args.stage)
    fail_fast = True if args.fail_fast else None
    results = []
    cancel = threading.Event()
    executor = ThreadPoolExecutor(max_workers=workers)

    def stop() -> None:
        cancel.set()
        executor.shutdown(wait=True, cancel_futures=True)

    try:
        futures = {
            executor.submit(
                run,
                repo,
                report=report,
                quiet=args.quiet,
                progress_repo=True,
                stages=stages,
                fail_fast=fail_fast,
                cancel=cancel,
            ): repo
            for repo in repos
        }
        for future in as_completed(futures):
            repo = futures[future]
            try:
                results.append(future.result())
            except Exception as error:
                results.append(_error_result(repo.name, error))
                print(Redactor().redact(f"警告: {repo.name}: {error}"), file=sys.stderr)
    finally:
        # 中断時は待機中を始めず、実行中は止めて after が終わるまで待つ。集計は出さない。
        run_shielded(stop)
    summary = _publish(results, args, config, latest=True)
    print(Redactor().redact(notify.render_markdown(summary)), end="")
    return 0 if summary["status"] == "success" else 1


def _write_state(path: Path, state: dict[str, str]) -> None:
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n", 0o600)


def _load_state(path: Path) -> dict[str, str]:
    """watch の記録を読む。壊れていれば退避し、使える項目だけで続行する。

    読み取りや退避に失敗したら OSError にし、元のファイルは変えない。
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        data = None
    entries = data if isinstance(data, dict) else {}
    state = {
        key: value
        for key, value in entries.items()
        if isinstance(key, str) and isinstance(value, str)
    }
    if isinstance(data, dict) and len(state) == len(data):
        return state
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.name}.corrupt-{stamp}")
    with defer_signals():
        created = False
        try:
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            created = True
            with os.fdopen(fd, "wb") as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
        except BaseException:
            if created:
                backup.unlink(missing_ok=True)
            raise
        # 複製が残ってから置き換えるので、state.json がない瞬間はできない。
        _write_state(path, state)
    message = (
        f"警告: {path} が壊れていたため {backup.name} に退避し、{len(state)} 件を引き継ぎました。"
        "記録を失った PR とブランチは、もう一度実行します"
    )
    print(Redactor().redact(message), file=sys.stderr)
    return state


def _watch_target(
    repo: Path,
    key: str,
    sha: str,
    label: str,
    state: dict[str, str],
    state_path: Path,
    **run_args: Any,
) -> dict[str, object]:
    """1 つの PR またはブランチを実行し、再試行しても変わらない結果だけを記録する。"""
    try:
        result = run(repo, **run_args)
        print(Redactor().redact(f"{repo.name} {label}: {result['status']}"))
    except Exception as error:
        print(Redactor().redact(f"警告: {key}: {error}"), file=sys.stderr)
        result = _error_result(repo.name, error)
        if not isinstance(error, NoJobsError):
            return result
    state[key] = sha
    _write_state(state_path, state)
    return result


def _watch_repo(
    repo: Path,
    branches: list[str],
    report: str,
    state: dict[str, str],
    state_path: Path,
) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    try:
        prs = json.loads(gh(repo, "pr", "list", "--json", "number,headRefOid,headRefName"))
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        print(
            Redactor().redact(f"警告: {repo.name} の PR 取得に失敗: {error}"),
            file=sys.stderr,
        )
        prs = []
    for pr in prs:
        key, sha = f"{repo}:pr:{pr['number']}", pr["headRefOid"]
        if state.get(key) == sha:
            continue
        label = f"PR #{pr['number']}"
        target = {"pr": pr["number"], "report": report}
        results.append(_watch_target(repo, key, sha, label, state, state_path, **target))
    for branch in branches:
        try:
            sha = fetch_commit(repo, branch)
        except (OSError, subprocess.SubprocessError) as error:
            print(
                Redactor().redact(f"警告: {repo.name} の {branch} を取得できません: {error}"),
                file=sys.stderr,
            )
            continue
        key = f"{repo}:branch:{branch}"
        if state.get(key) == sha:
            continue
        target = {"ref": sha, "report": report}
        results.append(_watch_target(repo, key, sha, branch, state, state_path, **target))
    return results


def _watch(args: argparse.Namespace) -> int:
    import time

    config = _global_config()
    # 設定の誤りなので、どのリポジトリや PR にも触れる前に失敗させる。
    branches = [
        validate_fetch_ref(branch) for branch in args.branches or _patterns(config.get("branches"))
    ]
    root = Path(args.root or config.get("root") or "~/Projects").expanduser()
    configured = config.get("watch_repos")
    if configured:
        repos = [Path(item).expanduser().resolve() for item in configured]
    else:
        repos = scan_repos(root, _patterns(config.get("include")), _patterns(config.get("exclude")))
    state_path = home() / "state.json"
    state = _load_state(state_path)
    report = args.report or str(config.get("report", "none"))
    while True:
        cycle: list[dict[str, object]] = []
        for repo in repos:
            if not (repo / ".git").exists():
                continue
            cycle.extend(_watch_repo(repo, branches, report, state, state_path))
        if cycle:
            _publish(cycle, args, config, latest=True)
        if args.once:
            return 0
        time.sleep(args.interval)


def _plist(command: str, interval: int) -> bytes:
    executable = shutil.which("local-ci") or str(Path(sys.argv[0]).resolve())
    args = shlex.split(command)
    if not args:
        raise ValueError("--command が空です")
    paths = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".local" / "bin"),
        "/usr/bin",
        "/bin",
        str(Path(executable).parent),
    ]
    payload = {
        "Label": "io.github.y-kanekoo.local-ci",
        "ProgramArguments": [executable, *args],
        "StartInterval": interval,
        "RunAtLoad": False,
        "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(paths)), "HOME": str(Path.home())},
        "StandardOutPath": str(home() / "launchd.log"),
        "StandardErrorPath": str(home() / "launchd-error.log"),
    }
    return plistlib.dumps(payload, sort_keys=False)


def _launchd(args: argparse.Namespace) -> int:
    path = Path.home() / "Library" / "LaunchAgents" / "io.github.y-kanekoo.local-ci.plist"
    if args.action == "install":
        if args.interval <= 0:
            raise ValueError("--interval は正の整数で指定してください")
        data = _plist(args.launch_command, args.interval)
        if args.print_plist:
            sys.stdout.buffer.write(data)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            print(f"作成しました: {path}")
            print(f"有効化: launchctl bootstrap gui/$(id -u) {shlex.quote(str(path))}")
            print(f"無効化: launchctl bootout gui/$(id -u) {shlex.quote(str(path))}")
    else:
        print(f"先に無効化してください: launchctl bootout gui/$(id -u) {shlex.quote(str(path))}")
        path.unlink(missing_ok=True)
        print(f"削除しました: {path}")
    return 0


def _output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output", help="集計の出力先（.json なら JSON、それ以外は Markdown）")
    parser.add_argument(
        "--discord",
        action="store_true",
        help=f"環境変数 {notify.DEFAULT_WEBHOOK_ENV} の Discord Webhook に集計を送信",
    )


def _stage_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--stage",
        help=f"対象ステージをカンマ区切りで指定（{','.join(STAGES)}）。setup は自動で含む",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="失敗したステージより後を理由付きでスキップ（設定の fail_fast: true と同じ）",
    )


def _run_options(run_parser: argparse.ArgumentParser) -> None:
    run_parser.add_argument("repo", type=Path)
    ref_group = run_parser.add_mutually_exclusive_group()
    ref_group.add_argument("--ref")
    ref_group.add_argument("--pr", type=int)
    run_parser.add_argument("--only", help="対象 kind をカンマ区切りで指定")
    run_parser.add_argument("--skip", help="除外 kind をカンマ区切りで指定")
    run_parser.add_argument("--keep-worktree", action="store_true")
    run_parser.add_argument("--report", choices=["none", "status", "comment"], default="none")
    run_parser.add_argument("--dry-run-report", action="store_true")
    run_parser.add_argument("--quiet", action="store_true", help="進捗表示を抑制")
    _stage_options(run_parser)
    _output_options(run_parser)


def _gate_report_options(gate_parser: argparse.ArgumentParser) -> None:
    gate_parser.add_argument(
        "--repo",
        help="対象リポジトリ名またはパス（省略時はカレントリポジトリから推定）",
    )
    gate_parser.add_argument(
        "--run",
        dest="run_id",
        default="latest",
        help="対象 run ID（既定: latest）",
    )
    gate_parser.add_argument(
        "--expected-sha",
        help="期待する HEAD コミット SHA（不一致なら fail-closed で FAIL）",
    )
    gate_parser.add_argument(
        "--require-clean",
        action="store_true",
        help="dirty な作業ツリーでの実行を fail-closed で FAIL とする",
    )
    gate_parser.add_argument(
        "--require-check",
        dest="require_checks",
        action="append",
        default=[],
        help="必須チェック名（複数指定可。未存在または未合格なら FAIL）",
    )
    gate_parser.add_argument(
        "--output",
        type=Path,
        help="JSON のアトミック出力先（シンボリックリンクは拒否。省略時は標準出力）",
    )
    gate_parser.add_argument(
        "--pretty",
        action="store_true",
        help="整形 JSON で出力",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local-ci", description="Mac 上で CI を実行します")
    commands = parser.add_subparsers(dest="command", required=True)
    _run_options(commands.add_parser("run", help="専用 worktree で実行"))
    plan_parser = commands.add_parser("plan", help="ジョブの実行計画を表示")
    plan_parser.add_argument("repo", type=Path)
    plan_parser.add_argument("--ref")
    plan_parser.add_argument("--json", action="store_true")
    plan_parser.add_argument("--stage", help="表示するステージをカンマ区切りで指定")
    compare_parser = commands.add_parser(
        "compare", help="2つのコミットを同じ設定・段階ごとに実行して比べる（修正の前後比較）"
    )
    compare_parser.add_argument("repo", type=Path)
    compare_parser.add_argument("--base", required=True, help="比較元（修正前）の ref")
    compare_parser.add_argument("--head", default="HEAD", help="比較先（修正後）の ref")
    compare_parser.add_argument(
        "--config",
        type=Path,
        help="両方に当てる設定（既定: head の .local-ci.yml → LOCAL_CI_HOME/repos/<name>.yml）",
    )
    compare_parser.add_argument(
        "--stage", help=f"対象ステージをカンマ区切りで指定（{','.join(STAGES)}）"
    )
    compare_parser.add_argument("--json", action="store_true", help="JSON で表示")
    compare_parser.add_argument(
        "--output", help="比較結果の出力先（.json なら JSON、それ以外は Markdown）"
    )
    compare_parser.add_argument("--quiet", action="store_true", help="進捗表示を抑制")
    logs = commands.add_parser("logs", help="最新の結果を表示")
    logs.add_argument("repo")
    _gate_report_options(
        commands.add_parser(
            "gate-report",
            help="機械ゲート向けの決定的・0 トークン JSON 証跡を出力",
        )
    )
    all_parser = commands.add_parser("run-all", help="複数リポジトリを実行")
    all_parser.add_argument("--root")
    all_parser.add_argument("--include", action="append")
    all_parser.add_argument("--exclude", action="append")
    all_parser.add_argument("--jobs", type=int)
    all_parser.add_argument("--report", choices=["none", "status", "comment"])
    all_parser.add_argument("--quiet", action="store_true", help="進捗表示を抑制")
    _stage_options(all_parser)
    _output_options(all_parser)
    watch = commands.add_parser("watch", help="PR とブランチの新コミットを監視")
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--root")
    watch.add_argument("--branches", action="append")
    watch.add_argument("--report", choices=["none", "status", "comment"])
    watch.add_argument("--interval", type=int, default=900)
    watch.add_argument("--quiet", action="store_true", help="進捗表示を抑制")
    _output_options(watch)
    launchd = commands.add_parser("launchd", help="launchd 設定を出力・作成")
    launchd_sub = launchd.add_subparsers(dest="action", required=True)
    install = launchd_sub.add_parser("install")
    install.add_argument("--interval", type=int, default=900)
    install.add_argument("--command", dest="launch_command", default="watch --once")
    install.add_argument("--print", dest="print_plist", action="store_true")
    launchd_sub.add_parser("uninstall")
    cron = commands.add_parser("cron", help="cron 設定を表示")
    cron_sub = cron.add_subparsers(dest="action", required=True)
    cron_sub.add_parser("print")
    return parser


def _run_command(args: argparse.Namespace) -> int:
    only = set(args.only.split(",")) if args.only else None
    skip = set(args.skip.split(",")) if args.skip else None
    result = run(
        args.repo,
        args.ref,
        args.pr,
        only,
        skip,
        args.keep_worktree,
        args.report,
        args.dry_run_report,
        args.quiet,
        stages=parse_stages(args.stage),
        fail_fast=True if args.fail_fast else None,
    )
    print(Redactor().redact(f"{result['repo']}: {result['status']} ({result['run_dir']})"))
    if args.output or args.discord:
        _publish([result], args, _global_config())
    return 0 if result["status"] == "success" else 1


def _plan_command(args: argparse.Namespace) -> int:
    result = plan(args.repo, args.ref)
    stages = parse_stages(args.stage)
    if stages is not None:
        result["jobs"] = [
            job for job in result["jobs"] if job["stage"] in stages or job["stage"] == "setup"
        ]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result['repo']} ({result['ref']}, {result['sha'][:7]})")
        print(f"config_source: {result['config_source']}")
        print(f"fail_fast: {str(result['fail_fast']).lower()}")
        for phase in ("before", "jobs", "after"):
            for job in result[phase]:
                reason = f" [skip: {job['skip_reason']}]" if job["skip"] else ""
                print(
                    f"{job['name']} | {job['kind']} | {job['workdir']} | "
                    f"{' ; '.join(job['run'])} | stage={job['stage']}{reason}"
                )
    return 0


def _compare_command(args: argparse.Namespace) -> int:
    comparison = compare_module.compare(
        args.repo,
        args.base,
        args.head,
        options=compare_module.CompareOptions(
            config_path=args.config,
            stages=parse_stages(args.stage),
            quiet=args.quiet,
        ),
    )
    redactor = Redactor()
    if args.output:
        written = compare_module.write_output(Path(args.output), comparison, redactor)
        print(redactor.redact(f"比較結果を書き出しました: {written}"), file=sys.stderr)
    if args.json:
        data = compare_module.redact_comparison(comparison, redactor)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(redactor.redact(compare_module.render_markdown(comparison)), end="")
    return 0 if comparison["status"] == "ok" else 1


def _logs_command(args: argparse.Namespace) -> int:
    root = home() / "runs" / Path(args.repo).name
    dirs = (
        sorted((item for item in root.iterdir() if item.is_dir()), reverse=True)
        if root.exists()
        else []
    )
    if not dirs:
        raise ValueError("実行結果が見つかりません")
    print((dirs[0] / "summary.md").read_text(encoding="utf-8"))
    return 0


def _gate_report_command(args: argparse.Namespace) -> int:
    options = gate_report_module.GateReportOptions(
        repo=args.repo,
        run_id=args.run_id,
        expected_sha=args.expected_sha,
        require_clean=args.require_clean,
        require_checks=tuple(args.require_checks),
    )
    report = gate_report_module.build_gate_report(options)
    payload = gate_report_module.serialize_gate_report(report, pretty=args.pretty)
    if args.output is not None:
        gate_report_module.write_gate_report_atomic(args.output, payload)
    else:
        sys.stdout.write(payload)
    return 0 if report["verdict"] == "PASS" else 1


def _cron_command(_args: argparse.Namespace) -> int:
    executable = shutil.which("local-ci") or str(Path(sys.argv[0]).resolve())
    path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    print(f"*/15 * * * * PATH={path} {shlex.quote(executable)} watch --once")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    with _signals_as_interrupt():
        return _dispatch(args)
    return 1


def _dispatch(args: argparse.Namespace) -> int:
    try:
        handler = {
            "run": _run_command,
            "plan": _plan_command,
            "compare": _compare_command,
            "logs": _logs_command,
            "gate-report": _gate_report_command,
            "run-all": _run_all,
            "watch": _watch,
            "launchd": _launchd,
            "cron": _cron_command,
        }.get(args.command)
        if handler is not None:
            return handler(args)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(Redactor().redact(f"エラー: {error}"), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
