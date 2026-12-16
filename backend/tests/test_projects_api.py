"""Проекты CoreTeams: подготовка, этапы с версиями, материалы и изоляция владельца."""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import backend.materials as materials
import backend.main as main_module
from backend.db import Database
from backend.tests.auth_helpers import PASSWORD, sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app


class FakeClaude:
    """Отвечает документом этапа и запоминает промпты и содержимое materials/."""

    def __init__(self):
        self.prompts: list[str] = []
        self.materials: list[dict[str, bytes]] = []

    async def __call__(self, prompt, workspace, resume_session_id=None, *, permission_mode=None):
        del resume_session_id, permission_mode
        self.prompts.append(prompt)
        folder = Path(workspace) / "materials"
        self.materials.append(
            {item.name: item.read_bytes() for item in folder.iterdir()} if folder.is_dir() else {}
        )
        return FakeProcess(claude_lines(f"# Результат {len(self.prompts)}\nТекст версии"))


@pytest.fixture
def claude(monkeypatch) -> FakeClaude:
    fake = FakeClaude()
    monkeypatch.setattr(main_module, "start_claude", fake)
    return fake


def project_command(project_id: str, kind: str = "stage", text: str | None = None, **extra) -> dict:
    return {
        "type": "project.run",
        "project_id": project_id,
        "client_request_id": extra.pop("client_request_id", str(uuid4())),
        "kind": kind,
        "text": text,
    }


def run_project(client: TestClient, command: dict) -> list[dict]:
    events = []
    with client.websocket_connect("/ws") as websocket:
        websocket.send_json(command)
        while True:
            event = websocket.receive_json()
            events.append(event)
            if event["type"] in {"run.completed", "run.failed", "run.outcome_unknown", "command.error"}:
                return events


def ready_project(client: TestClient, *, example: bool = True) -> dict:
    project = client.post("/api/projects", json={"example": example}).json()
    return client.patch(
        f"/api/projects/{project['id']}",
        json={"answers": [["Больше практики"], ["Аудитория смешанная"], []], "custom": ["", "", "Тон автора"]},
    ).json()


def test_example_project_is_prefilled_and_listed(tmp_path) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        created = client.post("/api/projects", json={"example": True})
        listed = client.get("/api/projects").json()
        conversations = client.get("/api/conversations").json()
        standalone = client.get("/api/conversations?standalone=true").json()

    assert created.status_code == 201
    body = created.json()
    assert body["scenario"] == "course" and body["example"] is True
    assert body["name"] == "Исследования для начинающих дизайнеров"
    assert body["status"] == body["phase"] == "draft"
    assert [role["name"] for role in body["team"]] == ["Методист", "Исследователь аудитории", "Редактор"]
    assert [item["id"] for item in listed] == [body["id"]]
    # У проекта свой диалог владельца: он виден и в истории.
    assert [item["id"] for item in conversations] == [body["conversation_id"]]
    assert standalone == []


def test_full_journey_with_revision_and_approvals(tmp_path, claude) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        project = ready_project(client)
        project_id = project["id"]
        upload = client.post(
            f"/api/projects/{project_id}/files",
            files={"file": ("программа.md", "# Программа курса".encode(), "text/markdown")},
        )
        assert upload.status_code == 201

        first = run_project(client, project_command(project_id))
        assert first[-1]["type"] == "run.completed"
        state = client.get(f"/api/projects/{project_id}").json()
        assert state["status"] == "active" and state["phase"] == "review"
        assert state["results"][0][0]["content"].startswith("# Результат 1")

        # Задача уже передана команде: её не переписать, а дополнения — можно.
        assert client.patch(f"/api/projects/{project_id}", json={"problem": "другое"}).status_code == 409
        assert client.patch(f"/api/projects/{project_id}", json={"note": "Учесть выходные"}).status_code == 200

        revised = run_project(client, project_command(project_id, "revision", "Добавить риски"))
        assert revised[-1]["type"] == "run.completed"
        state = client.get(f"/api/projects/{project_id}").json()
        assert [item["version"] for item in state["results"][0]] == [1, 2]

        assert client.post(f"/api/projects/{project_id}/approve").json()["phase"] == "idle"
        run_project(client, project_command(project_id))
        client.post(f"/api/projects/{project_id}/approve")
        run_project(client, project_command(project_id))
        final = client.post(f"/api/projects/{project_id}/approve").json()
        done = client.post(f"/api/projects/{project_id}/finish").json()

    # Первый промпт собран из задачи, ответов и материалов, которые реально дошли до Claude.
    assert "Ученики долго изучают теорию" in claude.prompts[0]
    assert "Больше практики" in claude.prompts[0] and "Тон автора" in claude.prompts[0]
    assert "программа.md" in claude.prompts[0]
    assert claude.materials[0] == {"программа.md": "# Программа курса".encode()}
    # Доработка видит текущую версию и замечание; уточнение попадает в следующие запуски.
    assert "# Результат 1" in claude.prompts[1] and "Добавить риски" in claude.prompts[1]
    assert "Учесть выходные" in claude.prompts[1]
    # Следующий этап опирается на одобренную (последнюю) версию предыдущего.
    assert "Этап 2 из 3" in claude.prompts[2] and "# Результат 2" in claude.prompts[2]
    assert final["status"] == "ready"
    assert [item[-1]["accepted"] for item in final["results"]] == [True, True, True]
    assert final["results"][0][0]["accepted"] is False
    assert done["status"] == "done"
    assert final["runs_count"] == 4


