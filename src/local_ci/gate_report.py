"""機械ゲート向けの決定的・0 トークン JSON 証跡エクスポーター（読み取り専用・fail-closed）。"""

from __future__ import annotations

import errno
import json
import math
import os
import secrets
import stat
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from local_ci.runner import git, home, repo_name
from local_ci.security import Redactor

SCHEMA_VERSION = 1
EPOCH_UTC = "1970-01-01T00:00:00Z"

_STATUS_MAP = {
    "success": "passed",
    "passed": "passed",
    "pass": "passed",
    "failed": "failed",
    "failure": "failed",
    "fail": "failed",
    "timeout": "failed",
    "error": "failed",
    "skipped": "skipped",
    "skip": "skipped",
}

_KNOWN_RUN_STATUSES = {"success", "failure", "error", "interrupted"}


@dataclass(frozen=True)
class GateReportOptions:
    repo: str | None = None
    run_id: str = "latest"
    expected_sha: str | None = None
    require_clean: bool = False
    require_checks: tuple[str, ...] = ()
    cwd: Path | None = None


@dataclass(frozen=True)
class _ReportFields:
    repo: str
    run_id: str
    head_sha: str | None = None
    branch: str | None = None
    dirty: bool | None = None
    timestamp_utc: str = EPOCH_UTC
    checks: tuple[dict[str, Any], ...] = ()


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"非有限の JSON 定数は許可されません: {token}")


