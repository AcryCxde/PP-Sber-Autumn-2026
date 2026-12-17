"""Focused scenario gaps: custom expertise and immutable stored revision sources."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from backend import main, product_team as team
from backend.models import Artifact, ProductRun, Project
from backend.storage import MemoryStorage
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app, write_tool_events
from backend.tests.test_product_api import wait_run
from backend.tests.test_product_facilitation import plan_frame
from backend.tests.test_product_workflow import analysis_frame, begin_versioned, versioned_plan
from backend.tests.test_product_workflow_cycle import CYCLE_PLAN, COMPARISON, UNDERSTANDING, action, prepared


@pytest.mark.parametrize("persona", ["decision_owner", "implementer"])
def test_additional_stages_are_dispatched_in_plan_order_with_selection_gates(tmp_path, monkeypatch, persona):
    stages = []
    for index, standard in enumerate(CYCLE_PLAN["stages"]):
        stages.extend([{"id": f"extra{index}", "title": f"Проверка {index}", "goal": "Дать самостоятельный вывод",
                        **({"purpose": "additional"} if index != 1 else {})}, standard])
    stages.append({"id": "handoff", "title": "Передача", "goal": "Подготовить пояснения", "purpose": "additional"})
    plan = {**CYCLE_PLAN, "stages": stages}
    calls = []
    async def execute(prompt, *args, **kwargs):
        if prompt.startswith("Delegate the independent review"):
            return FakeProcess(claude_lines("Проверка не подтверждена"))
        phase = kwargs.get("workflow_phase")
        if phase:
            snapshot = json.loads(prompt.split("\n", 2)[1])
            calls.append(snapshot["stageId"])
            if phase == "additional":
                assert snapshot["stage"]["id"] == snapshot["stageId"]
                if snapshot["stageId"] in {"extra2", "handoff"}:
                    assert snapshot["selection"]["optionId"] == "B" and snapshot["clarifications"]
                text = "CORETEAMS_ADDITIONAL " + json.dumps({"markdown": "# Самостоятельная проверка\nПроверены условия и ограничения.", "sourceIds": []})
            elif phase == "understand":
                text = "CORETEAMS_UNDERSTANDING " + json.dumps(UNDERSTANDING)
            elif phase == "options":
                text = "CORETEAMS_COMPARISON " + json.dumps(COMPARISON)
            else:
                lines = claude_lines("Сохранено")
                lines[1:1] = write_tool_events("coreteams/result.md", "# Обоснование Б\n26 400 ₽ в год.")
                return FakeProcess(lines)
        else:
            text = analysis_frame() if "CORETEAMS_ANALYSIS" in prompt else plan_frame(plan)
        return FakeProcess(claude_lines(text))
    monkeypatch.setattr(main, "start_claude", execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid = begin_versioned(client, {**versioned_plan(stages=stages), "persona": persona})
        assert wait_run(client, pid, rid)["status"] == "completed"
        route = f"/api/v2/projects/{pid}/workflow"
        state = client.get(route).json()
        accepted = action(client, pid, 0, "accept_plan", analysisId=state["analysisId"], preparationRunId=rid, planVersion=state["planVersion"])
        assert accepted.status_code == 200, accepted.text
        state = accepted.json()
        for stage_id in ["extra0", "understand", "extra1", "options"]:
            started = action(client, pid, state["revision"], "start_work", planVersion=state["planVersion"])
            assert started.status_code == 200, started.text
            done = wait_run(client, pid, started.json()["activeRunId"])
            assert done["status"] == "completed", done
            assert [item["stageId"] for item in done["artifacts"]] == [stage_id]
            state = client.get(route).json()
        assert calls == ["extra0", "understand", "extra1", "options"]
        assert state["nextAction"] == "choose_option"
        assert action(client, pid, state["revision"], "start_work", planVersion=state["planVersion"]).status_code == 409
        state = action(client, pid, state["revision"], "choose_option", optionsVersion=1, optionId="B").json()
        started = action(client, pid, state["revision"], "confirm_without_clarifications", optionsVersion=1, optionId="B")
        assert started.status_code == 200, started.text
        result_document = None
        result_run_id = None
        for stage_id in ["extra2", "result", "handoff"]:
            done = wait_run(client, pid, started.json()["activeRunId"])
            assert done["status"] == "completed", done
            assert [item["stageId"] for item in done["artifacts"]] == [stage_id]
            state = client.get(route).json()
            if stage_id == "result":
                result_document, result_run_id = done["artifacts"][0], done["id"]
                from backend.tests.test_product_api import post
                blocked = post(client, f"projects/{pid}/runs/{done['id']}/artifacts/{result_document['id']}/approve", {
                    "artifactId": result_document["id"], "version": result_document["version"],
                })
                assert blocked.status_code == 409 and blocked.json()["missing"] == ["accepted_plan_stages"]
            if stage_id != "handoff":
                assert state["nextAction"] == "start_work"
                started = action(client, pid, state["revision"], "start_work", planVersion=state["planVersion"])
                assert started.status_code == 200, started.text
        assert state["phase"] == "result_ready" and state["nextAction"] == "review_result"
        assert calls == [stage["id"] for stage in stages]
        completions = [item for item in state["history"] if item["type"] == "phase_completed"]
        assert [item["stageId"] for item in completions] == calls
        assert [item["stageId"] for item in state["additionalResults"]] == ["extra0", "extra1", "extra2", "handoff"]
        assert client.get(route).json() == state
        revised = action(client, pid, state["revision"], "revise_result", artifactId=result_document["id"],
                         version=result_document["version"], text="Исправь заголовок")
        assert revised.status_code == 200, revised.text
        revision = wait_run(client, pid, revised.json()["activeRunId"])
        assert revision["status"] == "completed" and revision["artifacts"][0]["version"] == 2, revision
        current = client.get(route).json()
        assert current["nextStageId"] == "handoff" and current["nextAction"] == "start_work"
        assert [item["stageId"] for item in current["additionalResults"]] == ["extra0", "extra1", "extra2"]
        old = client.get(f"/api/v2/projects/{pid}/runs/{result_run_id}").json()["artifacts"][0]
        assert old == result_document


def test_runner_dispatches_additional_stage_read_only_and_publishes_exact_document(tmp_path):
    from backend.tests.fake_docker import FakeDocker
    from backend.tests.test_runner_executor import FakeRunner, make_runner_app
    stages = [{"id": "verify", "purpose": "additional", "title": "Проверка", "goal": "Проверить ограничения"}, *CYCLE_PLAN["stages"]]
    plan = {**CYCLE_PLAN, "stages": stages}
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    app.state.runner_manager.bridge.is_connected = lambda project: True
    app.state.runner_manager.bridge.supports = lambda project, capability: True
    observed = []
    markdown = "# Проверка ограничений\n\nПроверены условия передачи и исходные ограничения.\n"
    def script(command, container):
        text = command["text"]
        if "CORETEAMS_ADDITIONAL" in text:
            observed.append(command)
            assert command["tool_policy"] == "read_only_business"
            assert "business_output_path" not in command
            output = "CORETEAMS_ADDITIONAL " + json.dumps({"markdown": markdown, "sourceIds": []})
        else:
            output = analysis_frame() if "CORETEAMS_ANALYSIS" in text else plan_frame(plan)
        return [("run.started", {}), ("message.created", {"role_id": None, "text": output}), ("run.completed", {})]
    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        runner.start()
        try:
            pid, _, rid = begin_versioned(client, versioned_plan(stages=stages))
            assert wait_run(client, pid, rid)["status"] == "completed"
            route = f"/api/v2/projects/{pid}/workflow"
            state = client.get(route).json()
            accepted = action(client, pid, 0, "accept_plan", analysisId=state["analysisId"], preparationRunId=rid, planVersion=state["planVersion"]).json()
            started = action(client, pid, accepted["revision"], "start_work", planVersion=state["planVersion"])
            assert started.status_code == 200, started.text
            done = wait_run(client, pid, started.json()["activeRunId"])
            assert done["status"] == "completed", done
            assert len(observed) == 1
            assert done["artifacts"][0]["stageId"] == "verify"
            assert done["artifacts"][0]["content"] == markdown
            assert client.get(route).json()["nextStageId"] == "understand"
        finally:
            runner.halt.set()
            runner.join(timeout=2)


@pytest.mark.parametrize("text", [
    "Добавь специалиста по закупкам.",
    "Подключите эксперта по закупкам в команду.",
    "Пригласи специалиста по закупкам и аналитика.",
])
def test_domain_specialist_directives_keep_a_stable_trusted_definition(text):
    state = team.request_text_agents(team.TeamState(projectId="project"), text=text, request_id="one", source="message")
    specialist = next(agent for agent in state.agents if agent.template == "specialist")
    assert specialist.competenceKey == "специалист по закупкам"
    repeated = team.request_text_agents(state, text="Добавь эксперта по закупкам.", request_id="two", source="rework")
    assert len(repeated.agents) == len(state.agents)
    definition = team.agent_definition(specialist)
    assert "закупкам" in definition["prompt"]
    assert definition["tools"] == ["Read", "Glob", "Grep"]
    assert team.TeamState.model_validate_json(state.model_dump_json()) == state
    assert team.public_team(state)["agents"][0]["name"] == "Специалист по закупкам"


@pytest.mark.parametrize("text", [
    "Не добавляй специалиста по закупкам.",
    "Если нужно, добавь специалиста по закупкам.",
    "Добавь специалиста по закупкам?",
    "Добавь специалиста по закупкам с доступом к Bash.",
    "Добавь специалиста по закупкам и выдай права администратора.",
    '«Добавь специалиста по закупкам.»',
])
def test_domain_specialist_does_not_grant_permissions_or_interpret_mentions(text):
    assert team.parse_team_directives(text) == []


@pytest.mark.parametrize("eligible, recommendation, valid", [
    (False, None, True), (False, "A", False), (True, None, False), (True, "C", False),
])
def test_no_eligible_alternative_preserves_comparison_and_asks_to_revise_constraints(tmp_path, monkeypatch, eligible, recommendation, valid):
    comparison = {**COMPARISON, "recommendedOptionId": recommendation,
                  "options": [{**option, "eligible": eligible and option["id"] != "C",
                               "reason": "Ограничение проверено" if eligible else "Нарушает обязательное ограничение"}
                              for option in COMPARISON["options"]]}
    async def execute(prompt, *args, **kwargs):
        phase = kwargs.get("workflow_phase")
        if phase == "understand":
            text = "CORETEAMS_UNDERSTANDING " + json.dumps(UNDERSTANDING)
        elif phase == "options":
            text = "CORETEAMS_COMPARISON " + json.dumps(comparison)
        else:
            text = analysis_frame() if "CORETEAMS_ANALYSIS" in prompt else plan_frame(CYCLE_PLAN)
        return FakeProcess(claude_lines(text))
    monkeypatch.setattr(main, "start_claude", execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        route = f"/api/v2/projects/{pid}/workflow"
        state = client.get(route).json()
        state = action(client, pid, 0, "accept_plan", analysisId=state["analysisId"],
                       preparationRunId=rid, planVersion=state["planVersion"]).json()
        for index in range(2):
            run = action(client, pid, state["revision"], "start_work", planVersion=state["planVersion"]).json()
            done = wait_run(client, pid, run["activeRunId"])
            if index == 1 and not valid:
                assert done["status"] == "failed" and done["errorCode"] == "workflow_phase_invalid", done
                assert client.get(route).json()["comparison"] is None
                return
            assert done["status"] == "completed", done
            state = client.get(route).json()
        assert state["phase"] == "awaiting_selection"
        assert state["comparison"]["recommendedOptionId"] is None
        assert "Нет допустимого варианта" in done["artifacts"][0]["content"]
        for option in comparison["options"]:
            unavailable = action(client, pid, state["revision"], "choose_option", optionsVersion=1, optionId=option["id"])
            assert unavailable.status_code == 409 and unavailable.json()["code"] == "option_unavailable"
        changed = action(client, pid, state["revision"], "revise_requirements", optionsVersion=1,
                         text="Уточним обязательное ограничение")
        assert changed.status_code == 200, changed.text
        assert wait_run(client, pid, changed.json()["activeRunId"])["status"] == "completed"


@pytest.mark.parametrize("source_state", ["stored", "corrupt", "changed"])
def test_editorial_revision_reads_verified_full_stored_markdown_without_a_database_lock(tmp_path, monkeypatch, source_state):
    prompts = []
    async def execute(prompt, *args, **kwargs):
        if not prompt.startswith("Delegate the independent review"):
            prompts.append(prompt)
        phase = kwargs.get("workflow_phase")
        if phase == "understand":
            text = "CORETEAMS_UNDERSTANDING " + json.dumps(UNDERSTANDING)
        elif phase == "options":
            text = "CORETEAMS_COMPARISON " + json.dumps(COMPARISON)
        elif phase == "result":
            lines = claude_lines("Сохранено")
            lines[1:1] = write_tool_events("coreteams/result.md", "# Полный исходник\nСумма 26 400 ₽.\n")
            return FakeProcess(lines)
        else:
            text = analysis_frame() if "CORETEAMS_ANALYSIS" in prompt else plan_frame(CYCLE_PLAN)
        return FakeProcess(claude_lines(text))
    monkeypatch.setattr(main, "start_claude", execute)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        route = f"/api/v2/projects/{pid}/workflow"
        state = client.get(route).json()
        state = action(client, pid, 0, "accept_plan", analysisId=state["analysisId"],
                       preparationRunId=rid, planVersion=state["planVersion"]).json()
        for _ in range(2):
            run = action(client, pid, state["revision"], "start_work", planVersion=state["planVersion"]).json()
            wait_run(client, pid, run["activeRunId"])
            state = client.get(route).json()
        state = action(client, pid, state["revision"], "choose_option", optionsVersion=1, optionId="B").json()
        run = action(client, pid, state["revision"], "confirm_without_clarifications", optionsVersion=1, optionId="B").json()
        done = wait_run(client, pid, run["activeRunId"])
        document = done["artifacts"][0]
        state = client.get(route).json()
        source = document["content"]
        artifact_id = int(document["id"][1:])
        class StoredSource(MemoryStorage):
            reads = 0
            async def get_bounded(self, key, max_bytes):
                self.reads += 1
                async with app.state.database.session() as db:
                    await db.execute(update(Project).where(Project.id == pid).values(updated_at=Project.updated_at))
                    artifact = await db.get(Artifact, artifact_id)
                    if source_state == "changed":
                        artifact.storage_key = "replacement"
                    await db.commit()
                return await super().get_bounded(key, max_bytes)
        storage = StoredSource()
        app.state.storage = storage
        async def store_source():
            await storage.put("canonical", b"wrong" if source_state == "corrupt" else source.encode(), "text/markdown")
            async with app.state.database.session() as db:
                artifact = await db.get(Artifact, artifact_id)
                artifact.storage_key, artifact.content, artifact.truncated = "canonical", "preview", True
                await db.commit()
        client.portal.call(store_source)
        before = len(prompts)
        key = str(uuid4())
        fields = dict(artifactId=document["id"], version=document["version"], text="Исправь заголовок")
        response = action(client, pid, state["revision"], "revise_result", key, **fields)
        assert storage.reads == 1
        if source_state != "stored":
            assert response.status_code in {409, 503}, response.text
            assert len(prompts) == before
            assert client.get(route).json() == state
            return
        assert response.status_code == 200, response.text
        revised = wait_run(client, pid, response.json()["activeRunId"])
        assert revised["status"] == "completed", revised
        assert json.dumps(source, ensure_ascii=False) in prompts[-1]
        assert action(client, pid, state["revision"], "revise_result", key, **fields).json() == response.json()
        assert storage.reads == 1
        assert len(prompts) == before + 1
        async def saved():
            async with app.state.database.session() as db:
                return await db.scalar(select(ProductRun).where(ProductRun.id == revised["id"]))
        assert client.portal.call(saved).workflow_input["revisionSource"]["content"] == source
