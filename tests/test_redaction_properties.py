"""マスクの性質と、保存・表示の各経路のテスト。秘密の値はすべてこの場で組み立てた架空の値。"""

import json
import time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from repo_support import commit, git, make_repo, stored_results

from local_ci import cli, compare, notify, runner
from local_ci.security import RESULT_KEYS, Redactor

BEGIN = "-----BEGIN RSA " + "PRIVATE KEY-----"
END = "-----END RSA " + "PRIVATE KEY-----"
GITHUB_TOKEN = "ghp_" + "abcdefgh1234"
HTTPS = "https://"

secret_values = st.text(min_size=6, max_size=30).filter(
    lambda value: "*" not in value and len(value.strip()) >= 6
)
leaves = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=20))
json_values = st.recursive(
    leaves,
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(st.text(max_size=5), children, max_size=3),
    ),
    max_leaves=8,
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for child in value.values() for text in _strings(child)]
    if isinstance(value, list):
        return [text for child in value for text in _strings(child)]
    return []


def _url(userinfo: str) -> str:
    return f"https://{userinfo}@example.com/x"


@settings(max_examples=200, deadline=None)
@given(secret_values, json_values, st.text(max_size=5), st.text(max_size=5))
def test_p1_structured_output_stays_json_and_hides_secret(
    secret: str, data: Any, before: str, after: str
) -> None:
    masked = Redactor({"X_TOKEN": secret}).redact_data({"d": data, "e": before + secret + after})
    assert json.loads(json.dumps(masked)) == masked
    assert not any(secret in text for text in _strings(masked))


fragments = st.sampled_from(
    [BEGIN, END, "https://", "a:b@", "Authorization: Bearer ", "\n", "x", "@", '"', "?", "#"]
)


@settings(max_examples=200, deadline=None)
@given(st.lists(st.one_of(fragments, st.text(max_size=6)), max_size=12).map("".join))
def test_p2_redaction_is_idempotent(text: str) -> None:
    redactor = Redactor({})
    assert redactor.redact(redactor.redact(text)) == redactor.redact(text)


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        secret_values.filter(lambda value: len(value.splitlines()) == 1), min_size=2, max_size=5
    ),
    st.text(max_size=5).filter(lambda value: "\n" not in value),
)
def test_p3_each_line_of_multiline_secret_is_hidden(lines: list[str], prefix: str) -> None:
    stream = Redactor({"X_TOKEN": "\n".join(lines)}).stream()
    output = "".join(stream.feed_line(f"{prefix}{line}\n") for line in lines)
    assert not any(line.strip() in output for line in lines)


@settings(max_examples=200, deadline=None)
@given(
    st.dictionaries(
        st.sampled_from(["A_TOKEN", "B_KEY", "C_SECRET"]),
        st.one_of(st.sampled_from(["success", "static", "abcdef", "failure"]), secret_values),
    )
)
def test_p4_program_values_survive_any_environment(environ: dict[str, str]) -> None:
    job = {"status": "failure", "kind": "lint", "stage": "static", "phase": "before"}
    data = {"sha": "abcdef" * 6 + "abcd", "status": "success", "jobs": [job]}
    assert Redactor(environ).redact_data(data, preserve_keys=RESULT_KEYS) == data


@settings(max_examples=200, deadline=None)
@given(
    st.lists(st.sampled_from([BEGIN, END]), min_size=1, max_size=6),
    st.text("ABCabc012+/=", min_size=8, max_size=20),
    st.booleans(),
)
def test_p6_key_body_is_hidden_for_any_marker_order(
    markers: list[str], body: str, inline: bool
) -> None:
    separator = "" if inline else "\n"
    text = ""
    for index, marker in enumerate(markers):
        content = f"{body}HIDDEN{index}" if marker == BEGIN else "public"
        text += marker + separator + content + separator
    stream = Redactor({}).stream()
    output = "".join(stream.feed_line(line) for line in text.splitlines(keepends=True))
    assert "HIDDEN" not in output
    assert "HIDDEN" not in Redactor({}).redact(text)


@pytest.mark.parametrize("password", ["pa,ss", "p(a)ss", "pa;ss", "pa'ss", "pa<ss", "pa[s]s"])
def test_password_with_symbols_is_hidden(password: str) -> None:
    assert Redactor({}).redact(_url(f"user:{password}")) == "https://***@example.com/x"


