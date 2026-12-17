"""Exercise the compiled product in Chrome via real HTTP and an isolated CLI double."""

import json
import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest
import uvicorn
from fastapi.staticfiles import StaticFiles

from backend import main
from backend.config import Settings
from backend.db import Database
from backend.product import CLI_QUESTION_MARKER
from backend.tests.test_history_api import FakeProcess, claude_lines, write_tool_events

ROOT = Path(__file__).resolve().parents[2]
ASK = "Площадка уже выбрана и когда она доступна?"
EXECUTION_ASK = "Какой срок согласован для первого шага?"
MATERIAL = b"A synthetic material for the facilitator\n"


class BrowserExecutor:
    def __init__(self) -> None:
        self.transcripts: dict[str, list[str]] = {}

    async def __call__(self, prompt, workspace, session=None, **options):
        del options
        calls = self.transcripts.setdefault(workspace, [])
        calls.append(prompt)
        technical_role = any("Техническая персона" in item for item in calls)
        sufficient = any("Данных достаточно" in item for item in calls)
        stages = ["result"] if technical_role else ["understand", "options", "result"]
        if len(calls) == 1:
            assert session is None
            assert (Path(workspace) / "materials" / "brief.txt").read_bytes() == MATERIAL
            if not sufficient:
                return FakeProcess(claude_lines(f"{CLI_QUESTION_MARKER} " + json.dumps({"question": ASK})))
        elif not (sufficient and len(calls) == 2):
            assert session == "session-1"

        if sufficient and len(calls) == 1:
            return FakeProcess(claude_lines("Завершено без валидного плана"))
        if not sufficient and len(calls) == 3:
            return FakeProcess(claude_lines(f"{CLI_QUESTION_MARKER} " + json.dumps({"question": EXECUTION_ASK})))
        revised_brief = "Уточнённые вводные: встреча в понедельник" in prompt
        if len(calls) == 2 or (sufficient and revised_brief and len(calls) == 3):
            summary = "Согласовать утреннее окно" if "только утром" in prompt else "Уточнить условия выбора площадки"
            if sufficient:
                summary = "Назначить встречу на понедельник" if revised_brief else "Подготовить согласованный план проверки"
            plan = {
                "summary": summary,
                "unknowns": [] if sufficient or "только утром" in prompt else ["Площадка не выбрана"],
                "stages": [{"id": stage, "title": title, "goal": "Проверяемый шаг"} for stage, title in zip(
                    stages, ["Итог"] if technical_role else ["Разбор задачи", "Варианты решения", "Итог"], strict=True,
                )],
            }
            return FakeProcess(claude_lines("CORETEAMS_PLAN " + json.dumps(plan, ensure_ascii=False)))

        revised = "Доработка" in prompt
        lines = claude_lines("Результат сохранён.")
        # Exercise the real CLI parser and public-event projection, not injected API snapshots.
        role_id = "test" if revised else "architect"
        lines[1:1] = [
            json.dumps({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "role-tool", "name": "Task" if revised else "Agent",
                "input": {"subagent_type": role_id, "prompt": "Synthetic scoped check"},
            }]}}),
            json.dumps({"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "role-tool", "content": "Synthetic outcome",
                "is_error": revised,
            }]}}),
        ]
        for stage in reversed(["result"] if revised else stages):
            heading = "Вторая версия" if revised else "Итоговая проверка"
            lines[1:1] = write_tool_events(f"coreteams/{stage}.md", f"# {heading}\n\nУсловия и следующий шаг.\n")
        return FakeProcess(lines)


