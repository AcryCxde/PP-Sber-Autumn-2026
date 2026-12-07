"""PPS-285: one downloaded role package for the exact approved robot result."""

import hashlib
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.db import Database
from backend.main import create_app
from backend.models import Artifact, ArtifactConfirmation, Project, ProjectRun
from backend.public_events import question_asked_event
from backend.repository import _append_event_in_transaction
from backend.tests.auth_helpers import sign_in
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_history_api import make_app
from backend.tests.test_product_api import FakeClaude, plan, post, wait_run
from backend.tests.test_runner_executor import FakeRunner, make_runner_app


BUDGET_Q = "Какой стартовый бюджет проекта?"
STOP_Q = "Известны ли условия остановки?"
FINAL = "coreteams/options.md"


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr("backend.main.start_claude", fake)
    return fake


def start(client, claude, *, team=("implementer",)):
    body = plan(
        title="Проверка неизменяемого робота-навигатора",
        goal="Проверить, возможен ли безопасный тест неизменяемого робота на площадке",
        context="",
        answers=["Проверка без изменений робота", "", ""],
        team=list(team),
    )
    project_id = post(client, "projects", body).json()["id"]
    claude.writes.append([("coreteams/understand.md", "# Разбор задачи"), (FINAL, "# Предварительный документ")])
    response = post(client, f"projects/{project_id}/runs", {**body, "stageId": "understand"})
    assert response.status_code == 201, response.text
    run = wait_run(client, project_id, response.json()["id"])
    return project_id, body, run


def ask(client, app, project_id, run_id, question):
    async def record():
        async with app.state.database.session() as session:
            link = await session.scalar(select(ProjectRun).where(
                ProjectRun.project_id == project_id, ProjectRun.product_run_id == run_id,
            ).order_by(ProjectRun.created_at.desc()).limit(1))
            await _append_event_in_transaction(
                session, link.run_id, allow_terminal=True,
                event_data=question_asked_event([{"text": question, "options": []}]),
            )
            await session.commit()
        return link.run_id

    question_backend_id = client.portal.call(record)
    waiting = wait_run(client, project_id, run_id)
    assert waiting["status"] == "waiting_for_input"
    assert [item["text"] for item in waiting["question"]["questions"]] == [question]
    return waiting["question"]["id"], question_backend_id


def answer(client, claude, project_id, run_id, question_id, question, value, final_text, *, key=None):
    claude.writes.append([(FINAL, final_text)])
    reply = post(client, f"projects/{project_id}/runs/{run_id}/answers", {
        "questionId": question_id, "answers": {question: value},
    }, key)
    assert reply.status_code == 200 and reply.json()["id"] == run_id, reply.text
    result = wait_run(client, project_id, run_id, ("completed", "failed"))
    assert result["status"] == "completed", result
    return result


def artifact_route(project_id, run_id, document):
    return f"projects/{project_id}/runs/{run_id}/artifacts/{document['id']}"


def approve(client, project_id, run_id, document):
    receipt = post(client, artifact_route(project_id, run_id, document) + "/approve", {
        "artifactId": document["id"], "version": document["version"],
    })
    assert receipt.status_code == 200 and receipt.json()["approved"], receipt.text


def final_versions(run):
    return [item for item in run["artifacts"] if item["documentId"] == "options"]


def stored_evidence(files):
    return json.loads(files["references/confirmed-answers.json"])


def budgets(files):
    return [record["facts"]["budgetRub"] for record in stored_evidence(files) if "budgetRub" in record["facts"]]


