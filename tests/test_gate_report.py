from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from local_ci import cli, gate_report, runner

SHA_A = "a" * 40
SHA_B = "b" * 40


def _write_run(
    ci_home: Path,
    repo: str,
    run_id: str,
    payload: dict[str, Any],
    *,
    create_logs: bool = True,
) -> Path:
    run_dir = ci_home / "runs" / repo / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    jobs = payload.get("jobs")
    if create_logs and isinstance(jobs, list):
        for job in jobs:
            if isinstance(job, dict) and isinstance(job.get("log_path"), str):
                log_file = Path(job["log_path"])
                if not log_file.is_absolute():
                    log_file = run_dir / log_file
                log_file.parent.mkdir(parents=True, exist_ok=True)
                log_file.write_text("ok\n", encoding="utf-8")
    (run_dir / "result.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return run_dir


def _passing_payload(run_dir: Path, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "repo": "demo-app",
        "ref": "main",
        "branch": "main",
        "sha": SHA_A,
        "dirty": False,
        "timestamp_utc": "2026-12-27T12:00:00Z",
        "status": "success",
        "jobs": [
            {
                "name": "unit",
                "kind": "test",
                "stage": "unit",
                "status": "success",
                "exit_code": 0,
                "duration": 1.25,
                "log_path": str(run_dir / "unit.log"),
                "allow_failure": False,
            },
            {
                "name": "lint",
                "kind": "lint",
                "stage": "static",
                "status": "success",
                "exit_code": 0,
                "duration": 0.4,
                "log_path": str(run_dir / "lint.log"),
                "allow_failure": False,
            },
        ],
        "hooks": [],
    }
    base.update(overrides)
    return base


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True
    )
    (path / ".local-ci.yml").write_text(
        "jobs:\n  lint:\n    kind: lint\n    run: python3 -c 'print(1)'\n"
        "  unit:\n    kind: test\n    run: python3 -c 'print(2)'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_passing_run_returns_pass_and_exit_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-120000-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(ci_home, "demo-app", run_id, _passing_payload(run_dir))

    code = cli.main(
        [
            "gate-report",
            "--repo",
            "demo-app",
            "--expected-sha",
            SHA_A.upper(),
            "--require-clean",
            "--require-check",
            "unit",
            "--require-check",
            "lint",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""

    report = json.loads(captured.out)
    assert report == {
        "schema_version": 1,
        "repo": "demo-app",
        "run_id": run_id,
        "head_sha": SHA_A,
        "branch": "main",
        "dirty": False,
        "timestamp_utc": "2026-12-27T12:00:00Z",
        "verdict": "PASS",
        "failure_reasons": [],
        "checks": [
            {
                "name": "lint",
                "status": "passed",
                "exit_code": 0,
                "duration_ms": 400,
                "log_path": str(run_dir / "lint.log"),
            },
            {
                "name": "unit",
                "status": "passed",
                "exit_code": 0,
                "duration_ms": 1250,
                "log_path": str(run_dir / "unit.log"),
            },
        ],
        "summary": {"total": 2, "passed": 2, "failed": 0, "skipped": 0},
    }


def test_failing_check_returns_fail_and_reason(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-120100-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    payload = _passing_payload(
        run_dir,
        status="failure",
        jobs=[
            {
                "name": "lint",
                "status": "success",
                "exit_code": 0,
                "duration": 0.2,
                "log_path": str(run_dir / "lint.log"),
            },
            {
                "name": "pytest",
                "status": "failed",
                "exit_code": 1,
                "duration": 2.5,
                "log_path": str(run_dir / "pytest.log"),
            },
            {
                "name": "slow",
                "status": "timeout",
                "exit_code": -9,
                "duration": 10.0,
                "log_path": str(run_dir / "slow.log"),
                "allow_failure": True,
            },
        ],
    )
    _write_run(ci_home, "demo-app", run_id, payload)

    code = cli.main(["gate-report", "--repo", "demo-app"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["failure_reasons"] == ["check_failed:pytest", "check_failed:slow"]
    assert report["summary"] == {"total": 3, "passed": 1, "failed": 2, "skipped": 0}


def test_expected_sha_mismatch_fails_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-120200-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(ci_home, "demo-app", run_id, _passing_payload(run_dir, sha=SHA_A))

    code = cli.main(["gate-report", "--repo", "demo-app", "--expected-sha", SHA_B])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["failure_reasons"] == ["sha_mismatch"]
    assert report["head_sha"] == SHA_A


def test_require_clean_rejects_dirty_and_unknown(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    run_dirty = "20261227-120300-aaaaaaa"
    dir_dirty = ci_home / "runs" / "demo-app" / run_dirty
    _write_run(ci_home, "demo-app", run_dirty, _passing_payload(dir_dirty, dirty=True))

    code = cli.main(["gate-report", "--repo", "demo-app", "--run", run_dirty, "--require-clean"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["dirty"] is True
    assert report["failure_reasons"] == ["dirty_worktree"]

    run_unknown = "20261227-120400-aaaaaaa"
    dir_unknown = ci_home / "runs" / "demo-app" / run_unknown
    payload_unknown = _passing_payload(dir_unknown)
    payload_unknown.pop("dirty")
    _write_run(ci_home, "demo-app", run_unknown, payload_unknown)

    code_unknown = cli.main(
        ["gate-report", "--repo", "demo-app", "--run", run_unknown, "--require-clean"]
    )
    report_unknown = json.loads(capsys.readouterr().out)
    assert code_unknown == 1
    assert report_unknown["verdict"] == "FAIL"
    assert report_unknown["dirty"] is None
    assert report_unknown["failure_reasons"] == ["dirty_worktree_unknown"]


def test_require_check_missing_and_skipped(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-120500-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    payload = _passing_payload(
        run_dir,
        jobs=[
            {
                "name": "lint",
                "status": "success",
                "exit_code": 0,
                "duration": 0.1,
                "log_path": str(run_dir / "lint.log"),
            },
            {
                "name": "e2e",
                "status": "skipped",
                "exit_code": None,
                "duration": 0.0,
                "log_path": str(run_dir / "e2e.log"),
            },
        ],
    )
    _write_run(ci_home, "demo-app", run_id, payload)

    # Without requiring the skipped check, non-empty passing checks pass.
    code_ok = cli.main(["gate-report", "--repo", "demo-app", "--require-check", "lint"])
    report_ok = json.loads(capsys.readouterr().out)
    assert code_ok == 0
    assert report_ok["verdict"] == "PASS"
    assert report_ok["summary"] == {"total": 2, "passed": 1, "failed": 0, "skipped": 1}

    # Requiring a skipped check or a missing check fails closed.
    code_fail = cli.main(
        [
            "gate-report",
            "--repo",
            "demo-app",
            "--require-check",
            "e2e",
            "--require-check",
            "typecheck",
        ]
    )
    report_fail = json.loads(capsys.readouterr().out)
    assert code_fail == 1
    assert report_fail["verdict"] == "FAIL"
    assert report_fail["failure_reasons"] == [
        "missing_required_check:e2e",
        "missing_required_check:typecheck",
    ]


def test_empty_checks_and_all_skipped_fail_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    run_empty = "20261227-120600-aaaaaaa"
    dir_empty = ci_home / "runs" / "demo-app" / run_empty
    _write_run(ci_home, "demo-app", run_empty, _passing_payload(dir_empty, jobs=[]))

    code_empty = cli.main(["gate-report", "--repo", "demo-app", "--run", run_empty])
    report_empty = json.loads(capsys.readouterr().out)
    assert code_empty == 1
    assert report_empty["verdict"] == "FAIL"
    assert report_empty["failure_reasons"] == ["no_checks_recorded"]
    assert report_empty["summary"] == {"total": 0, "passed": 0, "failed": 0, "skipped": 0}

    run_skipped = "20261227-120700-aaaaaaa"
    dir_skipped = ci_home / "runs" / "demo-app" / run_skipped
    _write_run(
        ci_home,
        "demo-app",
        run_skipped,
        _passing_payload(
            dir_skipped,
            jobs=[
                {
                    "name": "e2e",
                    "status": "skipped",
                    "exit_code": None,
                    "duration": 0.0,
                    "log_path": str(dir_skipped / "e2e.log"),
                }
            ],
        ),
    )

    code_skipped = cli.main(["gate-report", "--repo", "demo-app", "--run", run_skipped])
    report_skipped = json.loads(capsys.readouterr().out)
    assert code_skipped == 1
    assert report_skipped["verdict"] == "FAIL"
    assert report_skipped["failure_reasons"] == ["no_checks_passed"]


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        "[]",
        '{"status": "success", "jobs": [{"name": "a", "status": "success", "duration": NaN}]}',
        '{"status": "success", "jobs": "not-a-list"}',
        '{"status": "success", "dirty": "yes", "jobs": [{"name": "a", "status": "success"}]}',
        '{"status": "success", "jobs": [{"name": "a", "status": "success", "exit_code": 1}]}',
        '{"status": "success", "jobs": [{"name": "a", "status": "success", "duration": -5}]}',
    ],
)
def test_corrupt_metadata_fails_closed_without_traceback(
    tmp_path: Path, monkeypatch, capsys, raw_content: str
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-120800-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(raw_content, encoding="utf-8")

    code = cli.main(["gate-report", "--repo", "demo-app"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["verdict"] == "FAIL"
    assert "corrupt_run_metadata" in report["failure_reasons"]


def test_missing_run_and_missing_result_and_missing_log(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    # 1. Missing repo / no runs at all
    code_missing = cli.main(["gate-report", "--repo", "no-such-repo"])
    report_missing = json.loads(capsys.readouterr().out)
    assert code_missing == 1
    assert report_missing["verdict"] == "FAIL"
    assert report_missing["failure_reasons"] == ["run_not_found"]
    assert report_missing["timestamp_utc"] == "1970-01-01T00:00:00Z"

    # 2. Traversal attempt in --run and --repo
    code_trav = cli.main(["gate-report", "--repo", "../escape"])
    report_trav = json.loads(capsys.readouterr().out)
    assert code_trav == 1
    assert report_trav["verdict"] == "FAIL"
    assert report_trav["failure_reasons"] == ["run_not_found"]

    # 3. Run directory exists without result.json
    empty_run_dir = ci_home / "runs" / "demo-app" / "20261227-120900-aaaaaaa"
    empty_run_dir.mkdir(parents=True)
    code_no_meta = cli.main(["gate-report", "--repo", "demo-app"])
    report_no_meta = json.loads(capsys.readouterr().out)
    assert code_no_meta == 1
    assert report_no_meta["verdict"] == "FAIL"
    assert report_no_meta["failure_reasons"] == ["corrupt_run_metadata"]

    # 4. Run references a missing log file
    run_missing_log = "20261227-121000-aaaaaaa"
    dir_missing_log = ci_home / "runs" / "demo-app" / run_missing_log
    _write_run(
        ci_home,
        "demo-app",
        run_missing_log,
        _passing_payload(dir_missing_log),
        create_logs=False,
    )
    code_log = cli.main(["gate-report", "--repo", "demo-app", "--run", run_missing_log])
    report_log = json.loads(capsys.readouterr().out)
    assert code_log == 1
    assert report_log["verdict"] == "FAIL"
    assert report_log["failure_reasons"] == ["missing_log:lint", "missing_log:unit"]


def test_before_hook_failure_or_error_status_fails_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-121100-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(
        ci_home,
        "demo-app",
        run_id,
        _passing_payload(run_dir, status="interrupted"),
    )

    code = cli.main(["gate-report", "--repo", "demo-app"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["failure_reasons"] == ["run_status:interrupted"]


def test_symlink_rejection_on_metadata_and_logs(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    real_file = tmp_path / "external.json"
    real_file.write_text('{"status": "success", "jobs": []}\n', encoding="utf-8")

    # 1. Symlinked result.json
    run_sym_meta = ci_home / "runs" / "demo-app" / "20261227-121200-aaaaaaa"
    run_sym_meta.mkdir(parents=True)
    os.symlink(real_file, run_sym_meta / "result.json")

    code = cli.main(["gate-report", "--repo", "demo-app", "--run", run_sym_meta.name])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["failure_reasons"] == ["symlink_rejected"]

    # 2. Symlinked run directory (selected by latest)
    external_dir = tmp_path / "external-run"
    external_dir.mkdir()
    os.symlink(external_dir, ci_home / "runs" / "demo-app" / "20261227-121300-aaaaaaa")

    code_dir = cli.main(["gate-report", "--repo", "demo-app"])
    report_dir = json.loads(capsys.readouterr().out)
    assert code_dir == 1
    assert report_dir["verdict"] == "FAIL"
    assert report_dir["failure_reasons"] == ["symlink_rejected"]

    # 3. Symlinked log file
    run_sym_log = "20261227-121400-aaaaaaa"
    dir_sym_log = ci_home / "runs" / "demo-app" / run_sym_log
    _write_run(
        ci_home,
        "demo-app",
        run_sym_log,
        _passing_payload(dir_sym_log),
        create_logs=False,
    )
    (dir_sym_log / "lint.log").write_text("ok\n", encoding="utf-8")
    secret_log = tmp_path / "secret.txt"
    secret_log.write_text("sensitive\n", encoding="utf-8")
    os.symlink(secret_log, dir_sym_log / "unit.log")

    code_log = cli.main(["gate-report", "--repo", "demo-app", "--run", run_sym_log])
    report_log = json.loads(capsys.readouterr().out)
    assert code_log == 1
    assert report_log["verdict"] == "FAIL"
    assert report_log["failure_reasons"] == ["symlink_rejected"]


def test_output_atomic_write_and_symlink_rejection(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-121500-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(ci_home, "demo-app", run_id, _passing_payload(run_dir))

    # 1. Valid atomic output with --pretty
    out_file = tmp_path / "out" / "gate.json"
    code = cli.main(["gate-report", "--repo", "demo-app", "--output", str(out_file), "--pretty"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == ""
    assert captured.err == ""
    assert out_file.is_file()
    assert not out_file.is_symlink()
    assert "\n  " in out_file.read_text(encoding="utf-8")
    assert json.loads(out_file.read_text(encoding="utf-8"))["verdict"] == "PASS"
    # No leftover temporary files
    assert list(out_file.parent.iterdir()) == [out_file]

    # 2. Live symlink rejected without modifying target or replacing symlink
    target = tmp_path / "target.txt"
    target.write_text("DO_NOT_TOUCH", encoding="utf-8")
    live_link = tmp_path / "live.json"
    os.symlink(target, live_link)

    code_live = cli.main(["gate-report", "--repo", "demo-app", "--output", str(live_link)])
    err_live = capsys.readouterr().err
    assert code_live == 1
    assert "エラー:" in err_live
    assert live_link.is_symlink()
    assert target.read_text(encoding="utf-8") == "DO_NOT_TOUCH"

    # 3. Dangling symlink rejected without creating target or replacing symlink
    missing_target = tmp_path / "does-not-exist.txt"
    dangling_link = tmp_path / "dangling.json"
    os.symlink(missing_target, dangling_link)

    code_dangling = cli.main(["gate-report", "--repo", "demo-app", "--output", str(dangling_link)])
    err_dangling = capsys.readouterr().err
    assert code_dangling == 1
    assert "エラー:" in err_dangling
    assert dangling_link.is_symlink()
    assert not missing_target.exists()


def test_deterministic_json_byte_equality(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-121600-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    # Omit timestamp_utc so mtime-based UTC timestamp determinism is also verified.
    payload = _passing_payload(run_dir)
    payload.pop("timestamp_utc")
    _write_run(ci_home, "demo-app", run_id, payload)
    result_file = run_dir / "result.json"
    before_bytes = result_file.read_bytes()

    outputs: list[bytes] = []
    for _ in range(3):
        code = cli.main(["gate-report", "--repo", "demo-app"])
        assert code == 0
        outputs.append(capsys.readouterr().out.encode("utf-8"))

    assert outputs[0] == outputs[1] == outputs[2]
    # Verify keys are strictly sorted and compact RFC 8259 JSON
    text = outputs[0].decode("utf-8")
    parsed = json.loads(text)
    assert (
        text
        == json.dumps(
            parsed, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        )
        + "\n"
    )
    # Verify read-only: result.json bytes unchanged
    assert result_file.read_bytes() == before_bytes


def test_end_to_end_with_real_local_ci_run_and_cwd_inference(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    repo = tmp_path / "sample-repo"
    head_sha = _init_git_repo(repo)

    result = runner.run(repo, quiet=True)
    assert result["status"] == "success"

    monkeypatch.chdir(repo)
    code = cli.main(
        [
            "gate-report",
            "--expected-sha",
            head_sha,
            "--require-check",
            "lint",
            "--require-check",
            "unit",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["schema_version"] == 1
    assert report["repo"] == "sample-repo"
    assert report["head_sha"] == head_sha
    assert report["verdict"] == "PASS"
    assert report["failure_reasons"] == []
    assert [check["name"] for check in report["checks"]] == ["lint", "unit"]
    assert report["summary"] == {"total": 2, "passed": 2, "failed": 0, "skipped": 0}


def test_latest_selects_newest_run_and_redacts_secrets(tmp_path: Path, monkeypatch, capsys) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    monkeypatch.setenv("DEMO_API_TOKEN", "super-secret-value-999")

    older_id = "20261227-100000-aaaaaaa"
    newer_id = "20261227-110000-bbbbbbb"
    _write_run(
        ci_home,
        "demo-app",
        older_id,
        _passing_payload(ci_home / "runs" / "demo-app" / older_id, sha=SHA_A, status="failure"),
    )
    _write_run(
        ci_home,
        "demo-app",
        newer_id,
        _passing_payload(
            ci_home / "runs" / "demo-app" / newer_id,
            sha=SHA_B,
            branch="feat/super-secret-value-999",
        ),
    )

    code = cli.main(["gate-report", "--repo", "demo-app"])
    raw = capsys.readouterr().out
    assert code == 0
    assert "super-secret-value-999" not in raw
    report = json.loads(raw)
    assert report["run_id"] == newer_id
    assert report["head_sha"] == SHA_B
    assert report["branch"] == "feat/***"

    # Direct API smoke test with explicit runs_home
    direct = gate_report.build_gate_report(
        gate_report.GateReportOptions(repo="demo-app", run_id=newer_id),
        runs_home=ci_home,
    )
    assert direct["verdict"] == "PASS"


def test_log_path_confinement_rejects_outside_traversal_and_symlink_dir(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("secret\n", encoding="utf-8")

    # 1. Absolute log_path outside run_dir
    run_outside = "20261227-130000-aaaaaaa"
    dir_outside = ci_home / "runs" / "demo-app" / run_outside
    _write_run(
        ci_home,
        "demo-app",
        run_outside,
        _passing_payload(
            dir_outside,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": str(outside_file),
                }
            ],
        ),
        create_logs=False,
    )
    code_out = cli.main(["gate-report", "--repo", "demo-app", "--run", run_outside])
    report_out = json.loads(capsys.readouterr().out)
    assert code_out == 1
    assert report_out["verdict"] == "FAIL"
    assert report_out["failure_reasons"] == ["corrupt_run_metadata"]

    # 2. Absolute log_path with '..' traversal escaping run_dir
    run_dotdot = "20261227-130100-aaaaaaa"
    dir_dotdot = ci_home / "runs" / "demo-app" / run_dotdot
    traversal_abs = f"{dir_dotdot}/../../../../outside_secret.txt"
    _write_run(
        ci_home,
        "demo-app",
        run_dotdot,
        _passing_payload(
            dir_dotdot,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": traversal_abs,
                }
            ],
        ),
        create_logs=False,
    )
    code_dd = cli.main(["gate-report", "--repo", "demo-app", "--run", run_dotdot])
    report_dd = json.loads(capsys.readouterr().out)
    assert code_dd == 1
    assert report_dd["verdict"] == "FAIL"
    assert report_dd["failure_reasons"] == ["corrupt_run_metadata"]

    # 3. Symlinked intermediate subdirectory inside run_dir
    run_sym_sub = "20261227-130200-aaaaaaa"
    dir_sym_sub = ci_home / "runs" / "demo-app" / run_sym_sub
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "lint.log").write_text("ok\n", encoding="utf-8")
    _write_run(
        ci_home,
        "demo-app",
        run_sym_sub,
        _passing_payload(
            dir_sym_sub,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": str(dir_sym_sub / "sym_sub" / "lint.log"),
                }
            ],
        ),
        create_logs=False,
    )
    os.symlink(outside_dir, dir_sym_sub / "sym_sub")
    code_sym = cli.main(["gate-report", "--repo", "demo-app", "--run", run_sym_sub])
    report_sym = json.loads(capsys.readouterr().out)
    assert code_sym == 1
    assert report_sym["verdict"] == "FAIL"
    assert report_sym["failure_reasons"] == ["symlink_rejected"]

    # 4. Valid real subdirectory inside run_dir passes
    run_real_sub = "20261227-130300-aaaaaaa"
    dir_real_sub = ci_home / "runs" / "demo-app" / run_real_sub
    _write_run(
        ci_home,
        "demo-app",
        run_real_sub,
        _passing_payload(
            dir_real_sub,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": "sub/lint.log",
                }
            ],
        ),
    )
    code_ok = cli.main(["gate-report", "--repo", "demo-app", "--run", run_real_sub])
    report_ok = json.loads(capsys.readouterr().out)
    assert code_ok == 0
    assert report_ok["verdict"] == "PASS"


def test_output_rejects_symlinked_and_dangling_parent_dirs(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-130400-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(ci_home, "demo-app", run_id, _passing_payload(run_dir))

    # 1. Symlinked parent directory -> rejected with ELOOP, victim dir untouched
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    os.symlink(victim_dir, link_dir)

    code_parent = cli.main(
        ["gate-report", "--repo", "demo-app", "--output", str(link_dir / "gate.json")]
    )
    err_parent = capsys.readouterr().err
    assert code_parent == 1
    assert "シンボリックリンク" in err_parent
    assert not (victim_dir / "gate.json").exists()

    # 2. Nested non-existent subdir under symlinked ancestor -> rejected, nothing created
    code_nested = cli.main(
        ["gate-report", "--repo", "demo-app", "--output", str(link_dir / "sub" / "gate.json")]
    )
    err_nested = capsys.readouterr().err
    assert code_nested == 1
    assert "シンボリックリンク" in err_nested
    assert not (victim_dir / "sub").exists()

    # 3. Dangling symlink parent directory -> rejected with ELOOP, not FileExistsError
    missing_dir = tmp_path / "nonexistent_dir"
    dangling_dir = tmp_path / "dangling_dir"
    os.symlink(missing_dir, dangling_dir)

    code_dangling = cli.main(
        ["gate-report", "--repo", "demo-app", "--output", str(dangling_dir / "gate.json")]
    )
    err_dangling = capsys.readouterr().err
    assert code_dangling == 1
    assert "シンボリックリンク" in err_dangling
    assert not missing_dir.exists()


@pytest.mark.parametrize(
    "raw_content",
    [
        (
            '{"status": "success", "jobs": [{"name": "lint", "status": "success",'
            ' "exit_code": 0, "duration": 1e308}]}'
        ),
        (
            '{"status": "success", "timestamp_utc": "9999-12-31T23:59:59-05:00",'
            ' "jobs": [{"name": "lint", "status": "success", "exit_code": 0}]}'
        ),
        (
            '{"status": "success", "jobs": [{"name": "lint", "status": "success",'
            ' "exit_code": 0, "duration_ms": ' + ("9" * 400) + "}]}"
        ),
    ],
)
def test_extreme_duration_and_timestamp_overflow_fails_closed(
    tmp_path: Path, monkeypatch, capsys, raw_content: str
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-130500-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(raw_content, encoding="utf-8")

    code = cli.main(["gate-report", "--repo", "demo-app"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["verdict"] == "FAIL"
    assert "corrupt_run_metadata" in report["failure_reasons"]


def test_permission_denied_enametoolong_and_nul_byte_emit_fail_closed_json(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    # 1. ENAMETOOLONG on --repo and --run
    long_name = "a" * 500
    for argv in (
        ["gate-report", "--repo", long_name],
        ["gate-report", "--repo", "demo-app", "--run", long_name],
    ):
        (ci_home / "runs" / "demo-app").mkdir(parents=True, exist_ok=True)
        code = cli.main(argv)
        captured = capsys.readouterr()
        assert code == 1
        assert captured.err == ""
        report = json.loads(captured.out)
        assert report["verdict"] == "FAIL"
        assert report["failure_reasons"] == ["run_not_found"]

    # 2. Embedded NUL byte in log_path
    run_nul = "20261227-130600-aaaaaaa"
    dir_nul = ci_home / "runs" / "demo-app" / run_nul
    _write_run(
        ci_home,
        "demo-app",
        run_nul,
        _passing_payload(
            dir_nul,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": "lint\x00.log",
                }
            ],
        ),
        create_logs=False,
    )
    code_nul = cli.main(["gate-report", "--repo", "demo-app", "--run", run_nul])
    cap_nul = capsys.readouterr()
    assert code_nul == 1
    assert cap_nul.err == ""
    assert json.loads(cap_nul.out)["failure_reasons"] == ["corrupt_run_metadata"]

    # 3. chmod 000 on log subdir, run_dir, repo_dir, and runs_root
    run_perm = "20261227-130700-aaaaaaa"
    dir_perm = ci_home / "runs" / "demo-app" / run_perm
    _write_run(
        ci_home,
        "demo-app",
        run_perm,
        _passing_payload(
            dir_perm,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": "sub/lint.log",
                }
            ],
        ),
    )
    sub_dir = dir_perm / "sub"
    repo_dir = ci_home / "runs" / "demo-app"
    runs_root = ci_home / "runs"

    for locked_dir in (sub_dir, dir_perm, repo_dir, runs_root):
        locked_dir.chmod(0o000)
        try:
            code_perm = cli.main(["gate-report", "--repo", "demo-app", "--run", run_perm])
            cap_perm = capsys.readouterr()
            assert code_perm == 1
            assert cap_perm.err == ""
            report_perm = json.loads(cap_perm.out)
            assert report_perm["verdict"] == "FAIL"
            assert "corrupt_run_metadata" in report_perm["failure_reasons"]
        finally:
            locked_dir.chmod(0o755)


def test_skipped_check_with_nonzero_exit_code_fails_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))
    run_id = "20261227-130800-aaaaaaa"
    run_dir = ci_home / "runs" / "demo-app" / run_id
    _write_run(
        ci_home,
        "demo-app",
        run_id,
        _passing_payload(
            run_dir,
            jobs=[
                {
                    "name": "lint",
                    "status": "success",
                    "exit_code": 0,
                    "duration": 0.1,
                    "log_path": str(run_dir / "lint.log"),
                },
                {
                    "name": "e2e",
                    "status": "skipped",
                    "exit_code": 1,
                    "duration": 0.0,
                    "log_path": str(run_dir / "e2e.log"),
                },
            ],
        ),
    )
    code = cli.main(["gate-report", "--repo", "demo-app"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verdict"] == "FAIL"
    assert report["failure_reasons"] == ["corrupt_run_metadata"]


def test_hex_sha_validation_and_whitespace_head_sha_fallback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    # 1. Non-hex sha in metadata and --expected-sha fails closed
    run_bad = "20261227-130900-aaaaaaa"
    dir_bad = ci_home / "runs" / "demo-app" / run_bad
    _write_run(ci_home, "demo-app", run_bad, _passing_payload(dir_bad, sha="not-hex"))
    code_bad = cli.main(
        ["gate-report", "--repo", "demo-app", "--run", run_bad, "--expected-sha", "not-hex"]
    )
    report_bad = json.loads(capsys.readouterr().out)
    assert code_bad == 1
    assert report_bad["verdict"] == "FAIL"
    assert report_bad["failure_reasons"] == ["corrupt_run_metadata", "sha_mismatch"]

    # 2. Too-short (6 hex) and too-long (41 hex) sha fail closed
    for idx, bad_sha in enumerate(("abcdef", "a" * 41)):
        rid = f"20261227-13100{idx}-aaaaaaa"
        rdir = ci_home / "runs" / "demo-app" / rid
        _write_run(ci_home, "demo-app", rid, _passing_payload(rdir, sha=bad_sha))
        code_len = cli.main(["gate-report", "--repo", "demo-app", "--run", rid])
        rep_len = json.loads(capsys.readouterr().out)
        assert code_len == 1
        assert rep_len["failure_reasons"] == ["corrupt_run_metadata"]

    # 3. Whitespace head_sha falls through to valid sha and normalizes lowercase
    run_ws = "20261227-131100-aaaaaaa"
    dir_ws = ci_home / "runs" / "demo-app" / run_ws
    _write_run(
        ci_home,
        "demo-app",
        run_ws,
        _passing_payload(dir_ws, head_sha="   ", sha=SHA_A.upper()),
    )
    code_ws = cli.main(
        ["gate-report", "--repo", "demo-app", "--run", run_ws, "--expected-sha", SHA_A]
    )
    report_ws = json.loads(capsys.readouterr().out)
    assert code_ws == 0
    assert report_ws["verdict"] == "PASS"
    assert report_ws["head_sha"] == SHA_A


def test_latest_selects_newer_run_on_same_second_collision(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ci_home = tmp_path / "local-ci"
    monkeypatch.setenv("LOCAL_CI_HOME", str(ci_home))

    older_id = "20261227-120000-aaaaaaa"
    newer_id = "20261227-120000-500000-aaaaaaa"
    _write_run(
        ci_home,
        "demo-app",
        older_id,
        _passing_payload(ci_home / "runs" / "demo-app" / older_id, status="failure"),
    )
    _write_run(
        ci_home,
        "demo-app",
        newer_id,
        _passing_payload(ci_home / "runs" / "demo-app" / newer_id, status="success"),
    )

    code = cli.main(["gate-report", "--repo", "demo-app"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["verdict"] == "PASS"
    assert report["run_id"] == newer_id

    # Microsecond 000000 collision also ranks newer than non-microsecond same-second run
    zero_micro = "20261227-120001-000000-aaaaaaa"
    base_next = "20261227-120001-fffffff"
    _write_run(
        ci_home,
        "demo-app",
        base_next,
        _passing_payload(ci_home / "runs" / "demo-app" / base_next, status="failure"),
    )
    _write_run(
        ci_home,
        "demo-app",
        zero_micro,
        _passing_payload(ci_home / "runs" / "demo-app" / zero_micro, status="success"),
    )
    code_zero = cli.main(["gate-report", "--repo", "demo-app"])
    report_zero = json.loads(capsys.readouterr().out)
    assert code_zero == 0
    assert report_zero["run_id"] == zero_micro


def test_readme_documents_require_clean_caveat() -> None:
    readme = Path(__file__).resolve().parent.parent / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "dirty_worktree_unknown" in text
    assert "--require-clean" in text
