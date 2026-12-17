"""Server-owned preparation, accepted evidence and the opt-in execution gate."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event as ThreadEvent
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import main
from backend.db import Database
from backend.models import Event, Project, ProjectRun, Run, User
from backend.product import CLI_QUESTION_MARKER
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app, write_tool_events
from backend.tests.test_product_api import plan, post, wait_run
from backend.tests.databases import POSTGRES_URL
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_runner_executor import FakeRunner, make_runner_app as runner_app


def make_runner_app(tmp_path, docker):
    app = runner_app(tmp_path, docker)
    # This script fake bypasses the websocket handshake; advertise only the
    # capability it is explicitly standing in for in preparation tests.
    app.state.runner_manager.bridge.is_connected = lambda project: True
    app.state.runner_manager.bridge.supports = lambda project, capability: capability == "read_only_preparation_v1"
    return app


ASK = "Какое окно времени доступно для проверки?"
PLAN = {
    "summary": "Сначала уточнить условия, затем сравнить минимальные проверки.",
    "unknowns": ["Место пока неизвестно"],
    "stages": plan()["stages"],
}


def plan_frame(value=PLAN):
    return "CORETEAMS_PLAN " + json.dumps(value, ensure_ascii=False)


def begin(client, *, team=None):
    body = plan(workflow="facilitated", answers=["", "", ""], team=team or ["editor"])
    pid = post(client, "projects", body).json()["id"]
    result = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
    assert result.status_code == 201, result.text
    return pid, body, result.json()["id"]


def technical_ids(client, app, run_id):
    async def read():
        async with app.state.database.session() as db:
            return list(await db.scalars(select(Run.id).join(ProjectRun, ProjectRun.run_id == Run.id).where(
                ProjectRun.product_run_id == run_id,
            )))
    return client.portal.call(read)


def test_cli_preparation_metadata_failure_is_finalized(tmp_path, monkeypatch):
    failed_query = ThreadEvent()
    original = AsyncSession.scalar

    async def scalar(session, statement, *args, **kwargs):
        if (not failed_query.is_set() and "product_runs JOIN project_runs" in str(statement)
                and "project_runs.run_id =" in str(statement)):
            failed_query.set()
            raise RuntimeError("metadata unavailable")
        return await original(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid = begin(client)
        assert failed_query.wait(2)
        async def drained():
            import asyncio
            async with asyncio.timeout(2):
                while app.state.run_tasks:
                    await asyncio.sleep(0.01)
        client.portal.call(drained)
        result = client.get(f"/api/v2/projects/{pid}/runs/{rid}").json()
        assert result["status"] == "failed", result
        assert result["errorCode"] == "claude_request_failed"
        async def terminal_events():
            async with app.state.database.session() as db:
                return list(await db.scalars(select(Event.type).join(Run).join(ProjectRun).where(
                    ProjectRun.product_run_id == rid, Event.type.in_({"run.failed", "run.completed"}),
                )))
        assert client.portal.call(terminal_events) == ["run.failed"]


@pytest.mark.parametrize("team", [["editor"], ["implementer"]])
def test_same_cli_question_then_accepted_plan_gates_work(tmp_path, monkeypatch, team):
    calls = []

    async def start(prompt, workspace, session=None, *, permission_mode, preparation=False):
        assert preparation is (len(calls) < 2)
        calls.append((prompt, session))
        if len(calls) == 1:
            assert "CORETEAMS_PLAN" in prompt and CLI_QUESTION_MARKER in prompt
            persona = "ответственный за реализацию" if team == ["implementer"] else "принимающий решение"
            assert persona in prompt
            return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
        assert session == "session-1"
        if len(calls) == 2:
            assert "Два часа" in prompt and "CORETEAMS_PLAN" in prompt
            assert "сохрани документ" not in prompt
            return FakeProcess(claude_lines(plan_frame()))
        assert len(calls) == 3 and "Два часа" in prompt and PLAN["summary"] in prompt
        lines = claude_lines("Сохранено")
        lines[1:1] = write_tool_events("coreteams/options.md", "# Минимальная проверка")
        return FakeProcess(lines)

    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client, team=team)
        waiting = wait_run(client, pid, rid)
        assert waiting["facilitation"] is True and waiting["artifacts"] == []
        assert waiting["status"] == "waiting_for_input"
        ids = technical_ids(client, app, rid)
        assert ids == [waiting["question"]["id"].split(":")[0]]
        assert client.get("/api/projects").json() == []
        assert post(client, f"projects/{pid}/runs", {**body, "stageId": "understand"}).status_code == 409
        route = f"projects/{pid}/runs/{rid}/answers"
        answer = {"questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"}}
        key = str(uuid4())
        assert post(client, route, answer, key).status_code == 200
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["facilitatorPlan"] == PLAN
        assert done["artifacts"] == [] and "question" not in done
        assert technical_ids(client, app, rid) == ids
        assert post(client, route, answer, key).json() == done
        assert post(client, route, {**answer, "answers": {ASK: "Нет"}}, key).status_code == 409
        assert post(client, route, answer).status_code == 409
        assert "CORETEAMS_" not in json.dumps(done)
        terminal = client.get(f"/api/v2/projects/{pid}/runs/{rid}").json()
        for changed in (
            {"goal": "Другая задача"}, {"stages": [{"id": "forged", "title": "x", "goal": "x"}]},
            {"team": ["editor"] if team == ["implementer"] else ["implementer"]},
        ):
            rejected = post(client, f"projects/{pid}/runs", {
                **body, "stageId": "understand", "facilitationRunId": rid, **changed,
            })
            assert rejected.status_code == 409, rejected.text
        execution = {**body, "stageId": "understand", "facilitationRunId": rid, "team": team}
        accepted = post(client, f"projects/{pid}/runs", execution)
        assert accepted.status_code == 201, accepted.text
        result = wait_run(client, pid, accepted.json()["id"])
        assert result["status"] == "completed" and "facilitation" not in result
        assert len(calls) == 3
        assert "сначала обязательно задай" not in calls[-1][0]
        assert "вызови Agent" in calls[-1][0] and "доступных subagent_type" in calls[-1][0]
        assert "только роли, которые действительно ответили" in calls[-1][0]
        assert "вызови Agent" not in calls[0][0]
        if team == ["implementer"]:
            from backend.tests.test_pps285_implementer_api import approve, package, stored_evidence
            document = result["artifacts"][0]
            approve(client, pid, result["id"], document)
            _, files = package(
                client, f"/api/v2/projects/{pid}/runs/{result['id']}/artifacts/{document['id']}/implementer-skill",
                expected_version=1, expected_run=result["id"], expected_project=pid,
            )
            records = stored_evidence(files)
            assert any(item["questionId"] == answer["questionId"] and item["answerRunId"] == ids[0] for item in records)
            assert PLAN["summary"] not in json.dumps(records, ensure_ascii=False)
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == terminal
        assert post(client, f"projects/{pid}/runs", execution).status_code == 409


@pytest.mark.parametrize("team", [["editor"], ["implementer"]])
@pytest.mark.parametrize("question_mode", ["frame", "tool"])
def test_facilitated_execution_questions_resume_and_freeze_blocks_every_same_run_answer(tmp_path, monkeypatch, team, question_mode):
    calls = []
    async def start(prompt, workspace, session=None, **kwargs):
        calls.append((prompt, session, kwargs))
        if len(calls) == 1:
            return FakeProcess(claude_lines(plan_frame()))
        if len(calls) == 2:
            if question_mode == "frame":
                return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
            lines = claude_lines("private question preamble")
            lines.insert(1, json.dumps({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "ask-1", "name": "AskUserQuestion", "input": {"questions": [{"question": ASK}]},
            }]}}))
            result = json.loads(lines[-1])
            result["permission_denials"] = [{"tool_name": "AskUserQuestion"}]
            lines[-1] = json.dumps(result)
            return FakeProcess(lines)
        assert session == "session-1" and "Два часа" in prompt
        return FakeProcess(claude_lines("Работа завершена"))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        user = sign_in(client)
        pid, body, rid = begin(client, team=team)
        assert wait_run(client, pid, rid)["status"] == "completed"
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        eid = created.json()["id"]
        waiting = wait_run(client, pid, eid)
        assert waiting["status"] == "waiting_for_input", waiting
        assert "private question preamble" not in json.dumps(waiting)
        async def frozen(value):
            async with app.state.database.session() as db:
                current = await db.get(User, user["id"])
                current.ai_frozen = value
                await db.commit()
        client.portal.call(frozen, True)
        route = f"projects/{pid}/runs/{eid}/answers"
        answer = {"questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"}}
        assert post(client, route, answer).status_code == 403
        assert len(calls) == 2
        assert client.get(f"/api/v2/projects/{pid}/runs/{eid}").json() == waiting
        client.portal.call(frozen, False)
        assert post(client, route, answer).status_code == 200
        assert wait_run(client, pid, eid)["status"] == "completed"
        assert len(calls) == 3


@pytest.mark.parametrize("executor", ["cli", "runner"])
def test_final_plan_after_private_intermediate_prose_is_accepted(tmp_path, monkeypatch, executor):
    prose = "Приватная промежуточная заметка"
    if executor == "cli":
        async def start(*args, **kwargs):
            lines = claude_lines(plan_frame())
            lines.insert(1, json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": prose}]}}))
            return FakeProcess(lines)
        monkeypatch.setattr(main, "start_claude", start)
        app, runner = make_app(tmp_path), None
    else:
        docker = FakeDocker()
        app = make_runner_app(tmp_path, docker)
        def script(command, container):
            return [("run.started", {}), ("message.created", {"role_id": None, "text": prose}),
                    ("message.created", {"role_id": None, "text": plan_frame()}), ("run.completed", {})]
        runner = FakeRunner(app.state.runner_transport, docker, script)
        monkeypatch.setattr(app.state.runner_manager.bridge, "is_connected", lambda project: True)
        monkeypatch.setattr(app.state.runner_manager.bridge, "supports", lambda project, capability: True)
    with TestClient(app) as client:
        sign_in(client)
        if runner:
            runner.start()
        try:
            pid, _, rid = begin(client)
            done = wait_run(client, pid, rid)
            assert done["status"] == "completed" and done["facilitatorPlan"] == PLAN, done
            assert prose not in json.dumps(done, ensure_ascii=False)
            assert "CORETEAMS_" not in json.dumps(done)
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


@pytest.mark.parametrize("connected", [False, True])
def test_runner_preparation_fails_closed_before_message_on_old_or_absent_runner(tmp_path, monkeypatch, connected):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    app.state.settings.runner_connect_timeout_seconds = 0.01
    bridge = app.state.runner_manager.bridge
    monkeypatch.setattr(bridge, "is_connected", lambda project: connected)
    monkeypatch.setattr(bridge, "supports", lambda project, capability: False)
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid = begin(client)
        failed = wait_run(client, pid, rid, ("failed",))
        assert failed["errorCode"] == "runner_preparation_unavailable", failed
        async def physical_project():
            async with app.state.database.session() as db:
                return (await db.get(Project, pid)).conversation_id.lower()
        assert app.state.runner_transport.commands(client.portal.call(physical_project)) == []


def test_restart_preparation_after_exhausted_error_keeps_history_and_execution_gate(tmp_path, monkeypatch):
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        return FakeProcess(claude_lines("invalid plan" if len(calls) <= 3 else plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        failed = wait_run(client, pid, rid, ("failed",))
        for _ in range(2):
            assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
            failed = wait_run(client, pid, rid, ("failed",))
        assert "retryAttemptId" not in failed
        revised_body = {**body, "goal": "Уточнённая задача"}
        again = post(client, f"projects/{pid}/runs", {**revised_body, "stageId": "facilitation"})
        assert again.status_code == 201, again.text
        newer = wait_run(client, pid, again.json()["id"])
        assert newer["status"] == "completed" and newer["artifacts"] == []
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == failed
        assert post(client, f"projects/{pid}/runs", {**revised_body, "stageId": "understand"}).status_code == 409
        assert len(calls) == 4


def test_malformed_cli_preparation_question_has_bounded_retry(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(CLI_QUESTION_MARKER + ' {"question":42}'))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin(client)
        for attempt in range(3):
            failed = wait_run(client, pid, rid, ("failed",))
            assert failed["errorCode"] == "runner_question_unavailable", failed
            assert "CORETEAMS_" not in json.dumps(failed)
            if attempt < 2:
                assert post(client, f"projects/{pid}/runs/{rid}/retry", {
                    "attemptId": failed["retryAttemptId"],
                }).status_code == 200
        assert "retryAttemptId" not in failed and len(calls) == 3


@pytest.mark.parametrize("output", [
    "Готово", plan_frame() + "\n" + plan_frame(), plan_frame() + "\ntrailing prose",
    'CORETEAMS_PLAN broken\n' + plan_frame(),
    plan_frame({**PLAN, "summary": ""}), plan_frame({**PLAN, "unknowns": "none"}),
    plan_frame({**PLAN, "stages": [{"id": "invented", "title": "x", "goal": "x"}]}),
    'CORETEAMS_PLAN {"summary":"a","summary":"b","unknowns":[],"stages":[]}',
])
def test_invalid_plan_never_completes_or_publishes_control_material(tmp_path, monkeypatch, output):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines(output))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        done = wait_run(client, pid, rid)
        assert done["status"] == "failed" and done["errorCode"] == "facilitator_plan_invalid", done
        assert "facilitatorPlan" not in done and done["artifacts"] == []
        assert "CORETEAMS_" not in json.dumps(done)
        assert post(client, f"projects/{pid}/runs", {
            **body, "stageId": "understand", "facilitationRunId": rid,
        }).status_code == 409


def test_legacy_workflow_cannot_be_opted_in_by_run_and_reserved_stage_remains_legacy(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines("Обычный результат"))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        body = plan(stages=[
            {"id": "understand", "title": "Разбор", "goal": "Понять"},
            {"id": "facilitation", "title": "Свой этап", "goal": "Результат"},
        ])
        pid = post(client, "projects", body).json()["id"]
        assert post(client, f"projects/{pid}/runs", {**body, "workflow": "facilitated", "stageId": "facilitation"}).status_code == 409
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
        assert created.status_code == 201, created.text
        done = wait_run(client, pid, created.json()["id"])
        assert done["status"] == "completed" and "facilitation" not in done and "roleEvents" not in done
        ids = technical_ids(client, app, done["id"])
        async def stored_stage():
            async with app.state.database.session() as db:
                return (await db.get(ProjectRun, ids[0])).stage
        assert client.portal.call(stored_stage) == 1


def test_goal_only_preparation_exports_only_user_technical_evidence(tmp_path, monkeypatch):
    from backend.tests.test_pps285_implementer_api import approve, package, stored_evidence
    calls = []
    generated = {**PLAN, "summary": "Питание робота — 48 В; стартовый бюджет — 90000 ₽"}
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return FakeProcess(claude_lines(plan_frame(generated)))
        lines = claude_lines(generated["summary"])
        lines[1:1] = write_tool_events("coreteams/options.md", generated["summary"])
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        body = plan(workflow="facilitated", goal="Питание — 24 В", context="", answers=["", "", ""], team=["implementer"])
        pid = post(client, "projects", body).json()["id"]
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
        rid = created.json()["id"]
        assert wait_run(client, pid, rid)["status"] == "completed"
        execution = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        result = wait_run(client, pid, execution.json()["id"])
        assert result["status"] == "completed", result
        document = result["artifacts"][0]
        approve(client, pid, result["id"], document)
        _, files = package(client, f"/api/v2/projects/{pid}/runs/{result['id']}/artifacts/{document['id']}/implementer-skill",
                           expected_version=1, expected_run=result["id"], expected_project=pid)
        assert [item["facts"] for item in stored_evidence(files)] == [{"powerVoltageV": 24}]


def test_sufficient_brief_can_finish_without_question_and_team_remains_user_controlled(tmp_path, monkeypatch):
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        return FakeProcess(claude_lines(plan_frame() if len(calls) == 1 else "Сохранено"))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and "question" not in done
        accepted = post(client, f"projects/{pid}/runs", {
            **body, "stageId": "understand", "facilitationRunId": rid, "team": ["analyst", "editor"],
        })
        assert accepted.status_code == 201, accepted.text
        assert wait_run(client, pid, accepted.json()["id"])["status"] == "completed"
        assert "Аналитик" in calls[1]


@pytest.mark.parametrize("expired", [False, True])
def test_runner_preparation_uses_exact_fork_and_never_replaces_expired_run(tmp_path, expired):
    docker = FakeDocker()
    question = {"text": ASK, "header": None, "multi_select": False, "options": [], "allow_custom": True}
    def script(command, container):
        if command["kind"] == "message":
            return [("run.started", {}), ("message.created", {"role_id": None, "text": "Лишнее пояснение модели?"}),
                    ("facilitator.question", {"question_id": "actual-fork", "questions": [question]})]
        return [
            ("user.answer.accepted", {"question_id": "actual-fork", "answers": command["answers"]}),
            ("message.created", {"role_id": None, "text": plan_frame()}), ("run.completed", {}),
        ]
    app = make_runner_app(tmp_path, docker)
    with TestClient(app) as client:
        sign_in(client)
        runner = FakeRunner(app.state.runner_transport, docker, script)
        runner.start()
        try:
            pid, body, rid = begin(client)
            waiting = wait_run(client, pid, rid)
            assert waiting["status"] == "waiting_for_input"
            physical = runner.received[0]["id"]
            transport = app.state.runner_transport
            async def linked():
                async with app.state.database.session() as db:
                    return await db.get(ProjectRun, physical)
            link = client.portal.call(linked)
            assert link.transport_run_id == physical
            assert link.confirmed_answer["askedTransportQuestionId"] == "actual-fork"
            if expired:
                async def project_transport_id():
                    async with app.state.database.session() as db:
                        return (await db.get(Project, pid)).conversation_id.lower()
                transport.abandon(client.portal.call(project_transport_id), physical, "expired")
            route = f"projects/{pid}/runs/{rid}/answers"
            reply = {"questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"}}
            key = str(uuid4())
            accepted = post(client, route, reply, key)
            assert accepted.status_code == 200, accepted.text
            done = wait_run(client, pid, rid)
            assert post(client, route, reply, key).json() == done
            if expired:
                assert done["status"] == "failed" and done["errorCode"] == "runner_question_unavailable"
                assert len(runner.received) == 1
            else:
                assert done["status"] == "completed" and done["facilitatorPlan"] == PLAN
                assert len(runner.received) == 2
                command = runner.received[1]
                assert command["kind"] == "fork_answer" and command["fork_id"] == "actual-fork"
                async def answer_link():
                    async with app.state.database.session() as db:
                        return await db.get(ProjectRun, command["id"])
                assert client.portal.call(answer_link).transport_run_id == physical
                assert command["answers"] == {ASK: "Два часа"}
                assert "CORETEAMS_" not in json.dumps(done)
                history = [(item["id"], item["role"], item["text"]) for item in done["messages"]]
                assert history == [
                    (f"{physical}:user", "user", body["goal"]),
                    (waiting["question"]["id"], "facilitator", ASK),
                    (f"{command['id']}:user", "user", "Два часа"),
                    (done["messages"][-1]["id"], "facilitator", PLAN["summary"]),
                ]
                assert len({item[0] for item in history}) == len(history)
        finally:
            runner.halt.set()
            runner.join(timeout=2)


def test_runner_retry_restores_only_accepted_preparation_evidence(tmp_path):
    docker = FakeDocker()
    question = {"text": ASK, "header": None, "multi_select": False, "options": [], "allow_custom": True}
    def script(command, container):
        if command["kind"] == "fork_answer":
            return [("user.answer.accepted", {"question_id": "fork", "answers": command["answers"]}),
                    ("message.created", {"role_id": None, "text": "invalid plan"}), ("run.completed", {})]
        return [("run.started", {}), ("facilitator.question", {"question_id": "fork", "questions": [question]})]
    app = make_runner_app(tmp_path, docker)
    with TestClient(app) as client:
        sign_in(client)
        runner = FakeRunner(app.state.runner_transport, docker, script)
        runner.start()
        try:
            pid, _, rid = begin(client)
            waiting = wait_run(client, pid, rid)
            assert post(client, f"projects/{pid}/runs/{rid}/answers", {
                "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
            }).status_code == 200
            failed = wait_run(client, pid, rid, ("failed",))
            assert failed["errorCode"] == "facilitator_plan_invalid"
            assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
            retried = wait_run(client, pid, rid)
            assert retried["status"] == "failed" and retried["errorCode"] == "runner_question_unavailable"
            assert ASK in runner.received[-1]["text"] and "Два часа" in runner.received[-1]["text"]
            assert [item["text"] for item in retried["messages"]].count(ASK) == 1
        finally:
            runner.halt.set()
            runner.join(timeout=2)


@pytest.mark.skipif(not POSTGRES_URL, reason="Preparation acceptance concurrency requires isolated PostgreSQL")
def test_concurrent_plan_acceptance_starts_exactly_one_execution(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame() if len(calls) == 1 else "Сохранено"))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        wait_run(client, pid, rid)
        barrier = Barrier(2)
        def accept(_):
            barrier.wait()
            return post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(accept, range(2)))
        assert sorted(response.status_code for response in responses) == [201, 409]
        result = next(response.json() for response in responses if response.status_code == 201)
        assert wait_run(client, pid, result["id"])["status"] == "completed"
        assert len(calls) == 2


def test_facilitated_cli_question_survives_restart_without_new_technical_id(tmp_path, monkeypatch):
    async def start(prompt, workspace, session=None, **kwargs):
        if session is None:
            return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
        assert session == "session-1" and "Неизвестно" in prompt
        return FakeProcess(claude_lines(plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, body, rid = begin(client)
        waiting = wait_run(client, pid, rid)
        ids = technical_ids(client, app, rid)
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted, cookies=cookies) as client:
        assert wait_run(client, pid, rid)["question"] == waiting["question"]
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {ASK: "Неизвестно"},
        }).status_code == 200
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["facilitatorPlan"] == PLAN
        assert technical_ids(client, restarted, rid) == ids


@pytest.mark.parametrize("restart", [False, True])
def test_retry_restores_accepted_cli_preparation_answers(tmp_path, monkeypatch, restart):
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        if len(calls) in {1, 3}:
            return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
        return FakeProcess(claude_lines("invalid plan"))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, _, rid = begin(client)
        waiting = wait_run(client, pid, rid)
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
        }).status_code == 200
        failed = wait_run(client, pid, rid, ("failed",))
        if not restart:
            assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
            retried = wait_run(client, pid, rid)
    if restart:
        app = main.create_app(Database(app.state.database.url), app.state.settings)
        with TestClient(app, cookies=cookies) as client:
            assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
            retried = wait_run(client, pid, rid)
    assert ASK in calls[2] and "Два часа" in calls[2]
    assert retried["status"] == "failed" and retried["errorCode"] == "runner_question_unavailable"
    assert [item["text"] for item in retried["messages"]].count(ASK) == 1
    assert [item["text"] for item in retried["messages"]].count("Два часа") == 1


def test_restart_during_retry_keeps_previously_answered_preparation_questions(tmp_path, monkeypatch):
    second_question = "Какая площадка доступна?"
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        output = "invalid plan" if len(calls) == 2 else CLI_QUESTION_MARKER + " " + json.dumps({
            "question": second_question if len(calls) == 3 else ASK,
        })
        return FakeProcess(claude_lines(output))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, _, rid = begin(client)
        waiting = wait_run(client, pid, rid)
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
        }).status_code == 200
        failed = wait_run(client, pid, rid, ("failed",))
        assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
        waiting = wait_run(client, pid, rid)
        assert waiting["question"]["questions"][0]["text"] == second_question
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted, cookies=cookies) as client:
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {second_question: "Лаборатория"},
        }).status_code == 200
        result = wait_run(client, pid, rid)
        assert result["status"] == "failed" and result["errorCode"] == "runner_question_unavailable", result


def test_execution_retry_retains_accepted_preparation_question_evidence(tmp_path, monkeypatch):
    from backend.tests.test_model_routing import check, failing_run, login_admin, make_app as routing_app
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        if len(calls) == 2:
            return FakeProcess(claude_lines(plan_frame()))
        if len(calls) == 3:
            return failing_run()
        return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
    monkeypatch.setattr(main, "start_claude", start)
    app, _ = routing_app(tmp_path)
    with TestClient(app) as client:
        login_admin(client, app)
        check(client)
        pid, body, rid = begin(client, team=["implementer"])
        waiting = wait_run(client, pid, rid)
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
        }).status_code == 200
        assert wait_run(client, pid, rid)["status"] == "completed"
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        eid = created.json()["id"]
        failed = wait_run(client, pid, eid, ("failed",))
        assert failed["errorCode"] == "ai_model_request_failed"
        check(client)
        assert post(client, f"projects/{pid}/runs/{eid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
        result = wait_run(client, pid, eid)
        assert result["status"] == "failed" and result["errorCode"] == "claude_request_failed", result
        assert "Два часа" in calls[-1]
        async def retry_evidence():
            async with app.state.database.session() as db:
                return await db.scalar(select(ProjectRun.confirmed_answer).where(
                    ProjectRun.product_run_id == eid, ProjectRun.kind == "retry",
                ))
        assert client.portal.call(retry_evidence)["acceptedPreparation"]["answers"][0]["question"] == ASK


def test_timeout_is_failed_and_same_run_retry_is_bounded(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps({"question": ASK})))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    app.state.settings.cli_question_timeout_seconds = 0.05
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        failed = wait_run(client, pid, rid, ("failed",))
        assert failed["errorCode"] == "cli_question_timeout" and "question" not in failed
        assert failed["artifacts"] == [] and "facilitatorPlan" not in failed
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": technical_ids(client, app, rid)[0] + ":1", "answers": {ASK: "Да"},
        }).status_code == 409
        async def invalid(*args, **kwargs):
            calls.append(True)
            return FakeProcess(claude_lines("not a framed plan"))
        monkeypatch.setattr(main, "start_claude", invalid)
        for _ in range(2):
            assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]}).status_code == 200
            failed = wait_run(client, pid, rid, ("failed",))
            assert failed["errorCode"] == "facilitator_plan_invalid"
        assert "retryAttemptId" not in failed and len(calls) == 3
        assert post(client, f"projects/{pid}/runs/{rid}/retry", {
            "attemptId": technical_ids(client, app, rid)[-1],
        }).status_code == 409


def test_gate_rejects_foreign_stale_preparation_materials_and_frozen_user(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        user = sign_in(client)
        owner = dict(client.cookies)
        pid, body, rid = begin(client)
        done = wait_run(client, pid, rid)
        other_pid, other_body, other_rid = begin(client)
        wait_run(client, other_pid, other_rid)
        assert post(client, f"projects/{other_pid}/runs", {
            **other_body, "stageId": "understand", "facilitationRunId": rid,
        }).status_code == 409
        uploaded = client.post(f"/api/v2/projects/{pid}/files", files={"file": ("new.txt", b"x", "text/plain")},
                               data={"clientFileId": "new", "sha256": hashlib.sha256(b"x").hexdigest()})
        assert uploaded.status_code == 201
        assert post(client, f"projects/{pid}/runs", {
            **body, "stageId": "understand", "facilitationRunId": rid, "fileIds": [uploaded.json()["id"]],
        }).status_code == 409
        newer = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
        assert newer.status_code == 201
        wait_run(client, pid, newer.json()["id"])
        assert post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid}).status_code == 409
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == done
        client.cookies.clear()
        sign_in(client, "foreign@example.com")
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").status_code == 404
        assert post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"}).status_code == 404
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {"questionId": "x", "answers": {}}).status_code == 404
        client.cookies.clear()
        client.cookies.update(owner)
        async def freeze():
            async with app.state.database.session() as db:
                current = await db.get(User, user["id"])
                current.ai_frozen = True
                await db.commit()
        client.portal.call(freeze)
        assert post(client, f"projects/{pid}/runs", {
            **body, "stageId": "understand", "facilitationRunId": newer.json()["id"],
        }).status_code == 403
        assert len(calls) == 3


def stored_progress(client, app, run_id):
    async def read():
        async with app.state.database.session() as db:
            events = await db.scalars(select(Event).join(Run).join(ProjectRun).where(
                ProjectRun.product_run_id == run_id, Event.type == "agent.progress",
            ).order_by(Event.seq))
            return [{"type": event.type, **event.payload} for event in events]
    return client.portal.call(read)


def role_call(tool_id, role="dev", name="Agent"):
    return json.dumps({"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": tool_id, "name": name,
        "input": {"subagent_type": role, "prompt": "private prompt"},
    }]}})


def role_result(tool_id, *, error=False, confirmed=True):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": "private result"}
    if confirmed:
        block["is_error"] = error
    else:
        block["tool_use_result"] = "malformed private metadata"
    return json.dumps({"type": "user", "message": {"content": [block]}})


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_facilitated_execution_role_events_project_only_observed_runner_progress(tmp_path, outcome):
    docker = FakeDocker()
    count = 0
    def script(command, container):
        nonlocal count
        count += 1
        progress = [
            ("role.started", {"role_id": "cto", "role_instance_id": "a1", "title": "private prompt"}),
            ("role.completed", {"role_id": "cto", "role_instance_id": "a1", "outcome": outcome}),
        ]
        if count == 1:
            return [("run.started", {}), *progress,
                    ("message.created", {"role_id": None, "text": plan_frame()}), ("run.completed", {})]
        return [("run.started", {}), *progress, ("run.completed", {})]
    app = make_runner_app(tmp_path, docker)
    with TestClient(app) as client:
        sign_in(client)
        runner = FakeRunner(app.state.runner_transport, docker, script)
        runner.start()
        try:
            pid, body, rid = begin(client)
            prepared = wait_run(client, pid, rid)
            assert "roleEvents" not in prepared
            assert stored_progress(client, app, rid) == []
            result = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
            assert result.status_code == 201, result.text
            done = wait_run(client, pid, result.json()["id"])
            assert [(event["roleId"], event["type"]) for event in done["roleEvents"]] == [
                ("cto", "role.started"), ("cto", f"role.{outcome}"),
            ]
            assert all(event["id"] and event["at"].endswith("Z") for event in done["roleEvents"])
            assert stored_progress(client, app, done["id"]) == [
                {"type": "agent.progress", "schema_version": 1, "role": "cto", "state": "working"},
                {"type": "agent.progress", "schema_version": 1, "role": "cto", "state": "finished", "outcome": outcome},
            ]
        finally:
            runner.halt.set()
            runner.join(timeout=2)


@pytest.mark.parametrize("team", [["editor"], ["implementer"]])
@pytest.mark.parametrize("name,error", [("Agent", False), ("Task", True)])
def test_cli_role_progress_matches_confirmed_results_and_rework(tmp_path, monkeypatch, team, name, error):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        preparing = len(calls) == 1
        lines = claude_lines(plan_frame() if preparing else "Готово")
        lines[1:1] = [role_call("private-id", name=name), role_call("private-id", name=name),
                      role_result("unmatched-id"), role_result("private-id", error=error),
                      role_result("private-id", error=error)]
        if not preparing:
            lines[1:1] = write_tool_events("coreteams/options.md", "# Варианты")
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client, team=team)
        assert "roleEvents" not in wait_run(client, pid, rid)
        assert stored_progress(client, app, rid) == []
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        assert created.status_code == 201, created.text
        done = wait_run(client, pid, created.json()["id"])
        outcome = "failed" if error else "completed"
        expected = [("dev", "role.started"), ("dev", f"role.{outcome}")]
        assert [(event["roleId"], event["type"]) for event in done["roleEvents"]] == expected
        assert stored_progress(client, app, done["id"]) == [
            {"type": "agent.progress", "schema_version": 1, "role": "dev", "state": "working"},
            {"type": "agent.progress", "schema_version": 1, "role": "dev", "state": "finished", "outcome": outcome},
        ]
        source = done["artifacts"][0]
        rework = post(client, f"projects/{pid}/runs", {
            **body, "stageId": "options", "parentRunId": done["id"], "sourceArtifactId": source["id"],
            "documentId": "options", "sourceVersion": 1, "text": "Добавить риски",
        })
        assert rework.status_code == 201, rework.text
        revised = wait_run(client, pid, rework.json()["id"])
        assert [(event["roleId"], event["type"]) for event in revised["roleEvents"]] == expected
        assert {event["id"] for event in done["roleEvents"]}.isdisjoint(event["id"] for event in revised["roleEvents"])


@pytest.mark.parametrize("scenario,events,expected", [
    ("no_work", [], []),
    ("unmatched", [role_result("unmatched")], []),
    ("unknown", [role_call("unknown", role="general-purpose"), role_result("unknown")], []),
    ("invalid_input", [role_call("bad", role={"private": "role"}), role_result("bad")], []),
    ("unrelated_tool", [role_call("read", name="Read"), role_result("read")], []),
    ("in_flight", [role_call("pending")], [("dev", "role.started")]),
    ("unconfirmed", [role_call("pending"), role_result("pending", confirmed=False)], [("dev", "role.started")]),
    ("later_confirmed", [role_call("pending"), role_result("pending", confirmed=False), role_result("pending")],
     [("dev", "role.started"), ("dev", "role.completed")]),
])
def test_cli_role_progress_never_invents_work_or_completion(tmp_path, monkeypatch, scenario, events, expected):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        lines = claude_lines(plan_frame() if len(calls) == 1 else "Готово")
        if len(calls) > 1:
            lines[1:1] = events
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        wait_run(client, pid, rid)
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        done = wait_run(client, pid, created.json()["id"])
        assert [(event["roleId"], event["type"]) for event in done["roleEvents"]] == expected, scenario


def test_cli_role_progress_is_absent_before_call_and_in_flight_until_matching_result(tmp_path, monkeypatch):
    import asyncio

    before_call, call_published = ThreadEvent(), ThreadEvent()
    allow_call, allow_result = ThreadEvent(), ThreadEvent()
    original_output = main.process_output
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame() if len(calls) == 1 else "Готово"))
    async def output(process):
        if len(calls) == 1:
            async for line in original_output(process):
                yield line
            return
        before_call.set()
        assert await asyncio.to_thread(allow_call.wait, 5)
        yield role_call("in-flight")
        call_published.set()
        assert await asyncio.to_thread(allow_result.wait, 5)
        yield role_result("in-flight")
        async for line in original_output(process):
            yield line
    monkeypatch.setattr(main, "start_claude", start)
    monkeypatch.setattr(main, "process_output", output)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        wait_run(client, pid, rid)
        try:
            created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
            eid = created.json()["id"]
            assert before_call.wait(2)
            before = client.get(f"/api/v2/projects/{pid}/runs/{eid}").json()
            assert before["status"] == "running" and before["roleEvents"] == []
            allow_call.set()
            assert call_published.wait(2)
            active = client.get(f"/api/v2/projects/{pid}/runs/{eid}").json()
            assert active["status"] == "running"
            assert [(event["roleId"], event["type"]) for event in active["roleEvents"]] == [("dev", "role.started")]
            allow_result.set()
            done = wait_run(client, pid, eid)
            assert [event["type"] for event in done["roleEvents"]] == ["role.started", "role.completed"]
        finally:
            allow_call.set()
            allow_result.set()


def test_legacy_cli_product_does_not_publish_role_progress(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        lines = claude_lines("Готово")
        lines[1:1] = [role_call("legacy"), role_result("legacy")]
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        body = plan()
        pid = post(client, "projects", body).json()["id"]
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand"})
        done = wait_run(client, pid, created.json()["id"])
        assert "roleEvents" not in done
        assert stored_progress(client, app, done["id"]) == []


def test_historical_malformed_role_state_is_redacted_through_workspace_load(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame() if len(calls) == 1 else "Готово"))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin(client)
        wait_run(client, pid, rid)
        created = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        eid = created.json()["id"]
        assert wait_run(client, pid, eid)["roleEvents"] == []
        attempt_id = technical_ids(client, app, eid)[0]
        async def seed_history():
            async with app.state.database.session() as db:
                attempt = await db.get(Run, attempt_id)
                for payload in [
                    {"role": "dev", "state": []},
                    {"role": "dev", "state": {}},
                    {"role": "private-role", "state": "finished"},
                    {"role": "dev", "state": "finished"},
                ]:
                    attempt.next_event_seq += 1
                    db.add(Event(run_id=attempt_id, seq=attempt.next_event_seq, type="agent.progress", payload=payload))
                await db.commit()
        client.portal.call(seed_history)
        restored = client.get(f"/api/v2/projects/{pid}/runs/{eid}")
        assert restored.status_code == 200, restored.text
        assert [(event["roleId"], event["type"]) for event in restored.json()["roleEvents"]] == [("dev", "role.finished")]


def test_historical_role_progress_is_validated_when_projected():
    from datetime import datetime, timezone

    from backend.models import ProductRun
    from backend.product import Chain

    at = datetime(2026, 12, 17, tzinfo=timezone.utc)
    run = Run(id="attempt", status="completed", next_event_seq=7)
    chain = Chain(ProductRun(id="product", stage_id="understand"),
                  links=[(ProjectRun(created_at=at), run)], facilitated_execution=True)
    payloads = [
        {"role": "dev", "state": "working", "outcome": "failed"},
        {"role": "dev", "state": "finished"},
        {"role": "dev", "state": "finished", "outcome": "completed"},
        {"role": "dev", "state": "finished", "outcome": "failed"},
        {"role": "dev", "state": "finished", "outcome": "private"},
        {"role": "private-role", "state": "finished"},
        {"state": "finished"},
    ]
    chain.role_events = [Event(run_id="attempt", seq=index, type="agent.progress", payload=payload, created_at=at)
                         for index, payload in enumerate(payloads)]
    assert [(event["roleId"], event["type"]) for event in chain.snapshot()["roleEvents"]] == [
        ("dev", "role.started"), ("dev", "role.finished"), ("dev", "role.completed"),
        ("dev", "role.failed"), ("dev", "role.finished"),
    ]