class VersionedBrowserExecutor:
    """Synthetic provider only; the browser exercises real routing and persistence."""

    def __init__(self) -> None:
        self.phases: dict[str, list[str]] = {}

    async def __call__(self, prompt, workspace, session=None, **options):
        del session
        source = Path(workspace) / "source.md"
        if Path(workspace).name.startswith("coreteams-review-"):
            assert source.is_file() and "Обоснование варианта Б" in source.read_text(encoding="utf-8")
            # No observed reviewer contribution: the browser must see a draft.
            return FakeProcess(claude_lines("Проверка не подтверждена."))
        phases = self.phases.setdefault(workspace, [])
        if "CORETEAMS_ANALYSIS" in prompt and "Выведи ровно одну строку и заверши ход" in prompt:
            phases.append("analysis")
            value = {
                "state": "partial", "findings": ["Первичный разбор: обязательна выгрузка отчётов"],
                "approaches": ["Сравнить поставщиков по стоимости и выгрузке"],
                "assumptions": [], "unknowns": [], "sourceIds": [], "externalClaims": [],
            }
            return FakeProcess(claude_lines("CORETEAMS_ANALYSIS " + json.dumps(value, ensure_ascii=False)))
        phase = options.get("workflow_phase")
        if phase is None:
            phases.append("planning")
            if "Около 1000 операций в месяц" not in prompt:
                value = {"question": "Какой месячный объём операций?"}
                return FakeProcess(claude_lines(CLI_QUESTION_MARKER + " " + json.dumps(value, ensure_ascii=False)))
            value = {
                "summary": "Сравнить месячные затраты и доступность выгрузки", "unknowns": [],
                "stages": [{"id": key, "purpose": key, "title": title, "goal": goal} for key, title, goal in (
                    ("understand", "Разбор задачи", "Подтвердить критерии"),
                    ("options", "Варианты решения", "Сравнить поставщиков"),
                    ("result", "Итог", "Оформить выбранный вариант"),
                )],
            }
            return FakeProcess(claude_lines("CORETEAMS_PLAN " + json.dumps(value, ensure_ascii=False)))
        phases.append(phase)
        if phase == "understand":
            value = {"findings": ["При 1000 операциях нужно сохранить выгрузку"],
                     "assumptions": [], "unknowns": [], "sourceIds": []}
            frame = "CORETEAMS_UNDERSTANDING "
        elif phase == "options":
            value = {
                "criteria": ["Цена", "Выгрузка отчётов"], "recommendedOptionId": "A", "sourceIds": [],
                "options": [{"id": key, "title": title, "summary": summary, "eligible": True,
                             "reason": "Поддерживается выгрузка", "tradeoffs": []} for key, title, summary in (
                    ("A", "Вариант А", "Меньшая стоимость"),
                    ("B", "Вариант Б", "Исходный формат выгрузки"),
                )],
            }
            frame = "CORETEAMS_COMPARISON "
        else:
            assert phase == "result" and phases[-2] == "options", phases
            assert '"optionId": "B"' in prompt
            assert "Сохранить выгрузку отчётов в исходном формате" in prompt
            document = (
                "# Обоснование варианта Б\n\nВыбран вариант Б с выгрузкой отчётов в исходном формате.\n\n"
                "| Условие | Значение |\n| --- | --- |\n| Объём | 1000 операций в месяц |\n"
            )
            lines = claude_lines("Документ сохранён.")
            lines[1:1] = write_tool_events("coreteams/result.md", document)
            return FakeProcess(lines)
        return FakeProcess(claude_lines(frame + json.dumps(value, ensure_ascii=False)))


def start_browser_server(application):
    listener = socket.create_server(("127.0.0.1", 0))
    ready = threading.Event()

    class TestServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    server = TestServer(uvicorn.Config(application, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    return server, thread, listener, ready


@pytest.mark.skipif(os.environ.get("RUN_LIVE_PERSONAS") != "1", reason="set RUN_LIVE_PERSONAS=1 for local Chrome")
@pytest.mark.parametrize("versioned", [False, True], ids=["legacy", "workflow_v2"])
def test_live_web_personas(tmp_path, monkeypatch, versioned):
    product_dist = Path(os.environ.get("PERSONAS_PRODUCT_DIST", ROOT / "web-product/dist")).resolve()
    classic_dist = Path(os.environ.get("PERSONAS_CLASSIC_DIST", ROOT / "frontend/dist")).resolve()
    for dist in (product_dist, classic_dist):
        assert (dist / "index.html").is_file(), f"Build the interface first: {dist}"

    fake = VersionedBrowserExecutor() if versioned else BrowserExecutor()
    script = "workflow-browser.cjs" if versioned else "personas-browser.cjs"
    monkeypatch.setattr(main, "start_claude", fake)
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'db' / 'history.db'}")
    node = Path(os.environ.get("PERSONAS_NODE", "/opt/coreteams-docx/node"))
    settings = Settings(
        _env_file=None,
        executor="cli",
        ai_model_routing_enabled=False,
        s3_endpoint_url=None,
        auth_cookie_secure=False,
        workspace_root=tmp_path / "workspaces",
        product_docx_node=node,
        product_docx_cli=ROOT / "runner/document-tools/docx/src/cli.mjs",
    )
    app = main.create_app(database, settings)
    app.mount("/product", StaticFiles(directory=product_dist, html=True))
    app.mount("/", StaticFiles(directory=classic_dist, html=True))
    server, thread, listener, ready = start_browser_server(app)
    try:
        assert ready.wait(10) and server.started, "Local product did not start"
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        completed = subprocess.run(
            [os.environ.get("PERSONAS_NODE", "node"), str(ROOT / "web-product/test" / script), base_url],
            capture_output=True, text=True, timeout=150, check=False,
        )
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}"
        if isinstance(fake, VersionedBrowserExecutor):
            assert len(fake.phases) == 2
            assert all(phases == ["analysis", "planning", "analysis", "planning", "understand", "options", "result"]
                       for phases in fake.phases.values())
        else:
            assert len(fake.transcripts) == 3
            assert sorted(map(len, fake.transcripts.values())) == [4, 4, 5]
        print(completed.stdout, end="")
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive()
