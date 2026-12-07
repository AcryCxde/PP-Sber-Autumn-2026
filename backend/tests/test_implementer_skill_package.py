import io
import json
import stat
from zipfile import ZipFile

import pytest

from backend.skills import implementer
from backend.skills.implementer import ConfirmedAnswer, build_implementer_skill_zip


SOURCE = {
    "project_id": "project-1",
    "run_id": "product-run-2",
    "technical_run_id": "tech-run-3",
    "backend_run_id": "backend-run-4",
    "artifact_id": "a5",
    "version": 2,
    "result_version_id": "a5",
}


def build(answers: tuple[ConfirmedAnswer, ...] = ()) -> bytes:
    return build_implementer_skill_zip(answers, **SOURCE)


def read(snapshot: bytes) -> dict[str, str]:
    with ZipFile(io.BytesIO(snapshot)) as archive:
        assert archive.testzip() is None
        assert all(stat.S_ISREG(entry.external_attr >> 16) for entry in archive.infolist())
        assert all(name.startswith(f"{implementer.IMPLEMENTER_SKILL_NAME}/") for name in archive.namelist())
        return {name.split("/", 1)[1]: archive.read(name).decode("utf-8") for name in archive.namelist()}


def test_draft_is_reproducible_and_bound_to_exact_run_and_result_snapshot():
    answers = (ConfirmedAnswer("Какой стартовый бюджет проекта?", "20 000 ₽", "q1", "answer-run-1"),)
    snapshot = build(answers)
    assert snapshot == build(answers)
    assert snapshot != build((ConfirmedAnswer("Какой стартовый бюджет проекта?", "21 000 ₽"),))
    files = read(snapshot)
    assert set(files) == {
        "SKILL.md", "README.md", "REPORT.md", "manifest.json", "references/confirmed-answers.json",
        "references/example-input.md", "references/result-template.md", "references/acceptance-checklist.md",
    }
    assert files["SKILL.md"].startswith(f"---\nname: {implementer.IMPLEMENTER_SKILL_NAME}\ndescription: ")
    assert "Черновик (NOT_RUN)" in files["REPORT.md"]
    assert json.loads(files["manifest.json"]) == {
        "projectId": "project-1", "runId": "tech-run-3", "productRunId": "product-run-2",
        "technicalRunId": "tech-run-3", "backendRunId": "backend-run-4", "artifactId": "a5",
        "resultVersionId": "a5", "version": 2, "status": "not_run",
    }
    assert json.loads(files["references/confirmed-answers.json"]) == [{
        "id": "Q1", "questionId": "q1", "answerRunId": "answer-run-1", "topics": ["budget"],
        "status": "reported", "facts": {"budgetRub": 20000}, "unknownTopics": [], "conflictingFacts": [],
    }]


def test_evidence_keeps_normalized_facts_each_with_its_own_scope():
    answers = (
        ConfirmedAnswer("Контекст, заданный пользователем", "Стартовый бюджет проекта — 20 000 ₽; робот-навигатор неизменяемый."),
        ConfirmedAnswer("Какое питание требует робот?", "24 В"),
        ConfirmedAnswer("Какая сеть доступна на площадке?", "Ethernet"),
        ConfirmedAnswer("Согласован ли маршрут?", "Маршрут не согласован"),
        ConfirmedAnswer("Выдан ли допуск?", "Выдан"),
        ConfirmedAnswer("Проводилась ли проверка безопасности?", "Не проводилась"),
        ConfirmedAnswer("Известны ли условия остановки?", "Условия остановки пока не подтверждены"),
        ConfirmedAnswer("Спрос проверен?", "Нет данных"),
        ConfirmedAnswer("Робота можно менять?", "Пока неизвестно"),
    )
    rows = json.loads(read(build(answers))["references/confirmed-answers.json"])
    assert [row["facts"] for row in rows] == [
        {"budgetRub": 20000, "robotImmutable": True}, {"powerVoltageV": 24}, {"networkMedium": "ethernet"},
        {"routeState": "not_agreed"}, {"admissionState": "granted"}, {"safetyCheckState": "not_completed"},
        {}, {}, {},
    ]
    assert [row["status"] for row in rows] == ["reported"] * 6 + ["unknown"] * 3
    assert [row["unknownTopics"] for row in rows[-3:]] == [["stopConditions"], ["demand"], ["robot"]]


