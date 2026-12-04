"""Read-only CSV checker shipped with the CoreTeams CSV readiness skill."""

import argparse
import csv
import io
import json
from pathlib import Path
from typing import Any


MAX_BYTES = 5 * 1024 * 1024
MAX_COLUMNS = 256
MAX_ROWS = 50_000
MAX_ISSUES_SHOWN = 100


def failure(code: str, line: int | None = None) -> dict[str, Any]:
    issue: dict[str, Any] = {"code": code}
    if line is not None:
        issue["line"] = line
    return {
        "status": "not_checked",
        "checkedRows": 0,
        "issueCount": 1,
        "issues": [issue],
        "issuesTruncated": False,
    }


def check(path: Path, required: list[str], key: list[str]) -> dict[str, Any]:
    try:
        if not path.is_file():
            return failure("file_unavailable")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        return failure("file_unavailable")
    if len(raw) > MAX_BYTES:
        return failure("file_too_large")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return failure("not_utf8")
    if "\0" in content:
        return failure("invalid_csv")

    reader = csv.reader(io.StringIO(content, newline=""), strict=True)
    issues: list[dict[str, Any]] = []
    issue_count = 0
    checked_rows = 0

    def add(code: str, line: int | None = None, **details: Any) -> None:
        nonlocal issue_count
        issue_count += 1
        if len(issues) < MAX_ISSUES_SHOWN:
            issue = {"code": code, **details}
            if line is not None:
                issue["line"] = line
            issues.append(issue)

    def report() -> dict[str, Any]:
        return {
            "status": "not_ready" if issue_count else "ready",
            "checkedRows": checked_rows,
            "issueCount": issue_count,
            "issues": issues,
            "issuesTruncated": issue_count > len(issues),
        }

    try:
        headers = [header.strip() for header in next(reader, [])]
        if not headers:
            add("missing_header", 1)
            return report()
        if len(headers) > MAX_COLUMNS:
            return failure("too_many_columns", 1)

        indexes: dict[str, int] = {}
        for index, header in enumerate(headers):
            if not header:
                add("blank_header", 1, position=index + 1)
            elif header in indexes:
                add("duplicate_header", 1, position=index + 1)
            else:
                indexes[header] = index
        for name in dict.fromkeys(required + key):
            if name not in indexes:
                add("missing_column", 1, column=name)
        if issue_count:
            return report()

        seen: dict[tuple[str, ...], int] = {}
        line = reader.line_num + 1
        for row in reader:
            current_line, line = line, reader.line_num + 1
            if not row:
                continue
            if checked_rows >= MAX_ROWS:
                return failure("too_many_rows", current_line)
            checked_rows += 1
            if len(row) != len(headers):
                add("wrong_column_count", current_line, expected=len(headers), actual=len(row))
                continue
            for name in required:
                if not row[indexes[name]].strip():
                    add("blank_value", current_line, column=name)
            if key:
                values = tuple(row[indexes[name]].strip() for name in key)
                if all(values):
                    if values in seen:
                        add("duplicate_key", current_line, firstLine=seen[values])
                    else:
                        seen[values] = current_line
                else:
                    for name, value in zip(key, values):
                        if not value and name not in required:
                            add("blank_key_value", current_line, column=name)
        if not checked_rows:
            add("no_data_rows")
        return report()
    except csv.Error:
        return failure("invalid_csv", max(1, reader.line_num))


def main() -> int:
    parser = argparse.ArgumentParser(description="Check a CSV against this skill's rules.")
    parser.add_argument("csv_file", type=Path, help="path to the new input CSV")
    args = parser.parse_args()
    try:
        rules_path = Path(__file__).resolve().parents[1] / "references" / "rules.json"
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
        required, key = rules["requiredColumns"], rules["uniqueColumns"]
        if not isinstance(required, list) or not required or not isinstance(key, list):
            raise ValueError("Invalid rules")
        if any(not isinstance(name, str) or not name for name in required + key):
            raise ValueError("Invalid column name")
        result = check(args.csv_file, required, key)
    except (OSError, ValueError, KeyError, TypeError):
        result = failure("invalid_rules")
    print(json.dumps(result, ensure_ascii=True))
    return {"ready": 0, "not_ready": 1, "not_checked": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