def package(client, url, *, expected_version, expected_run, expected_project):
    created = client.post(url, json={})
    assert created.status_code == 200, created.text
    assert client.post(url, json={}).json() == client.get(url).json() == created.json()
    metadata = created.json()
    assert metadata["projectId"] == expected_project
    assert metadata["runId"] == metadata["productRunId"] == expected_run
    assert metadata["version"] == expected_version and metadata["status"] == "not_run"
    assert metadata["artifactId"] == metadata["resultVersionId"] == url.split("/")[-2]
    download = client.get(url + "/zip")
    assert download.status_code == 200, download.text
    assert download.headers["content-type"] == "application/zip"
    assert download.content == client.get(url + "/zip").content
    assert hashlib.sha256(download.content).hexdigest() == metadata["sha256"]
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert archive.testzip() is None
        files = {path.split("/", 1)[1]: archive.read(path).decode("utf-8") for path in archive.namelist()}
    manifest = json.loads(files["manifest.json"])
    assert manifest["runId"] == manifest["technicalRunId"] == metadata["technicalRunId"]
    for field in ("projectId", "productRunId", "artifactId", "resultVersionId", "version", "status"):
        assert manifest[field] == metadata[field]
    return metadata, files


def test_implementer_skill_uses_only_confirmed_inputs_at_the_saved_approved_version(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        owner_cookies = dict(client.cookies)
        project_id, body, before = start(client, claude)
        run_id = before["id"]
        assert "ровно один элемент questions" in claude.prompts[0]
        assert "не предлагай его модифицировать" in claude.prompts[0]
        first = final_versions(before)[0]
        first_url = "/api/v2/" + artifact_route(project_id, run_id, first) + "/implementer-skill"
        assert client.get(first_url).status_code == 404
        assert client.post(first_url, json={}).json()["code"] == "skill_not_available"
        approve(client, project_id, run_id, first)
        assert client.post(first_url, json={"budget": "75 000 ₽"}).status_code == 422

        budget_id, question_backend_id = ask(client, app, project_id, run_id, BUDGET_Q)
        assert client.post(first_url, json={}).json()["code"] == "skill_not_available"
        rejected = post(client, f"projects/{project_id}/runs/{run_id}/answers", {
            "questionId": "stale", "answers": {BUDGET_Q: "99 000 ₽"},
        })
        assert rejected.status_code == 409
        second_run = answer(client, claude, project_id, run_id, budget_id, BUDGET_Q,
                            "20 000 ₽", "# Сохранённая версия без готовности к испытанию")
        second = final_versions(second_run)[-1]
        approve(client, project_id, run_id, second)
        second_url = "/api/v2/" + artifact_route(project_id, run_id, second) + "/implementer-skill"
        csv_on_implementer = client.post(second_url.removesuffix("/implementer-skill") + "/skill", json={
            "requiredColumns": ["city"], "uniqueColumns": [],
        })
        assert csv_on_implementer.status_code == 409

        first_meta, first_docs = package(client, first_url, expected_version=1, expected_run=run_id,
                                         expected_project=project_id)
        second_meta, second_docs = package(client, second_url, expected_version=2, expected_run=run_id,
                                           expected_project=project_id)
        assert first_meta["technicalRunId"] == question_backend_id
        assert second_meta["technicalRunId"] != question_backend_id  # distinct CLI backend attempts
        assert budgets(first_docs) == []
        assert budgets(second_docs) == [20_000]
        assert second_meta["sha256"] != first_meta["sha256"]

        # A rework has a new ProductRun. It must not import answers from the original Run.
        claude.writes.append([(FINAL, "# Доработанная версия")])
        revision_request = post(client, f"projects/{project_id}/runs", {
            **body, "team": ["editor"], "stageId": "options",
            "parentRunId": run_id, "sourceArtifactId": second["id"], "documentId": "options",
            "sourceVersion": second["version"], "text": "Питание: 24 В",
        })
        assert revision_request.status_code == 201, revision_request.text
        revision = wait_run(client, project_id, revision_request.json()["id"])
        revision_id = revision["id"]
        third = final_versions(revision)[-1]
        assert revision_id != run_id
        assert "## Правила ответственного за реализацию" in claude.prompts[-1]
        approve(client, project_id, revision_id, third)
        third_url = "/api/v2/" + artifact_route(project_id, revision_id, third) + "/implementer-skill"
        mismatched = "/api/v2/" + artifact_route(project_id, revision_id, second) + "/implementer-skill"
        assert client.post(mismatched, json={}).status_code == 404
        assert client.get(mismatched + "/zip").status_code == 404
        _, third_docs = package(client, third_url, expected_version=3, expected_run=revision_id,
                                expected_project=project_id)
        assert budgets(third_docs) == []
        assert [item["facts"] for item in stored_evidence(third_docs)] == [{"powerVoltageV": 24}]
        assert client.get(second_url).json() == second_meta

        client.cookies.clear()
        sign_in(client, "beta@example.com")
        assert client.post(second_url, json={}).status_code == 404
        assert client.get(second_url + "/zip").status_code == 404

    fresh_app = create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(fresh_app, cookies=owner_cookies) as reopened:
        assert reopened.get(second_url).json() == second_meta
        stored = reopened.get(second_url + "/zip")
        assert stored.status_code == 200
        assert hashlib.sha256(stored.content).hexdigest() == second_meta["sha256"]


@pytest.mark.parametrize("split_transport", [False, True])
def test_transport_provenance_requires_matching_saved_result_and_answer_links(tmp_path, claude, split_transport):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project_id, _, before = start(client, claude)
        run_id = before["id"]
        budget_id, _ = ask(client, app, project_id, run_id, BUDGET_Q)
        answered = answer(client, claude, project_id, run_id, budget_id, BUDGET_Q,
                          "20 000 ₽", "# Первый ответ сохранён")
        stop_id, second_attempt_id = ask(client, app, project_id, run_id, STOP_Q)
        final = answer(client, claude, project_id, run_id, stop_id, STOP_Q,
                       "Условия остановки неизвестны", "# Итог без допуска")
        assert len(final_versions(answered)) == 2
        document = final_versions(final)[-1]
        artifact_id = int(document["id"][1:])
        transport_run_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        foreign_run_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

        async def set_bindings():
            async with app.state.database.session() as session:
                project = await session.get(Project, project_id)
                artifact = await session.get(Artifact, artifact_id)
                links = (await session.scalars(select(ProjectRun).where(
                    ProjectRun.product_run_id == run_id,
                ).order_by(ProjectRun.created_at))).all()
                assert links[1].run_id == second_attempt_id
                assert [link.kind for link in links] == ["stage", "answer", "answer"]
                assert links[1].confirmed_answer["questionId"] == budget_id
                assert links[2].confirmed_answer["questionId"] == stop_id
                # The final artifact originated from an unrelated transport; its accepted Q&A
                # does not become evidence when a continuity boundary was crossed.
                for link in links[:-1]:
                    link.transport_run_id = foreign_run_id if split_transport else transport_run_id
                links[-1].transport_run_id = transport_run_id
                session.add(ArtifactConfirmation(
                    run_id=artifact.run_id, project_id=project.conversation_id,
                    transport_run_id=transport_run_id, artifact_id="robot-test",
                    source_event_seq=artifact.event_seq, version_id="test-version",
                    receipt={}, sha256=artifact.sha256, size_bytes=artifact.size_bytes, status="confirmed",
                ))
                await session.commit()
                return artifact.run_id

        actual_backend_id = client.portal.call(set_bindings)
        approve(client, project_id, run_id, document)
        url = "/api/v2/" + artifact_route(project_id, run_id, document) + "/implementer-skill"
        metadata, docs = package(client, url, expected_version=3, expected_run=run_id, expected_project=project_id)
        assert metadata["technicalRunId"] == transport_run_id
        manifest = json.loads(docs["manifest.json"])
        assert manifest["backendRunId"] == actual_backend_id
        assert budgets(docs) == ([] if split_transport else [20_000])
        ids = {record["questionId"] for record in stored_evidence(docs)}
        if split_transport:
            assert not ids & {budget_id, stop_id}
        else:
            assert ids >= {budget_id, stop_id}


def test_non_implementer_run_cannot_create_role_archive(tmp_path, claude):
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project_id, _, run = start(client, claude, team=("editor",))
        document = final_versions(run)[0]
        approve(client, project_id, run["id"], document)
        url = "/api/v2/" + artifact_route(project_id, run["id"], document) + "/implementer-skill"
        denied = client.post(url, json={})
        assert denied.status_code == 409 and denied.json()["code"] == "skill_not_available"


def test_runner_replies_keep_one_transport_and_bind_skill(tmp_path):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    result = "# Документ об испытании\nУсловия остановки неизвестны.\n".encode()

    def question(question_id, prompt):
        return "facilitator.question", {"question_id": question_id, "questions": [{
            "text": prompt, "header": None, "multi_select": False,
            "allow_custom": True, "options": [],
        }]}

    def script(command, container):
        if command["kind"] == "message":
            return [("run.started", {}), question("budget", BUDGET_Q)]
        if command["fork_id"] == "budget":
            return [
                ("user.answer.accepted", {"question_id": "budget", "answers": command["answers"]}),
                question("stop", STOP_Q),
            ]
        container.files[f"/workspace/project/{FINAL}"] = result
        return [
            ("user.answer.accepted", {"question_id": "stop", "answers": command["answers"]}),
            ("artifact.created", {"artifact_id": "robot-result", "path": FINAL, "commit_sha": "result-v1",
                                  "role_id": None, "size_bytes": len(result),
                                  "sha256": hashlib.sha256(result).hexdigest()}),
            ("run.completed", {}),
        ]

    with TestClient(app) as client:
        sign_in(client)
        runner = FakeRunner(app.state.runner_transport, docker, script)
        runner.start()
        try:
            body = plan(title="Неизменяемый робот", goal="Безопасная проверка в помещении",
                        context="", answers=["Не менять робота", "", ""], team=["implementer"])
            project_id = post(client, "projects", body).json()["id"]
            created = post(client, f"projects/{project_id}/runs", {**body, "stageId": "understand"})
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            question_ids: set[str] = set()
            for prompt, reply in ((BUDGET_Q, "20 000 ₽"), (STOP_Q, "Неизвестно")):
                waiting = wait_run(client, project_id, run_id)
                assert waiting["status"] == "waiting_for_input", waiting
                assert [item["text"] for item in waiting["question"]["questions"]] == [prompt]
                question_id = waiting["question"]["id"]
                question_ids.add(question_id)
                answered = post(client, f"projects/{project_id}/runs/{run_id}/answers", {
                    "questionId": question_id, "answers": {prompt: reply},
                })
                assert answered.status_code == 200 and answered.json()["id"] == run_id, answered.text
            done = wait_run(client, project_id, run_id)
            assert done["status"] == "completed", done
            document = final_versions(done)[0]
            assert client.get(document["file"]["downloadUrl"]).content == result
            approve(client, project_id, run_id, document)
            url = "/api/v2/" + artifact_route(project_id, run_id, document) + "/implementer-skill"
            metadata, docs = package(client, url, expected_version=1, expected_run=run_id,
                                     expected_project=project_id)
            manifest = json.loads(docs["manifest.json"])
            initial, budget_reply, stop_reply = runner.received
            assert metadata["technicalRunId"] == initial["id"] == runner.turn
            assert manifest["backendRunId"] == stop_reply["id"] != initial["id"]
            assert budget_reply["answers"] == {BUDGET_Q: "20 000 ₽"}
            assert stop_reply["answers"] == {STOP_Q: "Неизвестно"}
            assert budgets(docs) == [20_000]
            records = [record for record in stored_evidence(docs) if record["questionId"] is not None]
            assert {record["questionId"] for record in records} == question_ids
            assert {record["answerRunId"] for record in records} == {budget_reply["id"], stop_reply["id"]}
            assert any(record["status"] == "unknown" and "stopConditions" in record["topics"] for record in records)
        finally:
            runner.halt.set()
            runner.join(timeout=3)
