"""PPS-285: generate and retrieve the exact draft attached to an approved result."""

import hashlib
import io
import json
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import backend.main as main
from backend.db import Database
from backend.models import ProductSkill, ProjectRun
from backend.public_events import question_asked_event
from backend.repository import _append_event_in_transaction
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import make_app
from backend.tests.test_product_api import FakeClaude, plan, post, wait_run


RULES = {"requiredColumns": ["application_id", "city"], "uniqueColumns": ["application_id"]}
REVISED_RULES = {"requiredColumns": ["application_id", "city", "status"], "uniqueColumns": ["application_id"]}


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(main, "start_claude", fake)
    return fake


def _start(client, fake_claude, *, stage_id="understand"):
    body = plan(title="Проверка заявок", goal="Проверить CSV перед загрузкой")
    created = post(client, "projects", body)
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    fake_claude.writes.append([
        ("coreteams/understand.md", "# Постановка задачи"),
        ("coreteams/options.md", "# Проверка CSV\nНужны application_id и city"),
        ("notes/extra.md", "# Служебная заметка"),
    ])
    created = post(client, f"projects/{project_id}/runs", {**body, "stageId": stage_id})
    assert created.status_code == 201, created.text
    run = wait_run(client, project_id, created.json()["id"])
    assert run["status"] == "completed", run
    return project_id, body, run


def _document(run, document_id="options"):
    return next(artifact for artifact in run["artifacts"] if artifact["documentId"] == document_id)


def _artifact_route(project_id, run, artifact):
    return f"projects/{project_id}/runs/{run['id']}/artifacts/{artifact['id']}"


def _skill_url(project_id, run, artifact):
    return f"/api/v2/{_artifact_route(project_id, run, artifact)}/skill"


def _approve(client, project_id, run, artifact):
    response = post(client, f"{_artifact_route(project_id, run, artifact)}/approve", {
        "artifactId": artifact["id"], "version": artifact["version"],
    })
    assert response.status_code == 200 and response.json()["approved"] is True, response.text


