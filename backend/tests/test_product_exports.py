"""Exact-version downloads through the real V2 HTTP boundary, with a fake executor."""

import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from html.parser import HTMLParser
from xml.etree import ElementTree
from unittest.mock import AsyncMock
import io
import os
import sys
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.models import Artifact, ArtifactExport, Project
from backend.storage import MemoryStorage
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import make_app
from backend.tests.test_product_api import claude as _claude, post, started_project, wait_run

claude = _claude


NODE = Path(os.environ.get("PRODUCT_DOCX_NODE", "/opt/coreteams-docx/node"))
CLI = Path(os.environ.get("PRODUCT_DOCX_CLI", str(
    Path(__file__).resolve().parents[2] / "runner/document-tools/docx/src/cli.mjs"
)))


def route(project, run, artifact, format="html"):
    return f"/api/v2/projects/{project}/runs/{run}/artifacts/{artifact}/download/{format}"


def configure_docx(app):
    if not NODE.is_file() or not (CLI.parent.parent / "node_modules/docx/package.json").is_file():
        pytest.skip("Pinned local Node 24 and docx@9.16.2 are not installed")
    app.state.settings.product_docx_node = NODE
    app.state.settings.product_docx_cli = CLI


def change_artifact(client, app, artifact_id, **values):
    async def change():
        async with app.state.database.session() as session:
            item = await session.get(Artifact, int(artifact_id[1:]))
            for key, value in values.items():
                setattr(item, key, value)
            await session.commit()
    client.portal.call(change)


class ExportHTML(HTMLParser):
    def __init__(self, value):
        super().__init__()
        self.elements = []
        self.feed(value)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


FORMATTED_SOURCE = (
    '# Решение для Иванова\r\n\r\n'
    '## Стоимость\n- **Сумма**: 12 345 ₽\n- `Единица`: месяц\n\n'
    '1. Проверить\n2. Согласовать\n\n'
    '| Поле | Значение |\n| :--- | ---: |\n'
    '| Цена | 12 345 ₽ |\n| Условие | Договор \\| приложение |\n'
    '| Источник | [Банк](https://example.org/report?x=1&y=2) |\n'
    '| Идентификатор | ' + 'ДлинноеЗначение' * 25 + ' |\n\n'
    '### Источники\n[Банк](https://example.org/report?x=1&y=2)\n\n'
    '```text\nпервая строка\nвторая строка\n```\n'
)