def test_facilitator_starts_a_draft_from_one_message(tmp_path, claude) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project = client.post("/api/projects", json={"example": False}).json()
        project_id = project["id"]
        empty = run_project(client, project_command(project_id, "facilitate", "   "))
        assert empty[-1]["type"] == "command.error"
        assert client.get(f"/api/projects/{project_id}").json()["status"] == "draft"

        text = "Сравнить варианты запуска пилотного курса для новых дизайнеров."
        command = project_command(project_id, "facilitate", text)
        assert run_project(client, command)[-1]["type"] == "run.completed"
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(command)
            assert websocket.receive_json()["idempotent_replay"] is True
        changed = run_project(client, {**command, "text": "Другая задача"})
        assert changed[-1]["code"] == "idempotency_conflict"
        duplicate = run_project(client, project_command(project_id, "facilitate", text))
        assert duplicate[-1]["type"] == "command.error"
        result = client.get(f"/api/projects/{project_id}").json()

    assert result["phase"] == "review" and result["stage"] == 0
    assert result["problem"] == text and result["name"] == text
    assert result["facilitator_history"] == [{"role": "user", "text": text}]
    assert result["runs_count"] == len(claude.prompts) == 1
    assert all(phrase in claude.prompts[0] for phrase in (text, "AskUserQuestion", "subagent_type", "Core Team Framework"))


def test_agent_question_gates_progress_and_answer_is_passed_to_next_stage(tmp_path, monkeypatch) -> None:
    prompts = []

    async def claude(prompt, workspace, resume_session_id=None, *, permission_mode=None):
        prompts.append(prompt)
        return FakeProcess(claude_lines("# Результат\nПроверим вариант.\nВопрос перед следующим этапом: Какой вариант проверить первым?"))

    monkeypatch.setattr(main_module, "start_claude", claude)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        created = client.post("/api/projects", json={"example": False}).json()
        path = f"/api/projects/{created['id']}"
        assert run_project(client, project_command(created["id"], "facilitate", "Проверим варианты"))[-1]["type"] == "run.completed"
        reviewed = client.get(path).json()
        gate = reviewed["transition_gate"]
        assert gate["question"] == "Какой вариант проверить первым?"
        assert gate["answered"] is False
        assert "Вопрос перед следующим этапом" not in reviewed["results"][0][0]["content"]
        assert client.post(f"{path}/approve").status_code == 409
        assert client.post(f"{path}/approve", json={"run_id": gate["run_id"], "answer": "  "}).status_code == 409
        assert client.post(f"{path}/transition-answer", json={"run_id": str(uuid4()), "answer": "Первый"}).status_code == 409
        assert client.post(f"{path}/transition-answer", json={"run_id": gate["run_id"], "answer": "  "}).status_code == 409
        answer = "Сначала проверим бумажный журнал"
        saved = client.post(f"{path}/transition-answer", json={"run_id": gate["run_id"], "answer": answer})
        assert saved.status_code == 200 and saved.json()["stage"] == 0
        assert saved.json()["phase"] == "review" and not saved.json()["results"][0][0]["accepted"]
        assert saved.json()["transition_gate"]["answered"] is True
        assert saved.json()["chat"][-1]["text"] == answer
        assert client.get(path).json()["transition_gate"]["answered"] is True
        approved = client.post(f"{path}/approve", json={"run_id": gate["run_id"]})
        assert approved.status_code == 200 and approved.json()["stage"] == 1
        assert approved.json()["chat"][-1]["text"] == answer
        assert run_project(client, project_command(created["id"]))[-1]["type"] == "run.completed"
        assert client.get(path).json()["transition_gate"] is not None
        stale = client.post(f"{path}/approve", json={"run_id": gate["run_id"]})
        assert stale.status_code == 409

    assert answer in prompts[1] and gate["question"] in prompts[1]


