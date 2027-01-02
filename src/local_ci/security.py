"""子プロセスの出力を保存前にマスクする。"""

import copy
import os
import re
from collections.abc import Mapping
from typing import Any

SECRET_NAME = re.compile(
    r"TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL|AUTH|PRIVATE|COOKIE|SESSION|WEBHOOK", re.I
)
MIN_SECRET_LENGTH = 6
PATTERNS = (
    (re.compile(r"(?:ghp_|gho_|ghs_|ghu_|github_pat_)[A-Za-z0-9_]+"), "***"),
    (re.compile(r"(?:sk-ant-|sk-)[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(r"\bAKIA[A-Z0-9]{16}\b"), "***"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]+"), "***"),
    (
        re.compile(r"https://(?:[a-z]+\.)?discord(?:app)?\.com/api/webhooks/[^\s\"'`]+", re.I),
        "***",
    ),
    # 値の直前の引用符は残し、JSON（エスケープ済みを含む）の中でも構造を壊さない。
    (
        re.compile(
            r"(Authorization(?:\\?[\"'])?\s*:\s*(?:\\?[\"'])?(?:Bearer|Basic|token)\s+"
            r"(?:\\?[\"'])?)[^\s\"'\\]+",
            re.I,
        ),
        r"\1***",
    ),
    # user:password@ は引用符以外の記号も受け付けるが、? と # より後ろは認証情報ではない
    # （RFC 3986 3.2.1）。token@ だけの形は区切り記号で止める。
    (re.compile(r"(https?://)[^\s/@:\"'`<>]+:[^\s/@\"?#]+@", re.I), r"\1***@"),
    (re.compile(r"(https?://)[^\s/@:\"'`<>()\[\]{},;?#]+@", re.I), r"\1***@"),
)
KEY_MARKER = re.compile(r"-----(BEGIN|END) [^-\n]*PRIVATE KEY(?: BLOCK)?-----")
# 結果 JSON のうち、プログラムが決めた値だけが入るキー。ゲートが読むためマスクしない。
RESULT_KEYS = frozenset({"status", "kind", "stage", "phase", "sha"})


def _key_spans(value: str, inside: bool) -> tuple[list[tuple[int, int]], bool]:
    """秘密鍵の範囲と、末尾が鍵の途中かどうかを返す。1 回の走査で終わる。"""
    spans = []
    start = 0
    for match in KEY_MARKER.finditer(value):
        if match[1] == "BEGIN" and not inside:
            inside, start = True, match.start()
        elif match[1] == "END" and inside:
            inside = False
            spans.append((start, match.end()))
    if inside:
        spans.append((start, len(value) - value.endswith("\n")))
    return spans, inside


def _replace_spans(value: str, spans: list[tuple[int, int]]) -> str:
    """範囲を *** に置き換える。重なる範囲と隣り合う範囲は 1 つにまとめる。"""
    parts: list[str] = []
    position = 0
    for start, end in sorted(spans):
        if start > position or not parts:
            parts += [value[position:start], "***"]
        position = max(position, end)
    return "".join([*parts, value[position:]])


class Redactor:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        values = (os.environ if environ is None else environ).items()
        found: set[str] = set()
        for name, value in values:
            if not SECRET_NAME.search(name) or not value.strip():
                continue
            # 複数行の秘密はログに 1 行ずつ現れるため、行ごとにも登録する。
            parts = (value, *(line.strip() for line in value.splitlines()))
            found.update(part for part in parts if len(part) >= MIN_SECRET_LENGTH)
        self.secrets = sorted(found, key=len, reverse=True)
        self.in_private_key = False

    def _mask(self, value: str, inside: bool) -> tuple[str, bool]:
        # 1 つずつ置換すると、先の置換が後の目印を壊すことがある。
        # 元の文字列で範囲を集めてから、一度に置き換える。
        spans, inside = _key_spans(value, inside)
        for secret in self.secrets:
            at = value.find(secret)
            while at >= 0:
                spans.append((at, at + len(secret)))
                at = value.find(secret, at + len(secret))
        value = _replace_spans(value, spans)
        for pattern, replacement in PATTERNS:
            value = pattern.sub(replacement, value)
        return value, inside

    def redact(self, value: str) -> str:
        return self._mask(value, False)[0]

    def redact_data(
        self,
        value: Any,
        *,
        preserve_keys: frozenset[str] = frozenset(),
        preserve_dict_values_under: frozenset[str] = frozenset(),
    ) -> Any:
        """JSON にする前の値をマスクする。キー、数値、真偽値は変えない。

        preserve_keys は、プログラムが決めた文字列だけが入るキーに限って指定する。
        preserve_dict_values_under は、値の辞書がそのような文字列だけを持つキーを指定する。
        """

        def visit(item: Any, keep: frozenset[str]) -> Any:
            if isinstance(item, str):
                return self.redact(item)
            if isinstance(item, (list, tuple)):
                return [visit(child, keep) for child in item]
            if not isinstance(item, dict):
                return item
            result = {}
            for key, child in item.items():
                if isinstance(child, str) and key in keep:
                    result[key] = child
                elif isinstance(child, dict) and key in preserve_dict_values_under:
                    result[key] = visit(child, keep | frozenset(child))
                else:
                    result[key] = visit(child, keep)
            return result

        return visit(value, preserve_keys)

    def stream(self) -> "Redactor":
        """秘密鍵の途中かどうかを独立して持つ複製を返す。コマンドごとに作る。"""
        duplicate = copy.copy(self)
        duplicate.in_private_key = False
        return duplicate

    def feed_line(self, line: str) -> str:
        value, self.in_private_key = self._mask(line, self.in_private_key)
        return value
