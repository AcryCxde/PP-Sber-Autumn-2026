"""Opt-in preparation barriers exercised through the public V2 API."""

import asyncio
import hashlib
import json
from threading import Event as ThreadEvent
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import main
from backend.models import Project, ProjectFile, ProductRun, ProjectRun
from backend.db import Database
from backend.tests.auth_helpers import sign_in
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app
from backend.tests.test_product_api import plan, post, wait_run
from backend.tests.test_product_facilitation import ASK, PLAN, make_runner_app as legacy_runner_app, plan_frame, technical_ids
from backend.tests.test_runner_executor import FakeRunner


ANALYSIS = {
    "state": "partial",
    "findings": ["В брифе требуется сравнить минимальные проверки."],
    "approaches": ["Сравнить проверку на копии и проверку на месте по затратам и ограничениям."],
    "assumptions": ["Доступ к месту не подтверждён."],
    "unknowns": ["Окно времени неизвестно."],
    "sourceIds": [],
}
QUESTION = {"text": ASK, "header": None, "options": [], "multi_select": False, "allow_custom": True}


def make_runner_app(tmp_path, docker):
    app = legacy_runner_app(tmp_path, docker)
    app.state.runner_manager.bridge.supports = lambda project, capability: capability in {
        "read_only_preparation_v1", "preliminary_analysis_frames_v1", "separated_preparation_v1",
    }
    return app


def analysis_frame(value=ANALYSIS):
    return "CORETEAMS_ANALYSIS " + json.dumps(value, ensure_ascii=False)


def versioned_plan(persona="decision_owner", **changes):
    return plan(
        workflow="facilitated", workflowVersion=2, persona=persona, sourcePolicy="materials_only",
        answers=["", "", ""], **changes,
    )


def begin_versioned(client, body=None):
    body = body or versioned_plan()
    created = post(client, "projects", body)
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    started = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
    assert started.status_code == 201, started.text
    return pid, body, started.json()["id"]


@pytest.mark.parametrize("persona", ["decision_owner", "implementer"])
@pytest.mark.parametrize("output", ["frame", "tool", "plan"])
def test_preliminary_analysis_missing_never_publishes_cli_question_or_plan(tmp_path, monkeypatch, persona, output):
    async def start(*args, **kwargs):
        if output == "frame":
            lines = claude_lines('CORETEAMS_QUESTION ' + json.dumps({"question": ASK}))
        elif output == "plan":
            lines = claude_lines(plan_frame())
        else:
            lines = claude_lines("private preamble")
            lines.insert(1, json.dumps({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "ask-1", "name": "AskUserQuestion",
                "input": {"questions": [{"question": ASK}]},
            }]}}))
            result = json.loads(lines[-1])
            result["permission_denials"] = [{"tool_name": "AskUserQuestion"}]
            lines[-1] = json.dumps(result)
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client, versioned_plan(persona))
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed", failed
        assert failed["errorCode"] == "preliminary_analysis_failed"
        assert failed["retryAttemptId"]
        assert failed["artifacts"] == []
        assert "question" not in failed and "facilitatorPlan" not in failed
        assert ASK not in json.dumps(failed, ensure_ascii=False)


@pytest.mark.parametrize("output", ["question", "plan", "failure"])
def test_preliminary_analysis_missing_never_publishes_runner_fork_or_plan(tmp_path, output):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    def script(command, container):
        if output == "question":
            return [("run.started", {}), ("facilitator.question", {"question_id": "fork-1", "questions": [QUESTION]})]
        if output == "failure":
            return [("run.started", {}), ("run.failed", {"code": "result_error", "retryable": True})]
        return [("run.started", {}), ("message.created", {"role_id": None, "text": plan_frame()}), ("run.completed", {})]
    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        runner.start()
        try:
            pid, _, rid = begin_versioned(client)
            failed = wait_run(client, pid, rid)
            assert failed["status"] == "failed", failed
            assert failed["errorCode"] == "preliminary_analysis_failed"
            assert "question" not in failed and "facilitatorPlan" not in failed
            assert failed["artifacts"] == []
            assert ASK not in json.dumps(failed, ensure_ascii=False)
        finally:
            runner.halt.set()
            runner.join(timeout=2)