def test_facilitator_keeps_all_unanswered_questions_until_resolved(tmp_path, monkeypatch) -> None:
    questions = [f"Что выберем для пункта {index}?" for index in range(1, 7)]
    prompts = []

    async def claude(prompt, workspace, resume_session_id=None, *, permission_mode=None):
        prompts.append(prompt)
        if len(prompts) == 1:
            return FakeProcess(claude_lines("\n".join(f"Открытый вопрос: {question}" for question in questions)))
        return FakeProcess(claude_lines("# Результат\nПодтверждённый план"))

    monkeypatch.setattr(main_module, "start_claude", claude)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project = client.post("/api/projects", json={"example": False}).json()
        path = f"/api/projects/{project['id']}"
        run_project(client, project_command(project["id"], "facilitate", "Планируем пилот"))
        first = client.get(path).json()
        assert first["phase"] == "failed" and first["error_code"] == "runner_question_unavailable"
        assert first["question"] is None and not first["results"][0]
        assert first["transition_gate"] is None
        assert client.post(f"{path}/approve").status_code == 409
        answer = run_project(client, {**project_command(project["id"], "answer"), "answers": ["А"]})
        assert answer[-1]["code"] == "project_state_conflict"
        assert len(prompts) == 1

        run_project(client, project_command(project["id"]))
        assert all(question in prompts[-1] for question in questions)


def test_cli_question_resumes_same_run_after_backend_restart(tmp_path, monkeypatch) -> None:
    questions = ["Какая площадка доступна?", "На какой день она согласована?"]
    calls = []

    async def start(prompt, workspace, resume_session_id=None, *, permission_mode=None):
        calls.append((prompt, resume_session_id))
        if len(calls) > len(questions):
            return FakeProcess(claude_lines("# План согласован"))
        lines = claude_lines("")
        lines[1] = json.dumps({
            "type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "ask", "name": "AskUserQuestion",
                "input": {"questions": [{"question": questions[len(calls) - 1], "options": []}]},
            }]},
        })
        return FakeProcess(lines)

    def wait_for(client, path, phase):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = client.get(path).json()
            if state["phase"] == phase:
                return state
            time.sleep(0.03)
        pytest.fail(f"Expected {phase}, got {state['phase']}")

    monkeypatch.setattr(main_module, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        project = client.post("/api/projects", json={"example": False}).json()
        path = f"/api/projects/{project['id']}"
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(project_command(project["id"], "facilitate", "Планируем пилот"))
            accepted = websocket.receive_json()
        assert accepted["type"] == "run.accepted"
        run_id = accepted["run_id"]

        first = wait_for(client, path, "waiting")
        first_reply = {
            "run_id": run_id, "question_id": first["question_id"],
            "request_id": str(uuid4()), "answer": "Студия",
        }
        assert client.post(f"{path}/cli-answer", json=first_reply).status_code == 200
        second = wait_for(client, path, "waiting")
        assert second["question"][0]["text"] == questions[1]
        assert second["question_id"] != first["question_id"]

    restarted_app = main_module.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted_app, cookies=cookies) as client:
        reopened = client.get(path).json()
        assert reopened["phase"] == "waiting"
        assert reopened["technical_run_id"] == reopened["active_run_id"] == run_id
        assert reopened["question_id"] == second["question_id"]
        assert reopened["question"] == second["question"]
        assert reopened["chat"] == second["chat"]
        assert client.post(f"{path}/cli-answer", json=first_reply).status_code == 200
        assert client.post(f"{path}/approve").status_code == 409
        second_reply = {
            "run_id": run_id, "question_id": reopened["question_id"],
            "request_id": str(uuid4()), "answer": "Во вторник",
        }
        assert client.post(f"{path}/cli-answer", json=second_reply).status_code == 200
        final = wait_for(client, path, "review")
        assert final["technical_run_id"] == final["results"][0][0]["run_id"] == run_id
        assert final["runs_count"] == 1
        assert [item["text"] for item in final["chat"]].count("Во вторник") == 1
        assert final["duration_ms"] == 3750

    assert [session_id for _, session_id in calls] == [None, "session-1", "session-1"]
    assert "Во вторник" in calls[-1][0]


