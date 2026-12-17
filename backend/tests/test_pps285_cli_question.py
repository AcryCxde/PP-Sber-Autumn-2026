"""The noninteractive CLI turns a scoped role frame into a real product question."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from sqlalchemy import select

from backend import main
from backend.db import Database
from backend.models import ProjectRun, Run
from backend.product import CLI_QUESTION_MARKER, parse_cli_question
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app, write_tool_events
from backend.tests.test_product_api import plan, post, wait_run


ASK = "Есть ли документ о штатной остановке робота?"


def frame(question):
    return CLI_QUESTION_MARKER + " " + json.dumps({"question": question}, ensure_ascii=False)


def begin(client, *, role="implementer"):
    body = plan(
        title="Неизменяемый робот", goal="Проверить безопасный минимальный шаг без запуска",
        answers=["Робот неизменяемый", "Документы не предоставлены", "Бюджет проекта 20 000 ₽"],
        team=[role],
    )
    project_id = post(client, "projects", body).json()["id"]
    started = post(client, f"projects/{project_id}/runs", {**body, "stageId": "understand"})
    assert started.status_code == 201, started.text
    return project_id, started.json()["id"]


@pytest.mark.parametrize("stream_marker", [False, True])
def test_noninteractive_cli_marker_opens_question_and_answer_completes_same_product_run(
    tmp_path, monkeypatch, stream_marker,
):
    app = make_app(tmp_path)
    calls = []

    async def start_claude(prompt, workspace, session=None, *, permission_mode):
        calls.append((prompt, session))
        if len(calls) == 1:
            assert session is None and CLI_QUESTION_MARKER in prompt
            assert "Ответа дождись до сохранения документов" in prompt
            lines = claude_lines(frame(ASK))
            return FakeProcess(lines if stream_marker else [lines[0], lines[-1]])
        assert len(calls) == 2 and session == "session-1"
        assert ASK in prompt and "Неизвестно" in prompt and "Не повторяй этот вопрос" in prompt
        lines = claude_lines("Документ сохранён")
        lines[1:1] = write_tool_events("coreteams/options.md", "# Неизвестные\nЗапросить документ")
        return FakeProcess(lines)

    monkeypatch.setattr(main, "start_claude", start_claude)
    with TestClient(app) as client:
        sign_in(client)
        project_id, run_id = begin(client)
        waiting = wait_run(client, project_id, run_id)
        assert waiting["status"] == "waiting_for_input" and waiting["artifacts"] == []
        assert waiting["question"]["questions"] == [{
            "text": ASK, "header": None, "options": [], "multi_select": False, "allow_custom": True,
        }]
        assert CLI_QUESTION_MARKER not in json.dumps(waiting)
        async def technical_ids():
            async with app.state.database.session() as db:
                return list(await db.scalars(
                    select(Run.id).join(ProjectRun, ProjectRun.run_id == Run.id)
                    .where(ProjectRun.product_run_id == run_id)
                ))

        ids = client.portal.call(technical_ids)
        assert ids == [waiting["question"]["id"].split(":")[0]]
        route = f"projects/{project_id}/runs/{run_id}/answers"
        body = {"questionId": waiting["question"]["id"], "answers": {ASK: "Неизвестно"}}
        key = str(uuid4())
        answered = post(client, route, body, key)
        assert answered.status_code == 200 and answered.json()["id"] == run_id, answered.text
        done = wait_run(client, project_id, run_id)
        assert post(client, route, body, key).status_code == 200
        assert post(client, route, {**body, "answers": {ASK: "Да"}}, key).status_code == 409
        assert client.portal.call(technical_ids) == ids
        assert done["id"] == run_id and done["status"] == "completed" and "question" not in done
        assert CLI_QUESTION_MARKER not in json.dumps(done)
        assert done["artifacts"][0]["content"] == "# Неизвестные\nЗапросить документ"
        assert any(message["text"] == "Неизвестно" for message in done["messages"])


@pytest.mark.parametrize("violation", ["malformed", "multiple", "duplicate-key", "draft", "repeat"])
def test_cli_rejects_bad_question_turn_without_exposing_control_text(tmp_path, monkeypatch, violation):
    calls = 0

    async def start_claude(prompt, workspace, session=None, *, permission_mode):
        nonlocal calls
        calls += 1
        output = frame(ASK)
        if violation == "malformed":
            output = "Лишний текст\n" + output
        elif violation == "multiple":
            output = frame(ASK + " Есть ли маршрут?")
        elif violation == "duplicate-key":
            output = CLI_QUESTION_MARKER + ' {"question":"Есть ли маршрут?","question":"Есть ли допуск?"}'
        lines = claude_lines(output)
        if violation == "draft":
            lines[1:1] = write_tool_events("coreteams/options.md", "# Утечка черновика")
        return FakeProcess(lines)

    monkeypatch.setattr(main, "start_claude", start_claude)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project_id, run_id = begin(client)
        done = wait_run(client, project_id, run_id)
        if violation == "repeat":
            assert done["status"] == "waiting_for_input"
            answered = post(client, f"projects/{project_id}/runs/{run_id}/answers", {
                "questionId": done["question"]["id"], "answers": {ASK: "Да"},
            })
            assert answered.status_code == 200
            done = wait_run(client, project_id, run_id)
        assert done["status"] == "failed", done
        assert done["artifacts"] == [] and "question" not in done
        assert CLI_QUESTION_MARKER not in json.dumps(done)


def test_unrelated_cli_product_role_keeps_ordinary_text_behavior(tmp_path, monkeypatch):
    async def start_claude(prompt, workspace, session=None, *, permission_mode):
        assert CLI_QUESTION_MARKER not in prompt
        return FakeProcess(claude_lines(frame(ASK)))

    monkeypatch.setattr(main, "start_claude", start_claude)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project_id, run_id = begin(client, role="editor")
        done = wait_run(client, project_id, run_id)
        assert done["status"] == "completed"
        assert "question" not in done
        assert any(message["text"] == frame(ASK) for message in done["messages"])


def test_implementer_cli_also_accepts_one_denied_native_question_without_model_routing(tmp_path, monkeypatch):
    async def start_claude(prompt, workspace, session=None, *, permission_mode):
        tool = {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "ask-1", "name": "AskUserQuestion", "input": {"questions": [{
                "question": ASK, "header": "Безопасность", "options": [{"label": "Неизвестно"}],
            }]},
        }]}}
        return FakeProcess([
            claude_lines("unused")[0], json.dumps(tool), json.dumps({
                "type": "result", "is_error": False, "session_id": "session-1",
                "permission_denials": [{"tool_name": "AskUserQuestion"}],
            }),
        ])

    monkeypatch.setattr(main, "start_claude", start_claude)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project_id, run_id = begin(client)
        waiting = wait_run(client, project_id, run_id)
        assert waiting["status"] == "waiting_for_input" and waiting["artifacts"] == []
        question = waiting["question"]["questions"][0]
        assert question["text"] == ASK and question["options"] == [{"label": "Неизвестно", "description": None}]


def test_implementer_question_survives_restart(tmp_path, monkeypatch):
    async def start(prompt, workspace, session=None, **kwargs):
        if session is None:
            return FakeProcess(claude_lines(frame(ASK)))
        assert session == "session-1" and "Нет" in prompt
        return FakeProcess(claude_lines("Готово"))

    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, rid = begin(client)
        question = wait_run(client, pid, rid)["question"]

    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted, cookies=cookies) as client:
        assert wait_run(client, pid, rid)["question"] == question
        response = post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": question["id"], "answers": {ASK: "Нет"},
        })
        assert response.status_code == 200
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed"
        assert [message["text"] for message in done["messages"]].count("Нет") == 1


@pytest.mark.parametrize("multi", [True, False])
def test_cli_choice_frame(multi):
    data = {"question": ASK, "options": ["Email", "Chat"], "multiSelect": multi}
    assert parse_cli_question(CLI_QUESTION_MARKER + " " + json.dumps(data)) == {
        "text": ASK, "options": [{"label": "Email"}, {"label": "Chat"}], "multi_select": multi,
    }


@pytest.mark.parametrize("options", [[], ["A"], ["A", " a "], ["A", 1], ["A", "B\nC"], ["A", "B?"]])
def test_invalid_cli_choices(options):
    data = {"question": ASK, "options": options}
    assert parse_cli_question(CLI_QUESTION_MARKER + " " + json.dumps(data)) is None