def test_preliminary_analysis_saved_before_cli_plan_and_reload(tmp_path, monkeypatch):
    calls = []
    app = make_app(tmp_path)

    async def start(prompt, workspace, session=None, **kwargs):
        calls.append((prompt, session, kwargs))
        assert kwargs["preparation"] == "analysis_only"
        if len(calls) == 1:
            assert "CORETEAMS_PLAN" not in prompt and "CORETEAMS_QUESTION" not in prompt
            return FakeProcess(claude_lines(analysis_frame()))
        async with app.state.database.session() as db:
            link = await db.scalar(select(ProjectRun))
            committed = link.confirmed_answer["preliminaryAnalyses"][-1]
        assert committed["id"] in prompt and committed["inputHash"] in prompt
        assert session == "session-1"
        return FakeProcess(claude_lines(plan_frame()))

    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed", done
        analysis = done["preliminaryAnalysis"]
        assert analysis["findings"] == ANALYSIS["findings"]
        assert analysis["id"] and analysis["revision"] == 1 and len(analysis["inputHash"]) == 64
        assert done["analysisId"] == analysis["id"]
        assert done["facilitatorPlan"] == PLAN
        assert done["artifacts"] == [] and "CORETEAMS_" not in json.dumps(done)
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == done


@pytest.mark.parametrize("persona", ["decision_owner", "implementer"])
def test_completed_v2_preparation_cannot_start_legacy_executor(tmp_path, monkeypatch, persona):
    calls = []

    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(analysis_frame() if "CORETEAMS_ANALYSIS" in args[0] else plan_frame()))

    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin_versioned(client, versioned_plan(persona))
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["facilitatorPlan"] == PLAN, done
        assert done["preliminaryAnalysis"]["id"]

        result = post(client, f"projects/{pid}/runs", {
            **body, "stageId": "understand", "facilitationRunId": rid,
        })
        assert result.status_code == 409, result.text
        assert result.json()["code"] == "workflow_action_required", result.text
        assert len(calls) == 2

        async def persisted():
            async with app.state.database.session() as db:
                project = await db.get(Project, pid)
                runs = list(await db.scalars(select(ProductRun.id).where(ProductRun.project_id == pid)))
                return project.product, runs

        product, runs = client.portal.call(persisted)
        assert "acceptedPreparation" not in product
        assert runs == [rid]
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == done