def _is_safe_segment(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _format_epoch_utc(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(int(epoch_seconds), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _infer_repo_from_dir(directory: Path) -> tuple[str, bool]:
    resolved = directory.expanduser().resolve()
    try:
        top = Path(git(resolved, "rev-parse", "--show-toplevel"))
        name = repo_name(top)
    except (OSError, subprocess.CalledProcessError):
        name = repo_name(resolved)
    return name, _is_safe_segment(name)


def resolve_repo_name(repo_arg: str | None, cwd: Path | None = None) -> tuple[str, bool]:
    """リポジトリ名を解決し、(repo名, 妥当性) を返す。"""
    base_dir = cwd or Path.cwd()
    if repo_arg is None or repo_arg == ".":
        return _infer_repo_from_dir(base_dir)
    if not repo_arg or "\x00" in repo_arg:
        return "", False
    if ".." in Path(repo_arg).parts:
        return repo_arg, False
    if "/" not in repo_arg and "\\" not in repo_arg:
        return repo_arg, _is_safe_segment(repo_arg)
    candidate = Path(repo_arg).expanduser()
    if candidate.is_dir():
        return _infer_repo_from_dir(candidate)
    return repo_arg, False


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "通常ファイルではありません", str(path))
        return fd, st
    except Exception:
        os.close(fd)
        raise


def _check_safe_dir(path: Path) -> str | None:
    if path.is_symlink():
        return "symlink_rejected"
    if not path.is_dir():
        return "run_not_found"
    return None


def _select_latest_run(repo_dir: Path) -> tuple[Path | None, str, list[str]]:
    try:
        candidates = sorted(
            (entry for entry in repo_dir.iterdir() if entry.is_symlink() or entry.is_dir()),
            key=lambda entry: entry.name,
            reverse=True,
        )
    except OSError:
        return None, "", ["corrupt_run_metadata"]
    if not candidates:
        return None, "", ["run_not_found"]
    selected = candidates[0]
    if selected.is_symlink():
        return None, selected.name, ["symlink_rejected"]
    return selected, selected.name, []


def _select_run_dir(
    runs_home: Path, repo: str, requested_run: str
) -> tuple[Path | None, str, list[str]]:
    fallback_id = "" if requested_run == "latest" else requested_run
    runs_root = runs_home / "runs"
    if error := _check_safe_dir(runs_root):
        return None, fallback_id, [error]

    repo_dir = runs_root / repo
    if error := _check_safe_dir(repo_dir):
        return None, fallback_id, [error]

    if requested_run == "latest":
        return _select_latest_run(repo_dir)

    if not _is_safe_segment(requested_run):
        return None, requested_run, ["run_not_found"]
    selected = repo_dir / requested_run
    if error := _check_safe_dir(selected):
        return None, requested_run, [error]
    return selected, requested_run, []


def _read_metadata(run_dir: Path) -> tuple[dict[str, Any] | None, str, list[str]]:
    try:
        dir_ts = _format_epoch_utc(os.lstat(run_dir).st_mtime)
    except OSError:
        dir_ts = EPOCH_UTC

    result_path = run_dir / "result.json"
    if result_path.is_symlink():
        return None, dir_ts, ["symlink_rejected"]

    try:
        fd, st = _open_regular_nofollow(result_path)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return None, dir_ts, ["symlink_rejected"]
        return None, dir_ts, ["corrupt_run_metadata"]

    file_ts = _format_epoch_utc(st.st_mtime)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except (OSError, UnicodeDecodeError):
        return None, file_ts, ["corrupt_run_metadata"]

    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError:
        return None, file_ts, ["corrupt_run_metadata"]

    if not isinstance(parsed, dict):
        return None, file_ts, ["corrupt_run_metadata"]
    return parsed, file_ts, []


def _extract_head_sha(data: dict[str, Any]) -> tuple[str | None, bool]:
    for key in ("head_sha", "sha"):
        if key in data and data[key] is not None:
            value = data[key]
            if not isinstance(value, str):
                return None, False
            stripped = value.strip()
            return (stripped or None), True
    return None, True


def _extract_branch(data: dict[str, Any], head_sha: str | None) -> tuple[str | None, bool]:
    if "branch" in data:
        value = data["branch"]
        if value is None:
            return None, True
        if not isinstance(value, str):
            return None, False
        stripped = value.strip()
        return (stripped or None), True
    ref = data.get("ref")
    if ref is None:
        return None, True
    if not isinstance(ref, str):
        return None, False
    stripped = ref.strip()
    if not stripped or stripped == "HEAD" or stripped.startswith("PR #"):
        return None, True
    if head_sha is not None and stripped.lower() == head_sha.lower():
        return None, True
    return stripped, True


def _extract_dirty(data: dict[str, Any]) -> tuple[bool | None, bool]:
    if "dirty" not in data or data["dirty"] is None:
        return None, True
    value = data["dirty"]
    if isinstance(value, bool):
        return value, True
    return None, False


def _extract_timestamp_utc(data: dict[str, Any], fallback_utc: str) -> tuple[str, bool]:
    if "timestamp_utc" not in data or data["timestamp_utc"] is None:
        return fallback_utc, True
    raw = data["timestamp_utc"]
    if not isinstance(raw, str) or not raw.strip():
        return fallback_utc, False
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return fallback_utc, False
    if parsed.tzinfo is None:
        return fallback_utc, False
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z"), True


def _parse_duration_ms(entry: dict[str, Any]) -> tuple[int, bool]:
    if "duration_ms" in entry and entry["duration_ms"] is not None:
        val = entry["duration_ms"]
        if isinstance(val, bool) or not isinstance(val, int | float):
            return 0, False
        if not math.isfinite(val) or val < 0:
            return 0, False
        return int(round(val)), True
    if "duration" in entry and entry["duration"] is not None:
        val = entry["duration"]
        if isinstance(val, bool) or not isinstance(val, int | float):
            return 0, False
        if not math.isfinite(val) or val < 0:
            return 0, False
        return int(round(val * 1000)), True
    return 0, True


def _validate_log_path(
    raw_log: object, check_name: str, run_dir: Path
) -> tuple[str | None, str | None]:
    if raw_log is None:
        return None, None
    if not isinstance(raw_log, str):
        return None, "corrupt_run_metadata"
    if not raw_log:
        return None, None
    log_path = Path(raw_log)
    if log_path.is_absolute():
        candidate = log_path
    else:
        candidate = run_dir / log_path
        if ".." in log_path.parts or not candidate.resolve().is_relative_to(run_dir.resolve()):
            return raw_log, "corrupt_run_metadata"
    if candidate.is_symlink():
        return raw_log, "symlink_rejected"
    try:
        fd, _ = _open_regular_nofollow(candidate)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return raw_log, "symlink_rejected"
        return raw_log, f"missing_log:{check_name}"
    os.close(fd)
    return raw_log, None


def _parse_check(entry: object, run_dir: Path) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(entry, dict):
        return None, ["corrupt_run_metadata"]
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, ["corrupt_run_metadata"]
    raw_status = entry.get("status")
    if not isinstance(raw_status, str) or raw_status.lower() not in _STATUS_MAP:
        return None, ["corrupt_run_metadata"]
    status = _STATUS_MAP[raw_status.lower()]

    exit_code = entry.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        return None, ["corrupt_run_metadata"]

    duration_ms, duration_ok = _parse_duration_ms(entry)
    if not duration_ok:
        return None, ["corrupt_run_metadata"]

    log_path, log_reason = _validate_log_path(entry.get("log_path"), name, run_dir)
    reasons: list[str] = []
    if status == "passed" and exit_code is not None and exit_code != 0:
        reasons.append("corrupt_run_metadata")
    if log_reason is not None:
        reasons.append(log_reason)
    if status == "failed":
        reasons.append(f"check_failed:{name}")

    check = {
        "name": name,
        "status": status,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "log_path": log_path,
    }
    return check, reasons


def _parse_checks(data: dict[str, Any], run_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    raw_items: object = None
    if "jobs" in data:
        raw_items = data["jobs"]
    elif "checks" in data:
        raw_items = data["checks"]
    else:
        return [], ["corrupt_run_metadata"]

    if not isinstance(raw_items, list):
        return [], ["corrupt_run_metadata"]

    checks: list[dict[str, Any]] = []
    reasons: list[str] = []
    for entry in raw_items:
        check, item_reasons = _parse_check(entry, run_dir)
        reasons.extend(item_reasons)
        if check is not None:
            checks.append(check)

    checks.sort(
        key=lambda item: (str(item["name"]), str(item["status"]), str(item["log_path"] or ""))
    )
    return checks, reasons


def _summarize(checks: list[dict[str, Any]]) -> dict[str, int]:
    passed = sum(1 for item in checks if item["status"] == "passed")
    failed = sum(1 for item in checks if item["status"] == "failed")
    skipped = sum(1 for item in checks if item["status"] == "skipped")
    return {
        "total": len(checks),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
    }


def _run_status_reasons(run_status: object, summary: dict[str, int]) -> list[str]:
    reasons: list[str] = []
    if run_status is not None:
        if not isinstance(run_status, str) or run_status not in _KNOWN_RUN_STATUSES:
            reasons.append("corrupt_run_metadata")
        elif run_status == "failure" and summary["failed"] == 0:
            reasons.append("run_status:failure")
        elif run_status not in {"success", "failure"}:
            reasons.append(f"run_status:{run_status}")
    if summary["total"] == 0:
        reasons.append("no_checks_recorded")
    elif summary["failed"] == 0 and summary["passed"] == 0:
        reasons.append("no_checks_passed")
    return reasons


def _required_check_reasons(
    required_checks: tuple[str, ...], checks: list[dict[str, Any]]
) -> list[str]:
    passed_names = {str(item["name"]) for item in checks if item["status"] == "passed"}
    failed_names = {str(item["name"]) for item in checks if item["status"] == "failed"}
    return [
        f"missing_required_check:{required}"
        for required in sorted(set(required_checks))
        if required not in passed_names and required not in failed_names
    ]


def _evaluate_constraints(
    options: GateReportOptions,
    fields: _ReportFields,
    run_status: object,
) -> list[str]:
    checks = list(fields.checks)
    summary = _summarize(checks)
    reasons = _run_status_reasons(run_status, summary)

    if options.expected_sha is not None:
        expected = options.expected_sha.strip().lower()
        if not expected or fields.head_sha is None or fields.head_sha.strip().lower() != expected:
            reasons.append("sha_mismatch")

    if options.require_clean:
        if fields.dirty is True:
            reasons.append("dirty_worktree")
        elif fields.dirty is None:
            reasons.append("dirty_worktree_unknown")

    reasons.extend(_required_check_reasons(options.require_checks, checks))
    return reasons


def _redact_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [_redact_value(item, redactor) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item, redactor) for key, item in value.items()}
    return value


def _build_report_payload(
    fields: _ReportFields,
    reasons: list[str],
    redactor: Redactor,
) -> dict[str, Any]:
    unique_reasons = sorted(set(reasons))
    checks = list(fields.checks)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo": fields.repo,
        "run_id": fields.run_id,
        "head_sha": fields.head_sha,
        "branch": fields.branch,
        "dirty": fields.dirty,
        "timestamp_utc": fields.timestamp_utc,
        "verdict": "PASS" if not unique_reasons else "FAIL",
        "failure_reasons": unique_reasons,
        "checks": checks,
        "summary": _summarize(checks),
    }
    return _redact_value(report, redactor)


def build_gate_report(
    options: GateReportOptions,
    *,
    runs_home: Path | None = None,
    redactor: Redactor | None = None,
) -> dict[str, Any]:
    """指定された実行記録から機械ゲート用の決定的レポートを構築する。"""
    active_redactor = redactor or Redactor()
    resolved_home = (runs_home if runs_home is not None else home()).expanduser()

    resolved_repo, repo_ok = resolve_repo_name(options.repo, options.cwd)
    if not repo_ok:
        empty = _ReportFields(
            repo=resolved_repo,
            run_id="" if options.run_id == "latest" else options.run_id,
        )
        return _build_report_payload(empty, ["run_not_found"], active_redactor)

    run_dir, resolved_run_id, select_reasons = _select_run_dir(
        resolved_home, resolved_repo, options.run_id
    )
    if run_dir is None:
        missing = _ReportFields(repo=resolved_repo, run_id=resolved_run_id)
        return _build_report_payload(missing, select_reasons, active_redactor)

    data, file_ts, read_reasons = _read_metadata(run_dir)
    if data is None:
        unreadable = _ReportFields(
            repo=resolved_repo, run_id=resolved_run_id, timestamp_utc=file_ts
        )
        return _build_report_payload(unreadable, read_reasons, active_redactor)

    reasons: list[str] = list(read_reasons)
    meta_repo = data.get("repo")
    if meta_repo is not None and not isinstance(meta_repo, str):
        reasons.append("corrupt_run_metadata")
    report_repo = meta_repo if isinstance(meta_repo, str) and meta_repo.strip() else resolved_repo

    head_sha, sha_ok = _extract_head_sha(data)
    if not sha_ok:
        reasons.append("corrupt_run_metadata")

    branch, branch_ok = _extract_branch(data, head_sha)
    if not branch_ok:
        reasons.append("corrupt_run_metadata")

    dirty, dirty_ok = _extract_dirty(data)
    if not dirty_ok:
        reasons.append("corrupt_run_metadata")

    timestamp_utc, ts_ok = _extract_timestamp_utc(data, file_ts)
    if not ts_ok:
        reasons.append("corrupt_run_metadata")

    checks, check_reasons = _parse_checks(data, run_dir)
    reasons.extend(check_reasons)

    fields = _ReportFields(
        repo=report_repo,
        run_id=resolved_run_id,
        head_sha=head_sha,
        branch=branch,
        dirty=dirty,
        timestamp_utc=timestamp_utc,
        checks=tuple(checks),
    )
    reasons.extend(_evaluate_constraints(options, fields, data.get("status")))
    return _build_report_payload(fields, reasons, active_redactor)


def serialize_gate_report(report: dict[str, Any], *, pretty: bool = False) -> str:
    """RFC 8259 厳密有限・キーソート済み JSON 文字列を生成する。"""
    if pretty:
        return (
            json.dumps(
                report,
                sort_keys=True,
                allow_nan=False,
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
    return (
        json.dumps(
            report,
            sort_keys=True,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )


def _reject_if_symlink_or_dir(target: Path) -> None:
    if target.is_symlink():
        raise OSError(errno.ELOOP, "出力先がシンボリックリンクのため拒否しました", str(target))
    if target.exists() and target.is_dir():
        raise IsADirectoryError(errno.EISDIR, "出力先がディレクトリです", str(target))


def write_gate_report_atomic(path: Path, payload: str) -> Path:
    """シンボリックリンクを拒否しつつ、JSON をアトミックに書き出す。"""
    target = path.expanduser()
    _reject_if_symlink_or_dir(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_if_symlink_or_dir(target)

    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _reject_if_symlink_or_dir(target)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