@pytest.mark.parametrize(
    "text",
    [
        HTTPS + "localhost:3000?user=alice@example.com",
        HTTPS + "example.com:8080#section@2",
        HTTPS + "localhost:3000/path?user=alice@example.com",
        f'{{"url":"{HTTPS}example.com","email":"alice@example.com"}}',
    ],
)
def test_query_fragment_and_json_neighbor_are_not_credentials(text: str) -> None:
    assert Redactor({}).redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Basic dXNlcjpw", "Authorization: Basic ***"),
        ("authorization: token abcdef", "authorization: token ***"),
        ('Authorization: Bearer "abcdef"', 'Authorization: Bearer "***"'),
        (r"{\"Authorization\": \"Bearer abcdef\"}", r"{\"Authorization\": \"Bearer ***\"}"),
        (_url("opaque-token"), "https://***@example.com/x"),
    ],
)
def test_additional_credential_formats(text: str, expected: str) -> None:
    assert Redactor({}).redact(text) == expected


def test_authorization_in_compact_json_keeps_structure() -> None:
    text = json.dumps({"Authorization": "Bearer abcdefghij", "Accept": "x"}, separators=(",", ":"))
    masked = json.loads(Redactor({}).redact(text))
    assert masked == {"Authorization": "Bearer ***", "Accept": "x"}


def test_pgp_key_and_key_boundaries() -> None:
    redactor = Redactor({})
    pgp = "-----{} PGP " + "PRIVATE KEY BLOCK-----"
    assert redactor.redact(f"{pgp.format('BEGIN')}\nBODY\n{pgp.format('END')}\nsafe") == "***\nsafe"
    # 閉じていない鍵は残り全部を隠し、行末の改行だけ残す。
    assert redactor.redact(f"$ grep {BEGIN}\n") == "$ grep ***\n"
    stream = redactor.stream()
    lines = [f"{END} {BEGIN}\n", "BODY\n", f"{END}\n", "safe\n"]
    output = "".join(stream.feed_line(line) for line in lines)
    assert "BODY" not in output and output.endswith("safe\n")


def test_secret_replacement_does_not_break_key_detection() -> None:
    redactor = Redactor({"SIGN_KEY": f"{BEGIN}\nAAAABBBBCCCC\n{END}"}).stream()
    output = "".join(redactor.feed_line(f"{line}\n") for line in (BEGIN, "OTHERBODY99", END, "ok"))
    assert "OTHERBODY99" not in output and output.endswith("ok\n")
    credentials = {"id": "keyid12345", "key": f"{BEGIN}\nX\n{END}"}
    environment = Redactor({"GOOGLE_CREDENTIALS": json.dumps(credentials)})
    assert environment.redact("v=" + json.dumps(credentials)) == "v=***"


def test_environment_values_are_registered_by_line() -> None:
    value = "line-one-secret\r\n        \n  line-two-secret  \nabc"
    redactor = Redactor({"MULTI_SECRET": value, "BLANK_TOKEN": " " * 8})
    assert redactor.redact("x line-one-secret y line-two-secret") == "x *** y ***"
    assert redactor.redact("          code abc") == "          code abc"


def test_empty_environment_is_not_replaced_by_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEAK_TOKEN", "process-value")
    assert Redactor({}).redact("process-value") == "process-value"
    assert Redactor().redact("process-value") == "***"


@pytest.mark.parametrize(
    "text",
    [
        (BEGIN + "\n") * 32_000,
        (BEGIN + END) * 16_000,
        "-----BEGIN " + "PRIVATE KEY" * 90_000,
        "https://a:" * 100_000,
        "https://" + "a" * 1_000_000,
        "Authorization: Bearer" * 50_000,
        "Authorization: Bearer" + " " * 1_000_000,
    ],
    ids=["begin", "pairs", "marker", "url", "long-url", "header", "spaces"],
)
def test_redaction_time_is_linear(text: str) -> None:
    redactor = Redactor({})
    started = time.perf_counter()
    redactor.redact(text)
    assert time.perf_counter() - started < 1.0


def test_unfinished_key_does_not_hide_next_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = (
        "jobs:\n  test:\n    run: [python3 key.py, echo second-output]\n"
        "  lint:\n    run: echo third-output\n"
    )
    script = f"print('-----BEGIN RSA ' + 'PRIVATE KEY-----')\nprint('BODY{'X' * 8}')\n"
    repo = make_repo(tmp_path / "repo", config, {"key.py": script})
    monkeypatch.setenv("LOCAL_CI_HOME", str(tmp_path / "home"))
    run_dir = Path(str(runner.run(repo, quiet=True)["run_dir"]))
    log = (run_dir / "test.log").read_text(encoding="utf-8")
    assert "BODYX" not in log
    assert "second-output\n" in log.replace("$ echo second-output\n", "")
    assert "third-output" in (run_dir / "lint.log").read_text(encoding="utf-8")