def test_stale_analysis_workflow_version_cannot_be_added_to_legacy_project(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        legacy = plan(workflow="facilitated")
        pid = post(client, "projects", legacy).json()["id"]
        result = post(client, f"projects/{pid}/runs", {
            **legacy, "workflowVersion": 2, "persona": "implementer", "sourcePolicy": "materials_only",
            "stageId": "facilitation",
        })
        assert result.status_code == 409, result.text
        assert calls == []


@pytest.mark.parametrize("output", [
    analysis_frame({**ANALYSIS, "findings": []}),
    analysis_frame({**ANALYSIS, "findings": ["   "]}),
    analysis_frame({**ANALYSIS, "sourceIds": ["https://invented.invalid/source"]}),
    'CORETEAMS_ANALYSIS {"state":"partial","state":"complete"}',
    plan_frame() + "\n" + analysis_frame(),
    analysis_frame() + "\n" + analysis_frame() + "\n" + plan_frame(),
])
def test_preliminary_analysis_malformed_empty_unobserved_or_late_is_rejected(tmp_path, monkeypatch, output):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines(output if "CORETEAMS_PLAN" in output else output + "\n" + plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed" and failed["errorCode"] == "preliminary_analysis_failed", failed
        assert "preliminaryAnalysis" not in failed and "facilitatorPlan" not in failed
        assert "CORETEAMS_" not in json.dumps(failed)


@pytest.mark.parametrize("persona", ["decision_owner", "implementer"])
def test_preliminary_analysis_cli_answer_revises_hash_same_run_and_binds_plan(tmp_path, monkeypatch, persona):
    calls = []
    async def start(prompt, workspace, session=None, **kwargs):
        calls.append((prompt, session))
        assert kwargs["preparation"] == "analysis_only"
        if len(calls) == 1:
            assert persona in prompt
            return FakeProcess(claude_lines(analysis_frame()))
        assert session == "session-1"
        if len(calls) == 2:
            assert '"analysis"' in prompt
            return FakeProcess(claude_lines('CORETEAMS_QUESTION ' + json.dumps({"question": ASK})))
        if len(calls) == 3:
            assert "CORETEAMS_ANALYSIS" in prompt and "Два часа" in prompt
            return FakeProcess(claude_lines(analysis_frame({**ANALYSIS, "findings": ["На проверку приняты два часа."]})))
        assert '"revision": 2' in prompt
        return FakeProcess(claude_lines(plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid = begin_versioned(client, versioned_plan(persona))
        waiting = wait_run(client, pid, rid)
        assert waiting["status"] == "waiting_for_input", waiting
        first = waiting["preliminaryAnalysis"]
        ids = technical_ids(client, app, rid)
        key = str(uuid4())
        answer = {"questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"}}
        route = f"projects/{pid}/runs/{rid}/answers"
        assert post(client, route, answer, key).status_code == 200
        done = wait_run(client, pid, rid)
        second = done["preliminaryAnalysis"]
        assert done["status"] == "completed", done
        assert second["revision"] == 2 and second["id"] != first["id"] and second["inputHash"] != first["inputHash"]
        assert technical_ids(client, app, rid) == ids
        assert post(client, route, answer, key).json() == done
        assert len(calls) == 4
        async def saved_plan():
            async with app.state.database.session() as db:
                return (await db.get(ProjectRun, ids[-1])).confirmed_answer
        binding = client.portal.call(saved_plan)
        assert binding["facilitatorPlan"] == done["facilitatorPlan"]
        assert binding["planAnalysisId"] == second["id"]
        assert binding["preliminaryAnalyses"][-1]["inputHash"] == second["inputHash"]
        execution = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        assert execution.status_code == 409, execution.text
        assert execution.json()["code"] == "workflow_action_required", execution.text
        assert len(calls) == 4


def test_preliminary_analysis_delayed_output_has_no_public_question_or_plan(tmp_path, monkeypatch):
    blocked, release = ThreadEvent(), ThreadEvent()
    async def start(*args, **kwargs):
        process = FakeProcess(claude_lines(analysis_frame() if "CORETEAMS_ANALYSIS" in args[0] else plan_frame()))
        if "CORETEAMS_ANALYSIS" not in args[0]:
            return process
        read = process.stdout.readline
        def readline():
            if len(process.stdout.lines) == 2:
                blocked.set()
                assert release.wait(5)
            return read()
        process.stdout.readline = readline
        return process
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        try:
            assert blocked.wait(2)
            pending = client.get(f"/api/v2/projects/{pid}/runs/{rid}").json()
            assert "preliminaryAnalysis" not in pending and "question" not in pending and "facilitatorPlan" not in pending
            assert pending["artifacts"] == [] and all(item["role"] == "user" for item in pending["messages"])
        finally:
            release.set()
        assert wait_run(client, pid, rid)["status"] == "completed"


@pytest.mark.parametrize("repeat_question", [False, True])
def test_preliminary_analysis_runner_terminal_question_and_answer_revision(tmp_path, repeat_question):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    turns = []
    def script(command, container):
        turns.append(command)
        assert command["kind"] == "message"
        assert command["tool_policy"] == "analysis_only"
        if len(turns) in (1, 3):
            output = analysis_frame(ANALYSIS if len(turns) == 1 else {**ANALYSIS, "findings": ["Приняты два часа."]})
        else:
            async def committed():
                async with app.state.database.session() as db:
                    link = await db.scalar(select(ProjectRun).where(ProjectRun.run_id == turns[-2]["id"]))
                    # Planning transport IDs differ from the backend attempt ID;
                    # the preceding analysis turn retains its immutable binding.
                    if link is None:
                        link = await db.scalar(select(ProjectRun).where(ProjectRun.transport_run_id == turns[-2]["id"]))
                    return link.confirmed_answer["preliminaryAnalyses"][-1]
            saved = client.portal.call(committed)
            assert saved["id"] in command["text"] and saved["inputHash"] in command["text"]
            output = 'CORETEAMS_QUESTION ' + json.dumps({"question": ASK}) if len(turns) == 2 or repeat_question else plan_frame()
        return [("run.started", {}), ("message.created", {"role_id": None, "text": output}), ("run.completed", {})]
    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        runner.start()
        try:
            pid, _, rid = begin_versioned(client)
            waiting = wait_run(client, pid, rid)
            assert waiting["status"] == "waiting_for_input", waiting
            first = waiting["preliminaryAnalysis"]
            result = post(client, f"projects/{pid}/runs/{rid}/answers", {
                "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
            })
            assert result.status_code == 200, result.text
            done = wait_run(client, pid, rid)
            assert done["status"] == ("failed" if repeat_question else "completed"), done
            assert len(turns) == 4
            if repeat_question:
                assert done["errorCode"] == "runner_question_unavailable" and "question" not in done
                return
            assert done["preliminaryAnalysis"]["revision"] == 2
            assert done["preliminaryAnalysis"]["inputHash"] != first["inputHash"]
            assert done["facilitatorPlan"] == PLAN
        finally:
            runner.halt.set()
            runner.join(timeout=2)


def test_preliminary_analysis_runner_terminal_question_survives_restart(tmp_path):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    turns = []
    def script(command, container):
        turns.append(command)
        output = analysis_frame() if len(turns) in (1, 3) else (
            'CORETEAMS_QUESTION ' + json.dumps({"question": ASK}) if len(turns) == 2 else plan_frame()
        )
        return [("run.started", {}), ("message.created", {"role_id": None, "text": output}), ("run.completed", {})]
    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        runner.start()
        try:
            pid, _, rid = begin_versioned(client)
            waiting = wait_run(client, pid, rid)
            assert waiting["status"] == "waiting_for_input", waiting
        finally:
            runner.halt.set()
            runner.join(timeout=2)
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    restarted.state.runner_manager._client = docker
    restarted.state.runner_manager._environ = app.state.runner_manager._environ
    restarted.state.runner_manager.bridge.is_connected = lambda project: True
    restarted.state.runner_manager.bridge.supports = app.state.runner_manager.bridge.supports
    next_runner = FakeRunner(restarted.state.runner_transport, docker, script)
    next_runner.seq = runner.seq
    with TestClient(restarted, cookies=cookies) as client:
        assert client.get(f"/api/v2/projects/{pid}/runs/{rid}").json() == waiting
        assert len(turns) == 2
        next_runner.start()
        try:
            answer = {"questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"}}
            key = str(uuid4())
            route = f"projects/{pid}/runs/{rid}/answers"
            assert post(client, route, answer, key).status_code == 200
            done = wait_run(client, pid, rid)
            assert done["status"] == "completed" and done["preliminaryAnalysis"]["revision"] == 2, done
            assert post(client, route, answer, key).json() == done and len(turns) == 4
            assert all(command["kind"] == "message" for command in turns)
        finally:
            next_runner.halt.set()
            next_runner.join(timeout=2)


def test_preliminary_analysis_runner_requires_explicit_capability(tmp_path, monkeypatch):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    monkeypatch.setattr(app.state.runner_manager.bridge, "supports", lambda project, capability: capability in {"read_only_preparation_v1", "preliminary_analysis_frames_v1"})
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed" and failed["errorCode"] == "runner_preparation_unavailable", failed
        assert app.state.runner_transport.commands(app.state.runner_manager.project_id(
            client.portal.call(_conversation, app, pid)
        )) == []


async def _conversation(app, pid):
    async with app.state.database.session() as db:
        return (await db.get(Project, pid)).conversation_id


def test_stale_analysis_material_bytes_change_rejects_plan_acceptance(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines(analysis_frame() if "CORETEAMS_ANALYSIS" in args[0] else plan_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        body = versioned_plan()
        pid = post(client, "projects", body).json()["id"]
        uploaded = client.post(f"/api/v2/projects/{pid}/files", files={"file": ("brief.txt", b"version one", "text/plain")}, data={"clientFileId": "brief-1", "sha256": hashlib.sha256(b"version one").hexdigest()})
        assert uploaded.status_code == 201, uploaded.text
        fid = uploaded.json()["id"]
        body = {**body, "fileIds": [fid]}
        started = post(client, f"projects/{pid}/runs", {**body, "stageId": "facilitation"})
        rid = started.json()["id"]
        assert wait_run(client, pid, rid)["status"] == "completed"
        async def change():
            async with app.state.database.session() as db:
                item = await db.get(ProjectFile, fid)
                item.content = b"version two"
                await db.commit()
        client.portal.call(change)
        result = post(client, f"projects/{pid}/runs", {**body, "stageId": "understand", "facilitationRunId": rid})
        assert result.status_code == 409 and result.json()["code"] == "workflow_action_required", result.text


def test_preliminary_analysis_retry_is_bounded_and_recovers_same_public_run(tmp_path, monkeypatch):
    calls = []
    async def start(*args, **kwargs):
        calls.append(True)
        return FakeProcess(claude_lines(plan_frame() if len(calls) == 1 or "CORETEAMS_ANALYSIS" not in args[0] else analysis_frame()))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["errorCode"] == "preliminary_analysis_failed"
        retried = post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": failed["retryAttemptId"]})
        assert retried.status_code == 200
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["id"] == rid and done["retryCount"] == 1, done
        assert done["preliminaryAnalysis"]["revision"] == 1


@pytest.mark.parametrize("changes", [
    {"workflowVersion": True}, {"workflowVersion": "2"}, {"persona": None}, {"sourcePolicy": None},
    {"unexpectedPermission": "allow_everything"},
])
def test_preliminary_analysis_new_contract_is_strict(tmp_path, changes):
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        result = post(client, "projects", {**versioned_plan(), **changes})
        assert result.status_code == 422, result.text


def test_preliminary_analysis_late_cli_frame_cannot_repair_earlier_question(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        lines = claude_lines('CORETEAMS_QUESTION ' + json.dumps({"question": ASK}))
        result = json.loads(lines[-1])
        result["result"] = analysis_frame() + '\nCORETEAMS_QUESTION ' + json.dumps({"question": ASK})
        lines[-1] = json.dumps(result)
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed" and failed["errorCode"] == "preliminary_analysis_failed", failed
        assert "question" not in failed and "preliminaryAnalysis" not in failed


def test_preliminary_analysis_full_cli_failure_offers_bounded_retry(tmp_path, monkeypatch):
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines("private failure"), exit_code=1)
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed" and failed["errorCode"] == "preliminary_analysis_failed", failed
        assert failed["retryAttemptId"] and "private failure" not in json.dumps(failed)


@pytest.mark.parametrize("tool", ["AskUserQuestion", "Agent", "Write"])
@pytest.mark.parametrize("phase", ["analysis", "planning"])
def test_preliminary_analysis_cli_rejects_forbidden_tool_in_each_phase(tmp_path, monkeypatch, tool, phase):
    calls = []
    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        if phase == "planning" and len(calls) == 1:
            return FakeProcess(claude_lines(analysis_frame()))
        lines = claude_lines(analysis_frame() if phase == "analysis" else plan_frame())
        lines.insert(1, json.dumps({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "forbidden", "name": tool, "input": {},
        }]}}))
        return FakeProcess(lines)
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client)
        failed = wait_run(client, pid, rid)
        assert failed["status"] == "failed" and failed["errorCode"] == "preliminary_analysis_failed", failed
        assert "question" not in failed and "facilitatorPlan" not in failed and failed["artifacts"] == []
        assert len(calls) == (1 if phase == "analysis" else 2)