def test_formatted_html_and_md_through_download_route(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        data = FORMATTED_SOURCE.encode()
        digest = hashlib.sha256(data).hexdigest()
        change_artifact(client, app, document["id"], content=FORMATTED_SOURCE,
                        size_bytes=len(data), sha256=digest)
        response = client.get(route(project, run["id"], document["id"]))
        assert response.status_code == 200, response.text
        elements = ExportHTML(response.text).elements
        tags = [tag for tag, _ in elements]
        for tag in ["h1", "h2", "h3", "ul", "ol", "li", "table", "thead", "tbody", "th", "td", "strong", "code"]:
            assert tag in tags
        assert tags.count("table") == 1 and tags.count("th") == 2
        assert "Договор | приложение" in response.text
        assert "12 345 ₽" in response.text and "ДлинноеЗначение" * 25 in response.text
        links = [attrs for tag, attrs in elements if tag == "a"]
        assert links and all(item["href"] == "https://example.org/report?x=1&y=2" for item in links)
        assert all("noreferrer" in item["rel"] for item in links)
        assert '@media print' in response.text and 'overflow-wrap:anywhere' in response.text
        assert response.headers["x-source-sha256"] == digest
        assert response.headers["x-content-sha256"] == hashlib.sha256(response.content).hexdigest()
        assert "sandbox" in response.headers["content-security-policy"]
        md = client.get(route(project, run["id"], document["id"], "md"))
        assert md.content == data and md.headers["x-source-sha256"] == digest


@pytest.mark.parametrize("markup", [
    '<script>alert(1)</script><iframe src="https://example.org"></iframe>',
    '<img src="https://example.org/a" onerror="alert(1)">',
    '![Картинка](https://example.org/a)',
    '[Опасно](javascript:alert(1))', '[Опасно](data:text/html;base64,abc)',
    '[Опасно](file:///etc/passwd)', '[Опасно](//example.org/a)',
    '[Опасно](java\tscript:alert)', '[Опасно](https://user:pass@example.org)',
])
def test_html_does_not_activate_untrusted_markup_or_resources(markup):
    from backend.product_exports import html_document

    result = html_document(markup.encode(), '<unsafe title>').decode()
    elements = ExportHTML(result).elements
    assert not {tag for tag, _ in elements} & {"script", "iframe", "img", "object", "embed", "link"}
    assert not [attrs for tag, attrs in elements if tag == "a"]
    assert '&lt;unsafe title&gt;' in result
    assert 'Content-Security-Policy' in result and 'default-src' in result


def test_html_subset_handles_optional_pipe_tables_fences_and_unbounded_list_markers():
    from backend.product_exports import html_document

    source = ('###### Детали\n\nПоле | Значение\n--- | ---\nЦена | 12 345 ₽\n'
              'Коротко\n\n~~~text\n# Только код\n<script>\n~~~\n\n'
              + '1' * 5000 + '. Сохранить текст\n')
    result = html_document(source.encode(), "Итог").decode()
    tags = [tag for tag, _ in ExportHTML(result).elements]
    assert 'h6' in tags and 'table' in tags and tags.count('th') == 2
    assert '<p>Коротко</p>' in result
    assert '# Только код\n&lt;script&gt;' in result
    assert '1' * 5000 + '. Сохранить текст' in result
    assert 'ol' not in tags and 'script' not in tags


def test_formatted_docx_preserves_structure_and_visible_sources(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        configure_docx(app)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        data = FORMATTED_SOURCE.encode()
        digest = hashlib.sha256(data).hexdigest()
        change_artifact(client, app, document["id"], content=FORMATTED_SOURCE,
                        size_bytes=len(data), sha256=digest)
        response = client.get(route(project, run["id"], document["id"], "docx"))
        assert response.status_code == 200, response.text
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            xml = ElementTree.fromstring(archive.read("word/document.xml"))
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            assert xml.find(".//w:tbl", ns) is not None
            assert xml.find(".//w:tblHeader", ns) is not None
            assert xml.find(".//w:numPr", ns) is not None
            assert xml.find(".//w:br", ns) is not None
            styles = [item.attrib[f"{{{ns['w']}}}val"] for item in xml.findall(".//w:pStyle", ns)]
            assert {"Heading1", "Heading2", "Heading3"} <= set(styles)
            visible = ''.join(item.text or '' for item in xml.findall(".//w:t", ns))
            for value in ["12 345 ₽", "Договор | приложение", "ДлинноеЗначение" * 25,
                          "https://example.org/report?x=1&y=2"]:
                assert value in visible
            assert digest in archive.read("docProps/core.xml").decode()
        assert response.headers["x-source-sha256"] == digest
        assert response.headers["x-content-sha256"] == hashlib.sha256(response.content).hexdigest()
        assert client.get(route(project, run["id"], document["id"], "md")).content == data


def test_exact_md_and_safe_html_do_not_execute_or_change_approval(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        text = '# Итог\r\n<script src="https://invalid.example/x.js">alert(1)</script>\n![image](https://invalid.example/image)\n& <iframe>\n'
        data = text.encode()
        digest = hashlib.sha256(data).hexdigest()
        change_artifact(client, app, document["id"], content=text, size_bytes=len(data), sha256=digest)
        md = client.get(route(project, run["id"], document["id"], "md"))
        html = client.get(route(project, run["id"], document["id"]))
        assert md.status_code == html.status_code == 200, (md.text, html.text)
        assert md.content == data
        assert md.headers["content-type"] == "text/markdown; charset=utf-8"
        assert html.headers["content-type"] == "text/html; charset=utf-8"
        assert "&lt;script" in html.text and "<script" not in html.text
        assert "<iframe" not in html.text and '<img' not in html.text
        assert "default-src 'none'" in html.headers["content-security-policy"]
        for response, suffix in [(md, "md"), (html, "html")]:
            assert response.headers["x-source-sha256"] == digest
            assert response.headers["x-content-sha256"] == hashlib.sha256(response.content).hexdigest()
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-disposition"] == f'attachment; filename="coreteams-options-v1.{suffix}"'
        assert client.get(route(project, run["id"], document["id"], "html")).content == html.content
        assert len(claude.prompts) == 1
        approval = post(client, f"projects/{project}/runs/{run['id']}/artifacts/{document['id']}/approve", {
            "artifactId": document["id"], "version": 1,
        })
        assert approval.status_code == 200 and approval.json()["approved"]
        legacy = client.get(f"/api/v2/projects/{project}/runs/{run['id']}/artifacts/{document['id']}/zip")
        assert legacy.status_code == 200
        assert client.get(route(project, run["id"], document["id"], "pdf")).status_code == 422


@pytest.mark.parametrize("changes", [
    {"sha256": None}, {"sha256": "0" * 64}, {"size_bytes": 1},
    {"content": None}, {"truncated": True}, {"storage_key": "missing"},
    {"content": "\x00", "size_bytes": 1, "sha256": hashlib.sha256(b"\x00").hexdigest()},
])
def test_missing_or_corrupt_source_fails_closed(tmp_path, claude, changes):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        change_artifact(client, app, document["id"], **changes)
        response = client.get(route(project, run["id"], document["id"], "md"))
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "source_unavailable"
        assert len(claude.prompts) == 1


def test_storage_source_is_bounded_verified_and_utf8(tmp_path, claude):
    app = make_app(tmp_path)
    storage = MemoryStorage()
    with TestClient(app) as client:
        sign_in(client)
        app.state.storage = storage
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        data = ("# Полный документ\n" + "данные\n" * 100).encode()
        storage.objects["saved"] = (data, "text/markdown")
        change_artifact(client, app, document["id"], storage_key="saved", content="preview", truncated=True,
                        size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        assert client.get(route(project, run["id"], document["id"], "md")).content == data
        app.state.settings.artifact_max_storage_bytes = len(data) - 1
        assert client.get(route(project, run["id"], document["id"], "md")).status_code == 503
        app.state.settings.artifact_max_storage_bytes = len(data)
        storage.objects["saved"] = (b"corrupt", "text/markdown")
        assert client.get(route(project, run["id"], document["id"], "md")).status_code == 503
        storage.objects["saved"] = (b"\xff", "text/markdown")
        change_artifact(client, app, document["id"], size_bytes=1, sha256=hashlib.sha256(b"\xff").hexdigest())
        invalid = client.get(route(project, run["id"], document["id"], "md"))
        assert invalid.status_code == 409 and invalid.json()["code"] == "source_not_text"


def test_empty_saved_source_remains_reworkable_and_prior_download_is_immutable(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, body, first = started_project(client, claude)
        source = first["artifacts"][-1]
        change_artifact(client, app, source["id"], content="", size_bytes=0,
                        sha256=hashlib.sha256(b"").hexdigest())
        url = route(project, first["id"], source["id"], "md")
        before = client.get(url)
        assert before.status_code == 200 and before.content == b""
        claude.writes.append([("coreteams/options.md", "# Полный результат")])
        created = post(client, f"projects/{project}/runs", {
            **body, "stageId": "options", "parentRunId": first["id"], "sourceArtifactId": source["id"],
            "documentId": "options", "sourceVersion": 1, "text": "Заполните пустой документ",
        })
        assert created.status_code == 201, created.text
        second = wait_run(client, project, created.json()["id"])
        assert second["status"] == "completed"
        assert client.get(url).content == before.content
        assert client.get(url).headers["x-source-sha256"] == before.headers["x-source-sha256"]
        assert client.get(route(project, second["id"], second["artifacts"][-1]["id"], "md")).content == "# Полный результат".encode()


def test_auth_and_producing_run_are_checked_before_storage_read(tmp_path, claude):
    class NoReads(MemoryStorage):
        async def get_bounded(self, key, max_bytes):
            raise AssertionError("Unauthorized storage access")

    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, body, first = started_project(client, claude)
        source = first["artifacts"][-1]
        claude.writes.append([("coreteams/options.md", "# Новая версия")])
        created = post(client, f"projects/{project}/runs", {
            **body, "stageId": "options", "parentRunId": first["id"], "sourceArtifactId": source["id"],
            "documentId": "options", "sourceVersion": 1, "text": "Уточните",
        })
        assert created.status_code == 201, created.text
        second = wait_run(client, project, created.json()["id"])
        change_artifact(client, app, source["id"], storage_key="forbidden")
        app.state.storage = NoReads()
        assert client.get(route(project, second["id"], source["id"], "md")).status_code == 404
        assert client.get(route(project, first["id"], second["artifacts"][-1]["id"], "md")).status_code == 404
        client.cookies.clear()
        assert client.get(route(project, first["id"], source["id"], "md")).status_code == 401
        sign_in(client, "another@example.com")
        assert client.get(route(project, first["id"], source["id"], "md")).status_code == 404


def test_noncanonical_files_cannot_be_converted(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        change_artifact(client, app, document["id"], path="untrusted.html")
        response = client.get(route(project, run["id"], document["id"]))
        assert response.status_code == 409 and response.json()["code"] == "source_not_markdown"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize("system_root", [r"C:\Windows", None])
async def test_docx_child_environment_preserves_only_windows_system_root(monkeypatch, platform, system_root):
    from backend import product_exports as exports
    from backend.config import Settings
    from backend.product import ProductError

    parent_env = {
        "PATH": "/untrusted/bin",
        "NODE_OPTIONS": "--import=untrusted.mjs",
        "NODE_PATH": "/untrusted/modules",
        "PROVIDER_API_KEY": "must-not-be-forwarded",
    }
    if system_root is not None:
        parent_env["SystemRoot"] = system_root
    monkeypatch.setattr(exports, "os", SimpleNamespace(name=platform, environ=parent_env))
    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    spawn = AsyncMock(side_effect=OSError("stop at process boundary"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    settings = Settings()

    with pytest.raises(ProductError) as failed:
        await exports.generate_docx(b"source", "title", settings, asyncio.Semaphore(1))
    assert failed.value.code == "output_format_unavailable"
    expected = {
        "PATH": "/usr/bin:/bin",
        "CTRUNNER_DOCX_MAX_SOURCE_BYTES": str(settings.runner_docx_max_source_bytes),
        "CTRUNNER_DOCX_MAX_OUTPUT_BYTES": str(settings.runner_docx_max_output_bytes),
    }
    if platform == "nt" and system_root is not None:
        expected["SystemRoot"] = system_root
    assert spawn.await_count == 1
    assert spawn.await_args.kwargs["env"] == expected


def test_docx_uses_actual_pinned_generator_and_source_receipt(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        configure_docx(app)
        capabilities = client.get("/api/v2/capabilities").json()
        assert capabilities["outputFormats"] == {"md": True, "docx": False}
        assert capabilities["downloadFormats"] == {"html": True, "md": True, "docx": True}
        assert capabilities["defaultDownloadFormat"] == "html"
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        response = client.get(route(project, run["id"], document["id"], "docx"))
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert hashlib.sha256(response.content).hexdigest() == response.headers["x-content-sha256"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            assert "Вариант А" in archive.read("word/document.xml").decode()
            assert f"source-sha256={response.headers['x-source-sha256']}" in archive.read("docProps/core.xml").decode()
        assert len(claude.prompts) == 1
        app.state.settings.product_docx_node = tmp_path / "absent-node"
        assert client.get("/api/v2/capabilities").json()["downloadFormats"]["docx"] is False
        assert client.get(route(project, run["id"], document["id"], "docx")).status_code == 503


def test_existing_verified_docx_is_preferred_without_converter_and_old_route_works(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        configure_docx(app)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        generated = client.get(route(project, run["id"], document["id"], "docx"))
        assert generated.status_code == 200, generated.text
        data = generated.content
        digest = hashlib.sha256(data).hexdigest()
        storage = MemoryStorage()
        storage.objects["verified-docx"] = (data, generated.headers["content-type"])
        app.state.storage = storage
        async def save_export():
            async with app.state.database.session() as session:
                source = await session.get(Artifact, int(document["id"][1:]))
                binary = Artifact(run_id=source.run_id, event_seq=10000, path="coreteams/options.docx",
                                  storage_key="verified-docx", size_bytes=len(data), sha256=digest)
                session.add(binary)
                await session.flush()
                exported = ArtifactExport(
                    id=str(uuid4()), source_artifact_id=source.id, export_artifact_id=binary.id,
                    product_run_id=run["id"], commit_sha="a" * 40, generator="coreteams-docx-node-v1",
                    source_sha256=source.sha256, requested_format="docx", detected_format="docx",
                    status="ready", filename="options.docx", content_type=generated.headers["content-type"],
                    sha256=digest, size_bytes=len(data),
                )
                session.add(exported)
                await session.commit()
                return exported.id
        export_id = client.portal.call(save_export)
        app.state.settings.product_docx_node = tmp_path / "absent-node"
        # Saved verified bytes bypass even fully occupied converter capacity.
        limiter = app.state.product_docx_limiter
        client.portal.call(limiter.acquire)
        client.portal.call(limiter.acquire)
        try:
            downloaded = client.get(route(project, run["id"], document["id"], "docx"))
            assert downloaded.status_code == 200 and downloaded.content == data
        finally:
            client.portal.call(limiter.release)
            client.portal.call(limiter.release)
        old_url = f"/api/v2/projects/{project}/runs/{run['id']}/artifacts/{document['id']}/exports/{export_id}/file"
        assert client.get(old_url).content == data
        storage.objects["verified-docx"] = (b"corrupted", "application/octet-stream")
        assert client.get(route(project, run["id"], document["id"], "docx")).status_code == 503
        assert len(claude.prompts) == 1


def test_docx_failure_timeout_and_size_are_explicit(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        configure_docx(app)
        project, _, run = started_project(client, claude)
        url = route(project, run["id"], run["artifacts"][-1]["id"], "docx")
        app.state.settings.runner_docx_max_source_bytes = 1
        assert client.get(url).status_code == 503
        app.state.settings.runner_docx_max_source_bytes = 2 * 1024 * 1024
        app.state.settings.runner_docx_max_output_bytes = 1
        assert client.get(url).status_code == 503
        app.state.settings.runner_docx_max_output_bytes = 20 * 1024 * 1024
        app.state.settings.product_docx_timeout_seconds = 0.000001
        timed_out = client.get(url)
        assert timed_out.status_code == 503 and timed_out.json()["code"] == "output_format_unavailable"
        assert len(claude.prompts) == 1


def test_http_docx_saturation_does_not_block_html_md_and_capacity_recovers(tmp_path, claude, monkeypatch):
    from backend import product_exports as exports

    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    monkeypatch.setattr(exports, "DOCX_QUEUE_TIMEOUT_SECONDS", 0.02)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        both_started = client.portal.call(asyncio.Event)
        stop = client.portal.call(asyncio.Event)
        count = 0

        class Process:
            returncode = None

            async def wait(self):
                await stop.wait()
                self.returncode = 1
                return 1

            def kill(self):
                self.returncode = -9
                stop.set()

        async def spawn(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                both_started.set()
            return Process()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        url = route(project, run["id"], document["id"], "docx")
        with ThreadPoolExecutor(max_workers=2) as pool:
            active = [pool.submit(client.get, url) for _ in range(2)]
            try:
                client.portal.call(asyncio.wait_for, both_started.wait(), 2)
                busy = client.get(url)
                assert busy.status_code == 503 and busy.json()["code"] == "output_format_unavailable"
                assert count == 2
                assert client.get(route(project, run["id"], document["id"], "html")).status_code == 200
                assert client.get(route(project, run["id"], document["id"], "md")).status_code == 200
                assert app.state.product_docx_limiter is not None
            finally:
                client.portal.call(stop.set)
            assert all(future.result(timeout=2).status_code == 503 for future in active)
        assert client.get(url).status_code == 503  # Failed converter, not saturated capacity.
        assert count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_client", [False, True])
async def test_docx_handler_deadline_and_disconnect_cancel_work_and_release_capacity(monkeypatch, disconnect_client):
    from backend.api import product as api
    from backend.product import ProductError

    monkeypatch.setattr(api, "DOCX_RESPONSE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(api, "DOCX_CLEANUP_TIMEOUT_SECONDS", 0.05)
    started, stop, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    limiter = asyncio.Semaphore(1)

    async def work(*args):
        async with limiter:
            started.set()
            try:
                await stop.wait()
            finally:
                cancelled.set()

    async def receive():
        await started.wait()
        if not disconnect_client:
            await stop.wait()
        return {"type": "http.disconnect"}

    monkeypatch.setattr(api, "_download_document", work)
    request = SimpleNamespace(receive=receive)
    if disconnect_client:
        response = await api.download_document("p", "r", "a1", "docx", request, None, None)
        assert response.status_code == 499
    else:
        with pytest.raises(ProductError) as timeout:
            await api.download_document("p", "r", "a1", "docx", request, None, None)
        assert timeout.value.code == "output_format_unavailable"
    assert cancelled.is_set()
    await asyncio.wait_for(limiter.acquire(), 0.1)
    limiter.release()


@pytest.mark.asyncio
async def test_docx_capacity_wait_is_bounded_and_cancelled_owner_releases_slot(monkeypatch):
    from backend import product_exports as exports
    from backend.config import Settings
    from backend.product import ProductError

    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    monkeypatch.setattr(exports, "DOCX_QUEUE_TIMEOUT_SECONDS", 0.02, raising=False)
    started = asyncio.Event()
    stopped = asyncio.Event()

    class Process:
        returncode = None

        async def wait(self):
            started.set()
            await stopped.wait()
            return self.returncode

        def kill(self):
            self.returncode = -9
            stopped.set()

    spawn = AsyncMock(return_value=Process())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    limiter = asyncio.Semaphore(1)
    owner = asyncio.create_task(exports.generate_docx(b"source", "title", Settings(), limiter))
    try:
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(ProductError) as busy:
            await exports.generate_docx(b"source", "title", Settings(), limiter)
        assert busy.value.code == "output_format_unavailable"
        assert spawn.await_count == 1
    finally:
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
    assert stopped.is_set()
    await asyncio.wait_for(limiter.acquire(), 0.1)
    limiter.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_request", [True, False])
async def test_docx_real_child_is_reaped_and_workspace_removed(monkeypatch, cancel_request):
    from backend import product_exports as exports
    from backend.config import Settings
    from backend.product import ProductError

    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    original_spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    children, workspaces = [], []

    async def spawn(*args, **kwargs):
        workspaces.append(kwargs["cwd"])
        child = await original_spawn(sys.executable, "-I", "-c", "import signal; signal.pause()", **kwargs)
        children.append(child)
        started.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    limiter = asyncio.Semaphore(1)
    task = asyncio.create_task(exports.generate_docx(
        b"source", "title", Settings(product_docx_timeout_seconds=0.1), limiter,
    ))
    await asyncio.wait_for(started.wait(), 1)
    if cancel_request:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel_request else ProductError):
        await task
    assert children[0].returncode is not None
    assert not workspaces[0].exists()
    await asyncio.wait_for(limiter.acquire(), 0.1)
    limiter.release()


@pytest.mark.asyncio
async def test_cancelled_docx_waiter_does_not_leak_or_overrelease_capacity(monkeypatch):
    from backend import product_exports as exports
    from backend.config import Settings

    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    limiter = asyncio.Semaphore(0)
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    waiter = asyncio.create_task(exports.generate_docx(b"source", "title", Settings(), limiter))
    # call_soon runs after the queued task has reached its acquisition await.
    asyncio.get_running_loop().call_soon(waiter.cancel)
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert limiter.locked()
    assert spawn.await_count == 0
    limiter.release()
    await asyncio.wait_for(limiter.acquire(), 0.1)
    assert limiter.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["spawn", "exit", "timeout", "receipt", "wait"])
async def test_docx_slot_is_released_on_every_failure(monkeypatch, failure):
    from backend import product_exports as exports
    from backend.config import Settings
    from backend.product import ProductError

    monkeypatch.setattr(exports, "docx_available", lambda settings: True)
    stopped = asyncio.Event()

    class Process:
        returncode = None if failure in {"timeout", "wait"} else 1 if failure == "exit" else 0

        async def wait(self):
            if failure == "wait" and self.returncode is None:
                raise OSError("wait failed")
            if self.returncode is None:
                await stopped.wait()
            return self.returncode

        def kill(self):
            self.returncode = -9
            stopped.set()

    spawn = AsyncMock(side_effect=OSError("failed")) if failure == "spawn" else AsyncMock(return_value=Process())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    limiter = asyncio.Semaphore(1)
    settings = Settings(product_docx_timeout_seconds=0.01)
    with pytest.raises(OSError if failure == "wait" else ProductError):
        await exports.generate_docx(b"source", "title", settings, limiter)
    await asyncio.wait_for(limiter.acquire(), 0.1)
    limiter.release()
    if failure == "timeout":
        assert stopped.is_set()


def test_new_decision_owner_project_cannot_create_csv_skill(tmp_path, claude):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        project, _, run = started_project(client, claude)
        document = run["artifacts"][-1]
        url = f"projects/{project}/runs/{run['id']}/artifacts/{document['id']}"
        assert post(client, url + "/approve", {"artifactId": document["id"], "version": 1}).status_code == 200
        async def opt_in():
            async with app.state.database.session() as session:
                saved = await session.get(Project, project)
                saved.product = {**saved.product, "workflow": "facilitated"}
                await session.commit()
        client.portal.call(opt_in)
        response = post(client, url + "/skill", {"requiredColumns": ["city"], "uniqueColumns": []})
        assert response.status_code == 409 and response.json()["code"] == "skill_not_available"