def test_invalid_transitions_are_rejected(tmp_path, claude) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        empty = client.post("/api/projects", json={"example": False}).json()
        incomplete = run_project(client, project_command(empty["id"]))
        project = ready_project(client)
        early_revision = run_project(client, project_command(project["id"], "revision", "Сразу"))
        answer = run_project(client, project_command(project["id"], "answer", "Да"))
        approve = client.post(f"/api/projects/{project['id']}/approve")
        finish = client.post(f"/api/projects/{project['id']}/finish")
        run_project(client, project_command(project["id"]))
        second_start = run_project(client, project_command(project["id"]))
        bad_scenario = client.patch(f"/api/projects/{empty['id']}", json={"scenario": "crypto"})

    assert incomplete[-1]["code"] == "project_incomplete"
    assert early_revision[-1]["code"] == "project_state_conflict"
    assert answer[-1]["code"] == "project_state_conflict"
    assert approve.status_code == finish.status_code == 409
    assert second_start[-1]["code"] == "project_state_conflict"
    assert bad_scenario.status_code == 422
    assert len(claude.prompts) == 1


def test_repeated_client_request_replays_without_new_run(tmp_path, claude) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        project = ready_project(client)
        command = project_command(project["id"])
        run_project(client, command)
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(command)
            replay = websocket.receive_json()

    assert replay["type"] == "run.accepted" and replay["idempotent_replay"] is True
    assert len(claude.prompts) == 1


def test_upload_rules(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(materials, "MAX_FILE_BYTES", 10)
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        project_id = client.post("/api/projects", json={}).json()["id"]
        url = f"/api/projects/{project_id}/files"
        script = client.post(url, files={"file": ("run.sh", b"echo", "text/plain")})
        large = client.post(url, files={"file": ("big.txt", b"x" * 11, "text/plain")})
        traversal = client.post(url, files={"file": ("../../etc/notes.txt", b"ok", "text/plain")})
        replaced = client.post(url, files={"file": ("notes.txt", b"new", "text/plain")})
        files = replaced.json()["files"]
        removed = client.delete(f"{url}/{files[0]['id']}")

    assert script.status_code == 415
    assert large.status_code == 413
    assert traversal.status_code == 201 and traversal.json()["files"][0]["name"] == "notes.txt"
    # То же имя заменяет файл, а не дублирует его.
    assert [(item["name"], item["size_bytes"]) for item in files] == [("notes.txt", 3)]
    assert removed.json()["files"] == []


def test_foreign_project_is_hidden(tmp_path, claude) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client, "beta@example.com")
        client.cookies.clear()
        sign_in(client)
        project = ready_project(client)
        project_id = project["id"]
        client.post(f"/api/projects/{project_id}/files", files={"file": ("a.md", b"secret", "text/markdown")})
        run_project(client, project_command(project_id))

        client.cookies.clear()
        client.post("/api/auth/login", json={"email": "beta@example.com", "password": PASSWORD})
        base = f"/api/projects/{project_id}"
        responses = [
            client.get(base),
            client.patch(base, json={"note": "чужое"}),
            client.post(f"{base}/files", files={"file": ("b.md", b"x", "text/markdown")}),
            client.delete(f"{base}/files/{project['files'][0]['id'] if project['files'] else 'x'}"),
            client.post(f"{base}/approve"),
            client.post(f"{base}/finish"),
            client.delete(base),
        ]
        foreign_run = run_project(client, project_command(project_id, "revision", "чужое"))
        listed = client.get("/api/projects").json()

    assert [item.status_code for item in responses] == [404] * len(responses)
    assert foreign_run[-1]["code"] == "project_not_found"
    assert listed == []
    assert len(claude.prompts) == 1