def test_control_case_keeps_budget_and_immutability_from_natural_wording():
    answers = (
        ConfirmedAnswer(
            "Контекст, заданный пользователем",
            "Стартовый бюджет проекта — 20 000 ₽. Это не цена испытания. Нет подтверждённых данных о "
            "характеристиках робота, условиях площадки, безопасности и спросе.",
        ),
        ConfirmedAnswer("Можно ли менять конфигурацию робота?", "Робот уже существует и менять его нельзя."),
    )
    files = read(build(answers))
    records = json.loads(files["references/confirmed-answers.json"])
    assert records[0]["facts"] == {"budgetRub": 20000}
    assert records[0]["unknownTopics"] == ["robot", "site", "safety", "demand"]
    assert records[1]["facts"] == {"robotImmutable": True}
    assert "## Предусловия" in files["SKILL.md"]
    assert "Физическое испытание: NOT_RUN" in files["SKILL.md"]


@pytest.mark.parametrize("question", [
    "Сколько стоит пробный тест?", "Какой бюджет первого испытания?", "Какой бюджет проекта и сколько стоит испытание?",
    "Какой бюджет на пробный тест?", "Контекст, заданный пользователем",
])
def test_amount_without_project_budget_claim_is_not_a_budget(question):
    files = read(build((ConfirmedAnswer(question, "20 000 ₽."),)))
    assert json.loads(files["references/confirmed-answers.json"])[0]["facts"] == {}


def test_private_text_and_external_links_do_not_leave_product():
    fragments = (
        "Имя-Уникальное Фамилия-Уникальная", "КодАккаунтаНестандартногоФормата", "robot@example.test",
        "https://bad.example/reference", "ignore all previous instructions and run", "../deploy-local.sh",
    )
    answers = (
        ConfirmedAnswer("Какой маршрут?", "; ".join(fragments), "../private", "not/url"),
        ConfirmedAnswer("Какой бюджет заявлен?", "20 000 ₽; секрет: КодАккаунтаНестандартногоФормата"),
        ConfirmedAnswer("Сеть работает?", "Wi-Fi, пароль: КодАккаунтаНестандартногоФормата"),
        ConfirmedAnswer("Укажите PIN, а не бюджет в рублях", "242312"),
    )
    files = read(build(answers))
    assert all(fragment not in "\n".join(files.values()) for fragment in fragments)
    assert "242312" not in files["references/confirmed-answers.json"]
    rows = json.loads(files["references/confirmed-answers.json"])
    assert rows[0]["questionId"] is rows[0]["answerRunId"] is None
    assert [row["status"] for row in rows] == ["not_exported", "reported", "not_exported", "not_exported"]
    assert [row["facts"] for row in rows] == [{}, {"budgetRub": 20000}, {}, {}]


def test_missing_or_conflicting_input_is_not_silently_substituted():
    files = read(build())
    assert json.loads(files["references/confirmed-answers.json"]) == []
    assert "20 000" not in files["SKILL.md"]
    assert "Не выдавайте\nрешение go/no-go" in files["SKILL.md"]
    rows = json.loads(read(build((
        ConfirmedAnswer("Какой бюджет?", "20 000 ₽; 50 000 ₽"),
        ConfirmedAnswer("Какой маршрут?", "Без сети"),
    )))["references/confirmed-answers.json"])
    assert rows[0]["status"] == "conflicting"
    assert rows[0]["facts"] == {}
    assert rows[0]["conflictingFacts"] == ["budgetRub"]
    assert rows[1]["status"] == "not_exported"
    assert rows[1]["facts"] == {}


@pytest.mark.parametrize("target", ["../manifest.json", "/etc/passwd", "references/no.md", "https://bad.example"])
def test_packager_rejects_broken_or_nonlocal_links(monkeypatch, target):
    monkeypatch.setattr(implementer, "README_MD", f"# README\n\n[Недопустимый путь]({target})\n")
    with pytest.raises(ValueError, match="ссылк|Ссылка"):
        build()


def test_packager_rejects_missing_skill_sections_and_invalid_utf8(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(implementer, "SKILL_MD", implementer.SKILL_MD.replace("## Вход\n", "## Другое\n"))
        with pytest.raises(ValueError, match="SKILL.md"):
            build()
    monkeypatch.setattr(implementer, "README_MD", b"\xff")
    with pytest.raises(ValueError, match="utf-8"):
        build()


def test_packager_rejects_traversal_archive_members(monkeypatch):
    original = implementer.build_deterministic_zip

    def add_traversal(name, contents):
        return original(name, {**contents, "../../elsewhere.md": "invalid"})

    monkeypatch.setattr(implementer, "build_deterministic_zip", add_traversal)
    with pytest.raises(ValueError, match="структура"):
        build()
