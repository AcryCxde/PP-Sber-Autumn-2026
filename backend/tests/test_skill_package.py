import io
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from backend import skill_package
from backend.skill_package import SKILL_NAME, SkillRules, build_skill_zip


SOURCE = {"project_id": "project-1", "run_id": "run-2", "artifact_id": "result-3", "version": 2}


def build() -> bytes:
    rules = SkillRules(requiredColumns=["Заявка", "Ответственный"], uniqueColumns=["Заявка", "Канал"])
    return build_skill_zip(rules, **SOURCE)


def unpack(tmp_path: Path) -> Path:
    with ZipFile(io.BytesIO(build())) as archive:
        archive.extractall(tmp_path)
    return tmp_path / SKILL_NAME


def run(skill: Path, csv_path: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(skill / "scripts/check_csv.py"), "--", str(csv_path)],
        cwd=skill.parent,
        check=False,
        capture_output=True,
        timeout=5,
    )
    assert not proc.stderr
    return proc.returncode, json.loads(proc.stdout)


def test_repeatable_archive_has_front_matter_and_provenance():
    snapshot = build()
    assert snapshot == build()
    with ZipFile(io.BytesIO(snapshot)) as archive:
        entries = archive.namelist()
        assert len(entries) == len(set(entries)) == 10
        assert all(path.startswith(SKILL_NAME + "/") for path in entries)
        assert archive.testzip() is None
        assert archive.read(f"{SKILL_NAME}/SKILL.md").decode().startswith(f"---\nname: {SKILL_NAME}\ndescription: ")
        assert "NOT_RUN" in archive.read(f"{SKILL_NAME}/REPORT.md").decode()
        assert json.loads(archive.read(f"{SKILL_NAME}/manifest.json")) == {
            "projectId": "project-1", "runId": "run-2", "artifactId": "result-3",
            "version": 2, "status": "not_run",
        }


def test_archive_rejects_missing_front_matter_opening(monkeypatch):
    monkeypatch.setattr(skill_package, "SKILL_MD", skill_package.SKILL_MD.removeprefix("---\n"))
    with pytest.raises(ValueError, match="SKILL.md"):
        build()


@pytest.mark.parametrize("columns", [[], ["   "], ["id", " id "], ["id\nnext"], ["a" * 129], [str(i) for i in range(33)]])
def test_rules_reject_empty_ambiguous_or_unbounded_columns(columns):
    with pytest.raises(ValidationError):
        SkillRules(requiredColumns=columns)


def test_generated_example_is_consistent_with_confirmed_rules(tmp_path):
    skill = unpack(tmp_path)
    code, report = run(skill, skill / "references/example.csv")
    assert code == 0
    assert report == {"status": "ready", "checkedRows": 1, "issueCount": 0, "issues": [], "issuesTruncated": False}


def test_packaged_script_checks_new_csv_and_leaves_source_untouched(tmp_path):
    skill = unpack(tmp_path)
    new_input = tmp_path / "новые заявки.csv"
    original = (
        "Заявка,Ответственный,Канал\r\n"
        '1,"Анна\r\nИмя",почта\r\n'
        " 1 , ,почта\r\n"
        "1,Борис,чат\r\n"
        "2,Саша,\r\n"
        "3,Алиса\r\n"
    ).encode("utf-8-sig")
    new_input.write_bytes(original)
    code, report = run(skill, new_input)
    assert code == 1
    assert report == {
        "status": "not_ready",
        "checkedRows": 5,
        "issueCount": 4,
        "issues": [
            {"code": "blank_value", "line": 4, "column": "Ответственный"},
            {"code": "duplicate_key", "line": 4, "firstLine": 2},
            {"code": "blank_key_value", "line": 6, "column": "Канал"},
            {"code": "wrong_column_count", "line": 7, "expected": 3, "actual": 2},
        ],
        "issuesTruncated": False,
    }
    assert new_input.read_bytes() == original


def test_missing_header_differs_from_unreadable_input(tmp_path):
    skill = unpack(tmp_path)
    new_input = tmp_path / "new.csv"
    assert run(skill, new_input)[0] == 2
    new_input.write_text("Заявка,ответственный,Канал\n1,Анна,почта\n", encoding="utf-8")
    code, report = run(skill, new_input)
    assert code == 1
    assert report["issues"] == [{"code": "missing_column", "column": "Ответственный", "line": 1}]
    new_input.write_text('Заявка,Ответственный,Канал\n1,"Анна,почта\n', encoding="utf-8")
    code, report = run(skill, new_input)
    assert code == 2
    assert report["status"] == "not_checked"
    assert report["issues"] == [{"code": "invalid_csv", "line": 2}]