def test_preliminary_analysis_restart_between_turns_never_rebills(tmp_path, monkeypatch):
    committed = ThreadEvent()
    calls = []
    original = main.planning_instruction

    def interrupt_after_commit(inputs, analysis):
        committed.set()
        raise asyncio.CancelledError()

    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        return FakeProcess(claude_lines(analysis_frame()))

    monkeypatch.setattr(main, "start_claude", start)
    monkeypatch.setattr(main, "planning_instruction", interrupt_after_commit)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, _, rid = begin_versioned(client)
        assert committed.wait(2)
        done = wait_run(client, pid, rid, ("outcome_unknown",))
        assert done["preliminaryAnalysis"]["revision"] == 1
        assert "question" not in done and "facilitatorPlan" not in done
    monkeypatch.setattr(main, "planning_instruction", original)
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted, cookies=cookies) as client:
        restored = client.get(f"/api/v2/projects/{pid}/runs/{rid}").json()
        assert restored == done and len(calls) == 1
        assert post(client, f"projects/{pid}/runs/{rid}/retry", {"attemptId": technical_ids(client, restarted, rid)[-1]}).status_code == 409


@pytest.mark.parametrize("persona", ["decision_owner", "implementer"])
def test_preliminary_analysis_cli_checkpoint_restart_preserves_same_run(tmp_path, monkeypatch, persona):
    calls = []
    async def start(prompt, workspace, session=None, **kwargs):
        calls.append(prompt)
        if len(calls) in (1, 3):
            if len(calls) == 3:
                assert "Два часа" in prompt and session == "session-1"
            return FakeProcess(claude_lines(analysis_frame()))
        return FakeProcess(claude_lines(
            'CORETEAMS_QUESTION ' + json.dumps({"question": ASK}) if len(calls) == 2 else plan_frame()
        ))
    monkeypatch.setattr(main, "start_claude", start)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        pid, _, rid = begin_versioned(client, versioned_plan(persona))
        waiting = wait_run(client, pid, rid)
        ids = technical_ids(client, app, rid)
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(restarted, cookies=cookies) as client:
        assert wait_run(client, pid, rid)["question"] == waiting["question"]
        assert len(calls) == 2  # restart/GET never bill a new model turn
        assert post(client, f"projects/{pid}/runs/{rid}/answers", {
            "questionId": waiting["question"]["id"], "answers": {ASK: "Два часа"},
        }).status_code == 200
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["preliminaryAnalysis"]["revision"] == 2, done
        assert technical_ids(client, restarted, rid) == ids and len(calls) == 4


def test_preliminary_analysis_stage_purpose_independent_of_title(tmp_path, monkeypatch):
    stages = [{**item, "title": "Произвольное название", "purpose": item["id"]} for item in PLAN["stages"]]
    async def start(*args, **kwargs):
        return FakeProcess(claude_lines(analysis_frame() if "CORETEAMS_ANALYSIS" in args[0] else plan_frame({**PLAN, "stages": stages})))
    monkeypatch.setattr(main, "start_claude", start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client, versioned_plan(stages=stages))
        done = wait_run(client, pid, rid)
        assert done["status"] == "completed" and done["facilitatorPlan"]["stages"] == stages, done