def test_result_plan_and_summary_keep_gate_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = "jobs:\n  test:\n    kind: test\n    run: echo hidden-value\n"
    repo = make_repo(tmp_path / "repo", config)
    sha = git(repo, "rev-parse", "HEAD")
    home = tmp_path / "home"
    for name, value in {
        "LOCAL_CI_HOME": str(home),
        "A_TOKEN": "success",
        "B_TOKEN": sha[:6],
        "C_KEY": "hidden-value",
    }.items():
        monkeypatch.setenv(name, value)
    output = tmp_path / "summary.json"
    assert cli.main(["run", str(repo), "--quiet", "--output", str(output)]) == 0
    stored = stored_results(home, "repo")[0]
    assert (stored["sha"], stored["status"]) == (sha, "success")
    assert (stored["jobs"][0]["status"], stored["jobs"][0]["stage"]) == ("success", "unit")
    summary = json.loads(output.read_text(encoding="utf-8"))["repos"][0]
    assert (summary["status"], summary["stages"]) == ("success", {"unit": "success"})
    capsys.readouterr()
    assert cli.main(["plan", str(repo), "--json"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["sha"] == sha
    assert planned["jobs"][0]["run"] == ["echo ***"]


def test_compare_output_is_masked_but_keeps_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path / "repo", f"jobs:\n  {GITHUB_TOKEN}:\n    kind: test\n    run: echo ok\n"
    )
    commit(repo, {}, "2 つ目")
    monkeypatch.setenv("LOCAL_CI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STATE_TOKEN", "success")
    arguments = ["compare", str(repo), "--base", "HEAD~1", "--quiet"]
    for name in ("result.json", "result.md"):
        assert cli.main([*arguments, "--output", str(tmp_path / name)]) == 0
        assert GITHUB_TOKEN not in (tmp_path / name).read_text(encoding="utf-8")
    assert GITHUB_TOKEN not in capsys.readouterr().out
    assert cli.main([*arguments, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown == json.loads((tmp_path / "result.json").read_text(encoding="utf-8")) | {
        "base": shown["base"],
        "head": shown["head"],
    }
    row = shown["jobs"][0]
    assert (row["name"], row["base"], row["head"], row["category"]) == (
        "***",
        "success",
        "success",
        "unchanged",
    )
    assert shown["head"]["status"] == "success"


def test_write_output_builds_its_own_redactor(tmp_path: Path) -> None:
    result: dict[str, Any] = {"repo": GITHUB_TOKEN, "status": "success", "jobs": []}
    comparison = compare.build_comparison(result, result, _url("opaque-token"))
    for name in ("a.json", "a.md"):
        text = compare.write_output(tmp_path / name, comparison).read_text(encoding="utf-8")
        assert GITHUB_TOKEN not in text and "opaque-token" not in text


def test_run_all_stdout_is_masked_like_latest_markdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = f"jobs:\n  {GITHUB_TOKEN}:\n    kind: test\n    run: python3 missing.py\n"
    make_repo(tmp_path / "root" / "repo", config)
    monkeypatch.setenv("LOCAL_CI_HOME", str(tmp_path / "home"))
    assert cli.main(["run-all", "--root", str(tmp_path / "root"), "--quiet"]) == 1
    shown = capsys.readouterr().out
    saved = (tmp_path / "home" / "summary" / "latest.md").read_text(encoding="utf-8")
    assert shown == saved
    assert GITHUB_TOKEN not in shown and "| *** |" in shown


def test_run_line_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / GITHUB_TOKEN)
    monkeypatch.setenv("LOCAL_CI_HOME", str(tmp_path / "home"))
    assert cli.main(["run", str(repo), "--output", str(tmp_path / f"{GITHUB_TOKEN}.md")]) == 0
    captured = capsys.readouterr()
    assert "***: success" in captured.out
    assert GITHUB_TOKEN not in captured.out + captured.err


def test_markdown_summary_is_masked_as_text(tmp_path: Path) -> None:
    results: list[dict[str, object]] = [
        {"repo": "r", "status": "error", "error": "opaque-value", "jobs": []}
    ]
    path = notify.write_output(
        tmp_path / "s.md", notify.aggregate(results), Redactor({"X_TOKEN": "opaque-value"})
    )
    assert "opaque-value" not in path.read_text(encoding="utf-8")
