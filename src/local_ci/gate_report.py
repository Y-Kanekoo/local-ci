"""機械ゲート向けの決定的・0 トークン JSON 証跡エクスポーター（読み取り専用・fail-closed）。"""

from __future__ import annotations

import errno
import json
import math
import os
import re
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
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_RUN_ID_RE = re.compile(r"^(\d{8})-(\d{6})(?:-(\d{6}))?-(.+)$")
_MACOS_SYSTEM_LINKS = ("tmp", "var", "etc")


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
    try:
        return datetime.fromtimestamp(int(epoch_seconds), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return EPOCH_UTC


def _infer_repo_from_dir(directory: Path) -> tuple[str, bool]:
    try:
        resolved = directory.expanduser().resolve()
    except (OSError, ValueError):
        return "", False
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
    try:
        candidate = Path(repo_arg).expanduser()
        is_dir = candidate.is_dir()
    except (OSError, ValueError):
        return repo_arg, False
    if is_dir:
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
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "run_not_found"
    except OSError as error:
        if error.errno in {errno.ENAMETOOLONG, errno.ENOTDIR}:
            return "run_not_found"
        return "corrupt_run_metadata"
    if stat.S_ISLNK(st.st_mode):
        return "symlink_rejected"
    if not stat.S_ISDIR(st.st_mode):
        return "run_not_found"
    return None


def _run_sort_key(name: str) -> tuple[int, str, str, int, int, str]:
    match = _RUN_ID_RE.fullmatch(name)
    if match is None:
        return (0, "", "", 0, 0, name)
    date_part, time_part, micro_part, _suffix = match.groups()
    has_micro = 1 if micro_part is not None else 0
    micro = int(micro_part) if micro_part is not None else 0
    return (1, date_part, time_part, has_micro, micro, name)


def _select_latest_run(repo_dir: Path) -> tuple[Path | None, str, list[str]]:
    try:
        candidates = sorted(
            (entry for entry in repo_dir.iterdir() if entry.is_symlink() or entry.is_dir()),
            key=lambda entry: _run_sort_key(entry.name),
            reverse=True,
        )
        if not candidates:
            return None, "", ["run_not_found"]
        selected = candidates[0]
        if selected.is_symlink():
            return None, selected.name, ["symlink_rejected"]
    except OSError:
        return None, "", ["corrupt_run_metadata"]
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
        if key not in data or data[key] is None:
            continue
        value = data[key]
        if not isinstance(value, str):
            return None, False
        stripped = value.strip()
        if not stripped:
            continue
        if not _HEX_SHA_RE.fullmatch(stripped):
            return None, False
        return stripped.lower(), True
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
        if parsed.tzinfo is None:
            return fallback_utc, False
        return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z"), True
    except (ValueError, OverflowError):
        return fallback_utc, False


def _to_nonneg_int_ms(value: object, scale: int) -> tuple[int, bool]:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0, False
    try:
        if not math.isfinite(value) or value < 0:
            return 0, False
        scaled = value * scale
        if not math.isfinite(scaled):
            return 0, False
        return int(round(scaled)), True
    except (OverflowError, ValueError):
        return 0, False


def _parse_duration_ms(entry: dict[str, Any]) -> tuple[int, bool]:
    if "duration_ms" in entry and entry["duration_ms"] is not None:
        return _to_nonneg_int_ms(entry["duration_ms"], 1)
    if "duration" in entry and entry["duration"] is not None:
        return _to_nonneg_int_ms(entry["duration"], 1000)
    return 0, True


def _strip_macos_system_link(path: Path) -> Path:
    parts = path.parts
    if len(parts) > 2 and parts[0] == "/" and parts[1] in _MACOS_SYSTEM_LINKS:
        sys_root = Path("/") / parts[1]
        private_root = Path("/private") / parts[1]
        if sys_root.is_symlink() and sys_root.resolve() == private_root:
            return private_root.joinpath(*parts[2:])
    return path


def _relative_log_parts(
    log_path: Path, run_dir: Path, resolved_run_dir: Path
) -> tuple[str, ...] | None:
    if ".." in log_path.parts:
        return None
    if log_path.is_absolute():
        normalized = _strip_macos_system_link(log_path)
        if normalized.is_relative_to(resolved_run_dir):
            rel = normalized.relative_to(resolved_run_dir)
        elif log_path.is_relative_to(run_dir):
            rel = log_path.relative_to(run_dir)
        else:
            return None
    else:
        rel = log_path
    parts = tuple(part for part in rel.parts if part and part != ".")
    return parts or None


def _is_symlink_in_dir(cur_fd: int, segment: str) -> bool:
    try:
        st = os.lstat(segment, dir_fd=cur_fd)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _open_confined_log(
    resolved_run_dir: Path, parts: tuple[str, ...], check_name: str
) -> str | None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = -1
    failed_segment: str | None = None
    try:
        cur_fd = os.open(resolved_run_dir, dir_flags)
        for segment in parts[:-1]:
            failed_segment = segment
            next_fd = os.open(segment, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        failed_segment = parts[-1]
        leaf_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        try:
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                return "corrupt_run_metadata"
        finally:
            os.close(leaf_fd)
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            return "symlink_rejected"
        if (
            error.errno == errno.ENOTDIR
            and cur_fd >= 0
            and failed_segment is not None
            and _is_symlink_in_dir(cur_fd, failed_segment)
        ):
            return "symlink_rejected"
        if error.errno in {errno.ENOENT, errno.ENOTDIR}:
            return f"missing_log:{check_name}"
        return "corrupt_run_metadata"
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


def _validate_log_path(
    raw_log: object, check_name: str, run_dir: Path
) -> tuple[str | None, str | None]:
    if raw_log is None:
        return None, None
    if not isinstance(raw_log, str):
        return None, "corrupt_run_metadata"
    if not raw_log:
        return None, None
    if "\x00" in raw_log:
        return raw_log, "corrupt_run_metadata"
    try:
        log_path = Path(raw_log)
        resolved_run_dir = run_dir.resolve()
        parts = _relative_log_parts(log_path, run_dir, resolved_run_dir)
    except (OSError, ValueError):
        return raw_log, "corrupt_run_metadata"
    if parts is None:
        return raw_log, "corrupt_run_metadata"
    reason = _open_confined_log(resolved_run_dir, parts, check_name)
    return raw_log, reason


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
    if status in {"passed", "skipped"} and exit_code is not None and exit_code != 0:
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
        expected = options.expected_sha.strip()
        if (
            not _HEX_SHA_RE.fullmatch(expected)
            or fields.head_sha is None
            or fields.head_sha.lower() != expected.lower()
        ):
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


def _normalize_output_path(path: Path) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise ValueError("出力先パスに NUL 文字は使用できません")
    target = path.expanduser()
    if not target.name or target.name in {".", ".."}:
        raise ValueError(f"出力先ファイル名が不正です: {path}")
    abs_target = target if target.is_absolute() else Path.cwd().resolve() / target
    return _strip_macos_system_link(abs_target)


def _raise_if_symlink_segment(cur_fd: int, segment: str, display: Path) -> None:
    try:
        st = os.lstat(segment, dir_fd=cur_fd)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(
            errno.ELOOP,
            "出力先の親ディレクトリがシンボリックリンクのため拒否しました",
            str(display),
        ) from None


def _step_or_mkdir_nofollow(cur_fd: int, segment: str, display: Path) -> int:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(segment, dir_flags, dir_fd=cur_fd)
    except FileNotFoundError:
        try:
            os.mkdir(segment, 0o755, dir_fd=cur_fd)
        except FileExistsError:
            _raise_if_symlink_segment(cur_fd, segment, display)
        return os.open(segment, dir_flags, dir_fd=cur_fd)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            _raise_if_symlink_segment(cur_fd, segment, display)
        raise


def _open_parent_dir_fd_nofollow(abs_target: Path) -> int:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    cur_fd = os.open("/", dir_flags)
    try:
        for segment in abs_target.parent.parts[1:]:
            if segment == ".":
                continue
            next_fd = _step_or_mkdir_nofollow(cur_fd, segment, abs_target)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _reject_target_in_dir(dir_fd: int, name: str, display: Path) -> None:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "出力先がシンボリックリンクのため拒否しました", str(display))
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(errno.EISDIR, "出力先がディレクトリです", str(display))


def write_gate_report_atomic(path: Path, payload: str) -> Path:
    """親ディレクトリと出力先の symlink を拒否し、dir_fd 固定でアトミック書き出しする。"""
    target = path.expanduser()
    abs_target = _normalize_output_path(target)
    leaf_name = abs_target.name
    dir_fd = _open_parent_dir_fd_nofollow(abs_target)
    tmp_name = f".{leaf_name}.{secrets.token_hex(8)}.tmp"
    created_tmp = False
    try:
        _reject_target_in_dir(dir_fd, leaf_name, target)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, flags, 0o644, dir_fd=dir_fd)
        created_tmp = True
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _reject_target_in_dir(dir_fd, leaf_name, target)
        os.replace(tmp_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created_tmp = False
    finally:
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
        os.close(dir_fd)
    return target