def _assert_zip(response, metadata):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert hashlib.sha256(response.content).hexdigest() == metadata["sha256"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        skill = archive.read(next(name for name in names if name.endswith("/SKILL.md"))).decode()
        report = archive.read(next(name for name in names if name.endswith("/REPORT.md"))).decode()
        manifest = json.loads(archive.read(next(name for name in names if name.endswith("/manifest.json"))))
        assert any("/scripts/" in name and name.endswith(".py") for name in names)
        assert skill.startswith("---\n") and "description:" in skill
        assert "NOT_RUN" in report
        for field in ("projectId", "runId", "artifactId", "version", "status"):
            assert manifest[field] == metadata[field]


def _assert_downloaded_script_finds_errors(response, tmp_path):
    # This file is new and deliberately not the example bundled in the ZIP.
    new_csv = tmp_path / "next-week.csv"
    new_csv.write_text("application_id,city\n0042,Moscow\n0007,\n0042,Perm\n", encoding="utf-8")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        script_entry = next(name for name in archive.namelist() if name.endswith("/scripts/check_csv.py"))
        root = script_entry.split("/", 1)[0]
        rules_entry = f"{root}/references/rules.json"
        for entry in (script_entry, rules_entry):
            path = tmp_path / entry
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.read(entry))

    result = subprocess.run(
        [sys.executable, str(tmp_path / script_entry), str(new_csv)], cwd=tmp_path,
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["status"] == "not_ready"
    assert report["checkedRows"] == 3 and report["issueCount"] == 2
    assert report["issues"] == [
        {"code": "blank_value", "column": "city", "line": 3},
        {"code": "duplicate_key", "firstLine": 2, "line": 4},
    ]


def test_skill_is_a_persisted_draft_and_replays_identical_zip(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        cookies = dict(client.cookies)
        project_id, _, run = _start(client, claude)
        document = _document(run)
        assert document["saved"] and document["version"] == 1
        assert run["stageId"] != document["stageId"]  # Initial execution writes all stages.
        url = _skill_url(project_id, run, document)
        assert client.get(url).status_code == 404
        assert client.get(f"{url}/zip").status_code == 404
        missing_approval = client.post(url, json=RULES)
        assert missing_approval.status_code == 409, missing_approval.text
        assert missing_approval.json()["code"] == "skill_not_available"
        _approve(client, project_id, run, document)

        invalid = client.post(url, json={**RULES, "requiredColumns": []})
        assert invalid.status_code == 422, invalid.text
        assert client.get(url).status_code == 404

        created = client.post(url, json=RULES)
        assert created.status_code in {200, 201}, created.text
        metadata = created.json()
        assert metadata == {
            "status": "not_run", "projectId": project_id, "runId": run["id"],
            "artifactId": document["id"], "version": 1, "sha256": metadata["sha256"],
        }
        original = client.get(f"{url}/zip")
        _assert_zip(original, metadata)
        _assert_downloaded_script_finds_errors(original, tmp_path)
        replay = client.post(url, json=RULES)
        assert replay.status_code == 200 and replay.json() == metadata, replay.text

        conflict = client.post(url, json=REVISED_RULES)
        assert conflict.status_code == 409 and conflict.json()["code"] == "skill_rules_conflict"
        assert client.get(url).json() == metadata

    fresh_app = main.create_app(Database(app.state.database.url), app.state.settings)
    with TestClient(fresh_app, cookies=cookies) as client:
        assert client.get(url).json() == metadata
        repeated = client.get(f"{url}/zip")
        assert repeated.content == original.content
        _assert_zip(repeated, metadata)

        async def damage_stored_archive():
            async with fresh_app.state.database.session() as session:
                await session.execute(update(ProductSkill).where(ProductSkill.sha256 == metadata["sha256"])
                                      .values(archive=b"damaged archive"))
                await session.commit()

        client.portal.call(damage_stored_archive)
        damaged = client.get(f"{url}/zip")
        assert damaged.status_code == 503 and damaged.json()["code"] == "skill_unavailable"


def test_skill_source_must_be_final_and_completed(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project_id, _, run = _start(client, claude, stage_id="options")
        final = _document(run)
        extra = _document(run, "notes/extra.md")
        assert extra["stageId"] == final["stageId"] and extra["documentId"] != final["documentId"]
        for artifact in (_document(run, "understand"), extra):
            _approve(client, project_id, run, artifact)
            response = client.post(_skill_url(project_id, run, artifact), json=RULES)
            assert response.status_code == 409 and response.json()["code"] == "skill_not_available", response.text
        _approve(client, project_id, run, final)

        async def late_question():
            async with app.state.database.session() as session:
                link = await session.scalar(select(ProjectRun).where(ProjectRun.product_run_id == run["id"]))
                await _append_event_in_transaction(
                    session, link.run_id, allow_terminal=True,
                    event_data=question_asked_event([{"text": "Какие поля обязательны?", "options": []}]),
                )
                await session.commit()

        client.portal.call(late_question)
        assert wait_run(client, project_id, run["id"])["status"] == "waiting_for_input"
        response = client.post(_skill_url(project_id, run, final), json=RULES)
        assert response.status_code == 409 and response.json()["code"] == "skill_not_available", response.text


def test_simultaneous_requests_get_one_version_of_the_skill(tmp_path, claude):
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        project_id, _, run = _start(client, claude)
        document = _document(run)
        url = _skill_url(project_id, run, document)
        _approve(client, project_id, run, document)
        ready = Barrier(2, timeout=5)

        def generate():
            ready.wait()
            return client.post(url, json=RULES)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(generate)
            second = pool.submit(generate)
            responses = [first.result(timeout=10), second.result(timeout=10)]

        assert all(response.status_code in {200, 201} for response in responses), [r.text for r in responses]
        first_metadata, repeated_metadata = (response.json() for response in responses)
        assert first_metadata == repeated_metadata
        _assert_zip(client.get(f"{url}/zip"), first_metadata)


def test_skill_versions_and_ownership_are_isolated(tmp_path, claude):
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        owner_cookies = dict(client.cookies)
        project_id, body, first = _start(client, claude)
        source = _document(first)
        first_url = _skill_url(project_id, first, source)
        _approve(client, project_id, first, source)
        created = client.post(first_url, json=RULES)
        assert created.status_code in {200, 201}, created.text
        first_meta = created.json()
        first_zip = client.get(f"{first_url}/zip")
        _assert_zip(first_zip, first_meta)

        claude.writes.append([("coreteams/options.md", "# Проверка CSV\nТеперь нужен status")])
        reworked = post(client, f"projects/{project_id}/runs", {
            **body, "stageId": "options", "parentRunId": first["id"], "sourceArtifactId": source["id"],
            "documentId": "options", "sourceVersion": 1, "text": "Добавьте обязательный столбец status",
        })
        assert reworked.status_code == 201, reworked.text
        second = wait_run(client, project_id, reworked.json()["id"])
        revised = _document(second)
        assert revised["version"] == 2
        second_url = _skill_url(project_id, second, revised)
        mismatched = _skill_url(project_id, second, source)
        assert client.post(mismatched, json=RULES).status_code == 404
        assert client.get(f"{mismatched}/zip").status_code == 404
        _approve(client, project_id, second, revised)
        created = client.post(second_url, json=REVISED_RULES)
        assert created.status_code in {200, 201}, created.text
        second_meta = created.json()
        assert second_meta["version"] == 2 and second_meta["runId"] == second["id"]
        assert second_meta["sha256"] != first_meta["sha256"]
        _assert_zip(client.get(f"{second_url}/zip"), second_meta)

        client.cookies.clear()
        sign_in(client, "beta@example.com")
        for request in (client.get(first_url), client.get(f"{first_url}/zip"), client.post(first_url, json=RULES)):
            assert request.status_code == 404 and request.json()["code"] == "project_not_found"
        client.cookies.clear()
        assert client.get(f"{first_url}/zip").status_code == 401
        client.cookies.update(owner_cookies)
        assert client.get(first_url).json() == first_meta
        assert client.get(f"{first_url}/zip").content == first_zip.content