def test_deleted_project_disappears(tmp_path, claude) -> None:
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        project_id = ready_project(client)["id"]
        assert client.delete(f"/api/projects/{project_id}").status_code == 204
        assert client.get(f"/api/projects/{project_id}").status_code == 404
        assert client.get("/api/projects").json() == []
        assert client.get("/api/conversations").json() == []


def test_stage_result_is_last_message_not_interim_replies(tmp_path, monkeypatch) -> None:
    lines = claude_lines("# Карта проблем и концепция\nИтог")
    interim = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Изучаю материалы…"}]}})
    lines.insert(1, interim)

    async def fake_start_claude(prompt, workspace, resume_session_id=None, *, permission_mode=None):
        del prompt, workspace, resume_session_id, permission_mode
        return FakeProcess(list(lines))

    monkeypatch.setattr(main_module, "start_claude", fake_start_claude)
    app = make_app(tmp_path)

    with TestClient(app) as client:
        sign_in(client)
        project = ready_project(client)
        run_project(client, project_command(project["id"]))
        state = client.get(f"/api/projects/{project['id']}").json()

    assert [item["content"] for item in state["results"][0]] == ["# Карта проблем и концепция\nИтог"]


def test_plain_cli_question_cannot_be_approved(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines("Кто будет аудиторией пилота?"))

    monkeypatch.setattr(main_module, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid = client.post("/api/projects", json={"example": False}).json()["id"]
        events = run_project(client, project_command(pid, "facilitate", "Планируем пилот"))
        assert events[-1]["type"] == "run.failed"
        state = client.get(f"/api/projects/{pid}").json()
        assert state["phase"] == "failed" and not state["results"][0]
        assert client.post(f"/api/projects/{pid}/approve").status_code == 409


def test_paused_projects_release_slots_and_reuse_answers_across_stages(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    active = peak = 0
    prompts = []

    async def start(prompt, workspace, resume_session_id=None, **kwargs):
        nonlocal active, peak
        prompts.append(prompt)
        if "Продолжи текущий этап" in prompt:
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.3)
            active -= 1
            return FakeProcess(claude_lines("# План пилота"))
        lines = claude_lines("")
        lines[1] = json.dumps({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "ask", "name": "AskUserQuestion",
            "input": {"questions": [{"question": "Кто будет аудиторией пилота?", "options": []}]},
        }]}})
        return FakeProcess(lines)

    def wait_phase(path, phase):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = client.get(path).json()
            if state["phase"] == phase:
                return state
            time.sleep(0.03)
        pytest.fail(f"Expected {phase}, got {state['phase']}")

    monkeypatch.setattr(main_module, "start_claude", start)
    with TestClient(app) as client:
        sign_in(client)
        paused = {}
        for _ in range(5):
            pid = client.post("/api/projects", json={"example": False}).json()["id"]
            path = f"/api/projects/{pid}"
            with client.websocket_connect("/ws") as ws:
                ws.send_json(project_command(pid, "facilitate", "Планируем пилот"))
                accepted = ws.receive_json()
                assert accepted["type"] == "run.accepted"
            waiting = wait_phase(path, "waiting")
            paused[path] = {
                "run_id": accepted["run_id"], "question_id": waiting["question_id"],
                "request_id": str(uuid4()), "answer": "Сотрудники компании",
            }
        for path, body in paused.items():
            assert client.post(f"{path}/cli-answer", json=body).status_code == 200
        for path, body in paused.items():
            assert wait_phase(path, "review")["technical_run_id"] == body["run_id"]
        assert 0 < peak <= app.state.settings.max_concurrent_runs
        gate = client.get(path).json()["transition_gate"]
        assert client.post(f"{path}/transition-answer", json={
            "run_id": gate["run_id"], "answer": "Начать с пилота",
        }).status_code == 200
        assert client.post(f"{path}/approve", json={"run_id": gate["run_id"]}).json()["stage"] == 1
        with client.websocket_connect("/ws") as ws:
            ws.send_json(project_command(pid))
            assert ws.receive_json()["type"] == "run.accepted"
        wait_phase(path, "review")
        assert "Сотрудники компании" in prompts[-1]
