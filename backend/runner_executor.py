"""Исполнение запроса диалога в runner-контейнере (Settings.executor == "runner").

Запрос ставится командой в транспорт, события events.v0 из транспорта переносятся
в историю backend (те же события, что видит браузер в режиме cli). Этот модуль —
доверенный адаптер хранения: читает байты артефакта из контейнера, сверяет sha256
и размер, сохраняет снимок и только после этого вызывает confirm_saved.

Вопрос агента (facilitator.question) завершает текущий запрос текстом вопроса;
следующее сообщение пользователя в диалоге уходит runner ответом на него.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import sqlite3
import time
import zipfile
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from backend.ai_access import AdmissionResult, AdmissionState
from backend.artifact_confirmations import reconcile_artifact_confirmations
from backend.containers import ContainerError, ContainerManager
from backend.harness_estimate import catch_up
from backend.materials import conversation_materials, materials_note
from backend.models import (
    Artifact,
    ArtifactExport,
    Event,
    ProductRun,
    Project,
    ProjectRun,
)
from backend.product import parse_cli_question
from backend.product_facilitation import (
    FACILITATION_STAGE,
    parse_plan_frame,
    plan_snapshot,
)
from backend.product_research import prepare_app_research
from backend.product_team import observe_runtime_event
from backend.product_workflow import (
    AnalysisFailure,
    ComparisonFailure,
    ComparisonOutput,
    comparison_failure_message,
    analysis_instruction,
    committed_preparation,
    complete_workflow_phase,
    lock_workflow_finalization,
    phase_instruction,
    planning_instruction,
    save_analysis,
    split_analysis,
    workflow_runtime_context,
)
from backend.projects import open_questions, previous_stage_answers, question_key
from backend.public_events import (
    PUBLIC_AGENT_ROLES,
    message_created_event,
    question_asked_event,
)
from backend.repository import (
    RunAcceptance,
    TERMINAL_RUN_STATUSES,
    append_event,
    finalize_run,
    stage_runner_artifact,
)
from backend.runner_transport import RunnerTransport, TransportError
from backend.storage import StorageError, store_file, text_preview
from backend.workflow_review_runtime import (
    accept_options,
    accept_runner_review,
    contribution_instruction,
    prepare_team,
    runner_review_snapshot,
    runner_team_observation,
    runtime_agent_refs,
)

logger = logging.getLogger(__name__)
POLL_SECONDS = 0.25


class RunnerRunError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class RunnerContributions:
    """Private evidence fold: never trust a frame without its pinned call lifecycle."""

    def __init__(self, names: set[str]):
        self.names = names
        self.runtime: str | None = None
        self.available: set[str] = set()
        self.calls: dict[str, tuple[str, str]] = {}
        self.returned: dict[str, str] = {}

    def observe(self, payload: dict[str, Any]) -> None:
        kind = payload["kind"]
        if kind == "inventory":
            if self.runtime != payload["runtimeId"]:
                self.calls.clear()
                self.returned.clear()
            self.runtime = payload["runtimeId"]
            self.available = self.names.intersection(payload["agents"])
            return
        call, name = payload["callId"], payload["agentName"]
        if payload["runtimeId"] != self.runtime or name not in self.available:
            return
        previous = self.calls.get(call)
        if kind == "sent" and previous is None and len(self.calls) < 256:
            self.calls[call] = (name, "sent")
        elif kind == "started" and previous == (name, "sent"):
            self.calls[call] = (name, "started")
        elif kind in {"returned", "failed"} and previous == (name, "started"):
            self.calls[call] = (name, kind)

    def contribute(self, payload: dict[str, Any]) -> None:
        call, name = payload["callId"], payload["agentName"]
        if (payload["runtimeId"] != self.runtime or name not in self.available
                or self.calls.get(call) != (name, "returned") or call in self.returned):
            return
        self.returned[call] = "CORETEAMS_CONTRIBUTION " + json.dumps(
            payload["contribution"], ensure_ascii=False,
        )


def session_marker(project: str) -> str:
    """Постоянный идентификатор контекста: сессию SDK держит сам runner на томе проекта."""
    return f"runner-{project}"


def question_text(payload: dict[str, Any]) -> str:
    lines = ["Агенту нужен ответ, чтобы продолжить:"]
    for question in payload["questions"]:
        header = f"{question['header']}: " if question.get("header") else ""
        lines.append(f"\n{header}{question['text']}")
        for option in question["options"]:
            description = f" — {option['description']}" if option.get("description") else ""
            lines.append(f"- {option['label']}{description}")
    lines.append("\nОтветьте следующим сообщением.")
    return "\n".join(lines)


async def run_via_runner(
    app_state: Any,
    acceptance: RunAcceptance,
    content: str,
    deliver_event: Callable[[Event], Awaitable[None]],
    *, admission: AdmissionResult,
) -> None:
    if admission.state != AdmissionState.ADMITTED or admission.run_id != acceptance.run_id:
        raise RunnerRunError("ai_policy_unavailable")
    manager: ContainerManager = app_state.runner_manager
    transport: RunnerTransport = app_state.runner_transport
    database = app_state.database
    run_id = acceptance.run_id
    project = manager.project_id(acceptance.conversation_id)

    parts: list[str] = []
    usage: dict[str, Any] = {}
    run_status, error_code = "failed", None
    transport_run: str | None = None
    output_spec: dict[str, str] | None = None
    saved_artifacts: dict[str, tuple[int, str, int, str]] = {}
    keep_transport_run = False
    terminal_error: BaseException | None = None
    preparation_stages: list[dict[str, str]] | None = None
    workflow_input = None
    runtime_phase: str | None = None
    workflow_output: str | None = None
    comparison_output = ComparisonOutput()
    comparison_diagnostic: str | None = None
    comparison_result_required = False
    comparison_result_seen = False
    comparison_final: str | None = None
    workflow_public_events: list[Event] = []
    trusted_agent_refs: list[dict[str, Any]] = []
    contributions = RunnerContributions(set())
    review_evidence: tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None = None

    async def publish(event_data: dict[str, Any]) -> Event:
        async with database.session() as session:
            stored = await append_event(session, run_id, event_data)
        await deliver_event(stored)
        return stored

    async def save_artifact(payload: dict[str, Any]) -> None:
        try:
            data = await manager.read_file(
                project, payload["path"], max_bytes=app_state.settings.artifact_max_storage_bytes,
            )
        except ContainerError as error:
            raise RunnerRunError("container_read") from error
        actual_size = len(data)
        actual_sha256 = hashlib.sha256(data).hexdigest()
        if "size_bytes" in payload and actual_size != payload["size_bytes"]:
            raise RunnerRunError("size")
        if "sha256" in payload and actual_sha256 != payload["sha256"]:
            raise RunnerRunError("hash")
        content, _ = text_preview(data, app_state.settings.artifact_max_download_bytes)
        is_output_export = output_spec is not None and payload["path"] == output_spec["export_path"]
        stored = None
        try:
            stored = await store_file(
                getattr(app_state, "storage", None), run_id, payload["path"], data,
            )
        except StorageError as error:
            # A complete text snapshot can still be durably stored in the database.
            if content is None or "\x00" in content:
                raise RunnerRunError("storage") from error
        if stored is None and (content is None or "\x00" in content):
            raise RunnerRunError("encoding")
        if is_output_export:
            if stored is None:
                raise RunnerRunError("storage")
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    names = set(archive.namelist())
                    if archive.testzip() is not None or not {
                        "[Content_Types].xml", "word/document.xml", "docProps/core.xml"
                    } <= names:
                        raise ValueError
            except (ValueError, zipfile.BadZipFile):
                raise RunnerRunError("output_contract_failed") from None

        try:
            async with database.session() as session:
                staged = await stage_runner_artifact(
                    session,
                    run_id,
                    project_id=project,
                    transport_run_id=transport_run,
                    artifact_id=payload["artifact_id"],
                    path=payload["path"],
                    content=content,
                    source_bytes=data,
                    version_id=payload["commit_sha"],
                    sha256=actual_sha256,
                    max_bytes=app_state.settings.artifact_max_download_bytes,
                    stored=stored,
                )
                await session.commit()
        except Exception as error:
            raise RunnerRunError("database") from error

        saved_artifacts[payload["path"]] = (
            staged.artifact_db_id, actual_sha256, actual_size, payload["commit_sha"],
        )
        if staged.created:
            await deliver_event(staged.event)
        result = await reconcile_artifact_confirmations(
            database, transport, app_state.settings,
        )
        if staged.confirmation_id in result.conflicted_confirmation_ids:
            raise RunnerRunError("transport_conflict")

    async def finalize() -> Event:
        async with database.session() as session:
            locked = await lock_workflow_finalization(session, run_id) if runtime_phase is not None else None
            existing = locked[0] if locked is not None else None
            if existing is not None and existing.status in TERMINAL_RUN_STATUSES:
                finalization = await finalize_run(
                    session, run_id, assistant_content=None, status=existing.status,
                    exit_code=None, session_id=None,
                )
                return finalization.terminal_event
            assistant_content = None if runtime_phase == "options" else "\n\n".join(parts).strip() or None
            final_status, final_error = run_status, error_code
            diagnostic = comparison_diagnostic
            if runtime_phase is not None and run_status == "completed":
                try:
                    if runtime_phase == "options":
                        await accept_options(session, run_id, contributions.returned)
                    await complete_workflow_phase(session, run_id, workflow_output or "")
                    if review_evidence is not None:
                        try:
                            await accept_runner_review(session, run_id, *review_evidence)
                        except (AnalysisFailure, ValueError):
                            # Keep the immutable draft, never turn a failed review into readiness.
                            await session.rollback()
                            locked = await lock_workflow_finalization(session, run_id)
                            if locked is not None and locked[0].status in TERMINAL_RUN_STATUSES:
                                finalization = await finalize_run(session, run_id, assistant_content=None,
                                    status=locked[0].status, exit_code=None, session_id=None)
                                return finalization.terminal_event
                            await complete_workflow_phase(session, run_id, workflow_output or '')
                except AnalysisFailure as error:
                    await session.rollback()
                    final_status, final_error = "failed", "workflow_phase_invalid"
                    if runtime_phase == "options":
                        diagnostic = comparison_failure_message(error, attempt_id=run_id, logger=logger)
                else:
                    if runtime_phase == "result" and workflow_output:
                        workflow_public_events.append(await append_event(
                            session, run_id, message_created_event(workflow_output), commit=False,
                        ))
                        assistant_content = workflow_output
            finalization = await finalize_run(
                session, run_id,
                assistant_content=assistant_content,
                status=final_status,
                exit_code=None,
                session_id=session_marker(project) if final_status == "completed" else None,
                duration_ms=usage.get("duration_ms"),
                cost_usd=usage.get("cost_usd"),
                turns=usage.get("num_turns"),
                error_code=final_error,
                diagnostic=diagnostic,
                commit=runtime_phase is None,
            )
            if finalization.diagnostic_event is not None:
                workflow_public_events.append(finalization.diagnostic_event)
            if runtime_phase is not None:
                if final_status == "completed" and finalization.status != "completed":
                    final_status, final_error = finalization.status, finalization.terminal_event.payload.get("error_code")
                    await session.rollback()
                    workflow_public_events.clear()
                    finalization = await finalize_run(
                        session, run_id, assistant_content=None, status=final_status,
                        exit_code=None, session_id=session_marker(project) if final_status == "completed" else None,
                        duration_ms=usage.get("duration_ms"), cost_usd=usage.get("cost_usd"),
                        turns=usage.get("num_turns"), error_code=final_error, commit=False,
                    )
                await session.commit()
        # Diagnostic delivery can lag terminal; admin detail also catches up receipts.
        try:
            snapshots = await asyncio.to_thread(transport.diagnostic_snapshots, run_id)
            await catch_up(database, run_id, snapshots)
        except (DBAPIError, sqlite3.Error, ValueError):
            # The durable receipt remains recoverable by detail; diagnostics cannot undo completion.
            logger.warning("Harness diagnostic projection pending", extra={"run_id": run_id})
        return finalization.terminal_event

    try:
        if (acceptance.context_mode == "resume"
                and acceptance.resume_session_id != session_marker(project)):
            # Диалог начат в режиме cli: его контекст — сессия Claude CLI, которой у runner нет.
            raise RunnerRunError("claude_session_unavailable")
        if acceptance.context_mode == "reset":
            await manager.discard(project, reason="context_reset")

        async with database.session() as session:
            product = await session.scalar(
                select(ProductRun)
                .join(ProjectRun, ProjectRun.product_run_id == ProductRun.id)
                .where(ProjectRun.run_id == run_id)
            )
            runtime_context = await workflow_runtime_context(session, run_id)
            if runtime_context is not None:
                runtime_phase, runtime_snapshot = runtime_context
                if runtime_phase == "result" and (not runtime_snapshot.get("selection") or not runtime_snapshot.get("clarifications")):
                    raise AnalysisFailure("Result requires an explicit confirmed decision")
                content = phase_instruction(runtime_phase, runtime_snapshot)
                definitions = await prepare_team(session, run_id, runtime_phase)
                trusted_agent_refs = await runtime_agent_refs(session, run_id, set(definitions))
                contributions = RunnerContributions({ref["runtimeName"] for ref in trusted_agent_refs})
                if runtime_phase == "options":
                    content += contribution_instruction()
                await session.commit()
            if product is not None and product.stage_id == FACILITATION_STAGE:
                project_row = await session.get(Project, product.project_id)
                if project_row is not None and (project_row.product or {}).get("workflow") == "facilitated":
                    preparation_stages = project_row.product["stages"]
                    workflow_input = product.workflow_input if project_row.workflow_version == 2 else None
                    if project_row.workflow_version == 2 and workflow_input is None:
                        raise AnalysisFailure("Missing preparation input")
            if product is not None and product.output_format == "docx" and runtime_phase not in {"understand", "options", "additional"}:
                if not app_state.settings.runner_docx_export_enabled:
                    raise RunnerRunError("output_format_unavailable")
                project_row = await session.get(Project, product.project_id)
                stages = ((project_row.product if project_row else None) or {}).get("stages", [])
                final_stage = stages[-1] if stages else None
                if final_stage is not None and (
                    product.parent_run_id is None or product.stage_id == final_stage["id"]
                ):
                    canonical = f"coreteams/{final_stage['id']}.md"
                    output_spec = {
                        "format": "docx",
                        "canonical_path": canonical,
                        "export_path": canonical.removesuffix(".md") + ".docx",
                        "generator": "coreteams-docx-node-v1",
                    }
        await manager.ensure_running(project, run_id=run_id)
        if runtime_phase is not None:
            deadline = time.monotonic() + app_state.settings.runner_connect_timeout_seconds
            while not manager.bridge.is_connected(project):
                if time.monotonic() >= deadline:
                    raise RunnerRunError("runner_preparation_unavailable")
                await asyncio.sleep(POLL_SECONDS)
            if (not manager.bridge.supports(project, "write_business_v1" if runtime_phase == "result" else "read_only_business_v1")
                    or trusted_agent_refs and not manager.bridge.supports(project, "trusted_team_v1")
                    or any("domain" in ref for ref in trusted_agent_refs)
                    and not manager.bridge.supports(project, "trusted_team_domains_v1")):
                raise RunnerRunError("runner_preparation_unavailable")
            if runtime_phase == "result" and product is not None and product.output_format == "docx":
                raise RunnerRunError("output_format_unavailable")
        if preparation_stages is not None:
            deadline = time.monotonic() + app_state.settings.runner_connect_timeout_seconds
            while not manager.bridge.is_connected(project):
                if time.monotonic() >= deadline:
                    raise RunnerRunError("runner_preparation_unavailable")
                await asyncio.sleep(POLL_SECONDS)
            if (not manager.bridge.supports(project, "read_only_preparation_v1")
                    or workflow_input is not None and not manager.bridge.supports(project, "separated_preparation_v1")):
                raise RunnerRunError("runner_preparation_unavailable")
        if product is not None and product.output_format == "docx" and runtime_phase not in {"understand", "options", "additional"}:
            deadline = time.monotonic() + app_state.settings.runner_connect_timeout_seconds
            while not manager.bridge.is_connected(project):
                if time.monotonic() >= deadline:
                    raise RunnerRunError("output_format_unavailable")
                await asyncio.sleep(POLL_SECONDS)
            if not manager.bridge.supports(project, "docx_export_v1"):
                raise RunnerRunError("output_format_unavailable")
        materials = await conversation_materials(database, acceptance.conversation_id, run_id=acceptance.run_id)
        if materials is not None:
            await manager.replace_materials(
                project,
                materials.files,
                wait_seconds=app_state.settings.runner_connect_timeout_seconds,
            )
        active = transport.active_run(project)
        async with database.session() as session:
            link = await session.get(ProjectRun, run_id)
            accepted_answer = link.confirmed_answer if link else None
            previous_answers: dict[str, str] = {}
            classic_project = link is not None and link.product_run_id is None
            agent_led = False
            if preparation_stages is not None and link is not None:
                for evidence in await session.scalars(select(ProjectRun.confirmed_answer).where(
                    ProjectRun.product_run_id == link.product_run_id,
                )):
                    if evidence and evidence.get("accepted"):
                        previous_answers.update({question_key(item["question"]): item["answer"] for item in evidence.get("items", [])})
            if classic_project:
                agent_led = await session.scalar(select(ProjectRun.run_id).where(
                    ProjectRun.project_id == link.project_id, ProjectRun.kind == "facilitate",
                ).limit(1)) is not None
                previous_answers = {
                    key: item["answer"] for key, item in (await previous_stage_answers(session, link)).items()
                }
        if runtime_phase is not None:
            if active is not None:
                raise AnalysisFailure("Workflow phase cannot resume a native fork")
            accepted_answer = None
        if workflow_input is not None:
            # terminal_question_v1 answers are accepted by the API, not sent to an SDK fork.
            if active is not None:
                raise RunnerRunError("runner_question_unavailable")
            if link is not None and link.kind == "answer":
                if not accepted_answer or accepted_answer.get("questionProtocol") != "terminal_question_v1":
                    raise RunnerRunError("runner_question_unavailable")
                if accepted_answer.get("accepted") is not True:
                    raise RunnerRunError("runner_question_unavailable")
            accepted_answer = None
            await prepare_app_research(app_state, run_id)
            async with database.session() as session:
                inputs, _ = await committed_preparation(session, run_id)
            content = analysis_instruction(inputs)
        if workflow_input is None and preparation_stages is not None and link is not None and link.kind == "answer" and (
            accepted_answer is None or not accepted_answer.get("transportRunId")
            or not accepted_answer.get("transportQuestionId")
        ):
            raise RunnerRunError("runner_question_unavailable")
        if accepted_answer is not None and link is not None and link.kind != "answer" and "acceptedPreparation" in accepted_answer:
            accepted_answer = None
        if accepted_answer is not None and accepted_answer.get("source") == "checklist":
            raise RunnerRunError("runner_question_unavailable")
        if accepted_answer is not None and (
            active is None or active["status"] != "waiting_for_input" or not active["question"]
            or accepted_answer["transportRunId"] not in (None, active["run_id"])
            or (accepted_answer.get("transportQuestionId") is not None
                and accepted_answer["transportQuestionId"] != active["question"]["question_id"])
        ):
            raise RunnerRunError("runner_question_unavailable")
        if (active is not None and active["status"] == "waiting_for_input" and active["question"]
                and (link is None or link.kind == "answer")):
            question = active["question"]
            answers = {item["text"]: content for item in question["questions"]}
            if accepted_answer is not None:
                # The product API saved this exact fork before accepting the continuation.
                confirmed = {item["question"]: item["answer"] for item in accepted_answer["items"]}
                if {key[:2000] for key in answers} != set(confirmed):
                    raise RunnerRunError("runner_question_unavailable")
                answers = {key: confirmed[key[:2000]] for key in answers}
            transport_run = active["run_id"]
            after_seq = transport.events(project, transport_run)[-1]["seq"]
            transport.answer(project, transport_run, run_id, question["question_id"], answers, backend_run_id=run_id)
        else:
            if active is not None:
                if active["run_id"] in manager.relaying:
                    raise RunnerRunError("runner_busy")
                # Хозяина у запуска нет (backend перезапускался): закрыть, иначе проект заблокирован.
                transport.abandon(project, active["run_id"], "gateway_restarted")
            transport_run, after_seq = run_id, 0
            comparison_result_required = runtime_phase == "options" and manager.bridge.supports(project, "comparison_result_v1")
            transport.message(
                project, transport_run, run_id, content + materials_note(materials),
                output=output_spec, backend_run_id=run_id,
                tool_policy=("write_business" if runtime_phase == "result" else "read_only_business") if runtime_phase is not None
                    else "analysis_only" if workflow_input is not None else "read_only_preparation" if preparation_stages is not None else None,
                **({"business_output_path": f"coreteams/{runtime_snapshot['stageId']}.md"} if runtime_phase == "result" else {}),
                **({"trusted_agents": trusted_agent_refs} if trusted_agent_refs else {}),
                **({"comparison_result": True} if comparison_result_required else {}),
            )

        # A linked backend attempt can start or continue a single physical runner run.
        # Save its association before relaying questions or artifacts.
        async with database.session() as session:
            await session.execute(update(ProjectRun).where(
                ProjectRun.run_id == run_id,
                ProjectRun.transport_run_id.is_(None),
            ).values(transport_run_id=transport_run))
            await session.commit()

        manager.relaying.add(transport_run)
        done = False
        analysis_phase = workflow_input is not None
        repeated_questions = 0
        pending_messages: list[dict[str, Any]] = []
        while not done:
            for event in transport.events(project, transport_run, after_seq):
                after_seq = event["seq"]
                manager.touch(project)
                kind, payload = event["type"], event["payload"]
                if kind == "team.observed" and runtime_phase is not None and trusted_agent_refs:
                    contributions.observe(payload)
                    async with database.session() as session:
                        await observe_runtime_event(session, run_id, runner_team_observation(payload))
                        await session.commit()
                elif kind == "team.contribution" and runtime_phase == "options" and trusted_agent_refs:
                    contributions.contribute(payload)
                elif kind == "message.created" and runtime_phase is not None and payload.get("role_id") is not None:
                    continue  # older runners must not mix child text with the root terminal frame
                elif kind == "message.created" and payload["text"].strip():
                    parts.append(payload["text"].strip())
                    if runtime_phase == "options":
                        progress = comparison_output.add_message(parts[-1])
                        if progress:
                            await publish(message_created_event(progress))
                        continue
                    role = payload.get("role_id")
                    message = message_created_event(parts[-1], role=role if role in PUBLIC_AGENT_ROLES else "claude")
                    if classic_project or preparation_stages is not None or runtime_phase is not None:
                        pending_messages.append(message)
                    else:
                        await publish(message)
                elif (runtime_phase is None and preparation_stages is None and kind in {"role.started", "role.completed"}
                      and payload.get("role_id") in PUBLIC_AGENT_ROLES):
                    await publish({
                        "type": "agent.progress",
                        "role": payload["role_id"],
                        "state": "working" if kind == "role.started" else "finished",
                        **({"outcome": payload.get("outcome")} if kind == "role.completed" else {}),
                    })
                elif kind == "artifact.created":
                    if runtime_phase is not None and (
                        runtime_phase != "result" or payload["path"] != f"coreteams/{runtime_snapshot['stageId']}.md"
                    ):
                        raise AnalysisFailure("Artifact outside canonical result phase")
                    if preparation_stages is not None:
                        raise RunnerRunError("facilitator_plan_invalid")
                    await save_artifact(payload)
                elif kind == "comparison.result":
                    if runtime_phase == "options" and comparison_result_required:
                        if comparison_result_seen:
                            raise ComparisonFailure("conflicting_finals")
                        comparison_result_seen = True
                        if payload["invalid"]:
                            raise ComparisonFailure("bad_frame")
                        comparison_final = payload["text"]
                elif kind == "usage.reported":
                    usage = payload
                elif kind == "user.answer.accepted" and accepted_answer is not None:
                    if link and (link.product_run_id is None or preparation_stages is not None) and not accepted_answer.get("accepted"):
                        accepted_answer = {**accepted_answer, "accepted": True}
                        async with database.session() as session:
                            await session.execute(update(ProjectRun).where(
                                ProjectRun.run_id == run_id,
                            ).values(confirmed_answer=accepted_answer))
                            await session.commit()
                        previous_answers.update({
                            question_key(item["question"]): item["answer"] for item in accepted_answer["items"]
                        })
                elif kind == "facilitator.question":
                    if runtime_phase is not None:
                        raise AnalysisFailure("Native fork forbidden in workflow phase")
                    if workflow_input is not None:
                        raise AnalysisFailure("Native fork forbidden in terminal question protocol")
                    if preparation_stages is not None:
                        if (len(payload["questions"]) != 1
                                or question_key(payload["questions"][0]["text"]) in previous_answers):
                            raise RunnerRunError("runner_question_unavailable")
                        pending_messages.clear()
                        parts.clear()
                        async with database.session() as session:
                            await session.execute(update(ProjectRun).where(ProjectRun.run_id == run_id).values(
                                confirmed_answer={
                                    **((await session.get(ProjectRun, run_id)).confirmed_answer or {}),
                                    "askedTransportQuestionId": payload["question_id"],
                                },
                            ))
                            await session.commit()
                    if classic_project:
                        # Display the structured question in its form. Model prose can preview later questions.
                        pending_messages.clear()
                        parts.clear()
                        questions = payload["questions"]
                        if len(questions) != 1:
                            raise RunnerRunError("runner_question_unavailable")
                        text_key = question_key(questions[0]["text"])
                        if text_key in previous_answers:
                            repeated_questions += 1
                            if repeated_questions > 3:
                                raise RunnerRunError("runner_question_unavailable")
                            transport.answer(project, transport_run, str(uuid4()), payload["question_id"],
                                             {questions[0]["text"]: previous_answers[text_key]})
                            continue
                        async with database.session() as session:
                            await session.execute(update(ProjectRun).where(
                                ProjectRun.run_id == run_id,
                            ).values(confirmed_answer={
                                **(accepted_answer or {}), "askedTransportQuestionId": payload["question_id"],
                            }))
                            await session.commit()
                    elif preparation_stages is None:
                        text = question_text(payload)
                        parts.append(text)
                        await publish(message_created_event(text))
                    # Для интерфейса проекта: варианты ответа кнопками, а не только текстом.
                    await publish(question_asked_event(payload["questions"]))
                    run_status, keep_transport_run, done = "completed", True, True
                elif kind == "run.completed":
                    if runtime_phase is not None:
                        if runtime_phase == "options" and comparison_result_required and not comparison_result_seen:
                            raise ComparisonFailure("missing_frame")
                        workflow_output = (comparison_output.resolve(comparison_final or "") if runtime_phase == "options"
                                           else "\n".join(parts).strip())
                        if runtime_phase == "result" and "CORETEAMS_" in workflow_output:
                            raise AnalysisFailure("Control frame in result phase")
                        parts.clear()
                        pending_messages.clear()
                        run_status, done = "completed", True
                        break
                    if agent_led and parts and any(
                        question_key(text) not in previous_answers for text in open_questions(parts[-1])
                    ):
                        raise RunnerRunError("runner_question_unavailable")
                    if preparation_stages is not None:
                        if workflow_input is not None and analysis_phase:
                            analysis, remainder = split_analysis("\n".join(parts))
                            if analysis is None or remainder:
                                raise AnalysisFailure("Analysis-only turn returned dependent output")
                            async with database.session() as session:
                                await save_analysis(session, run_id, analysis)
                                await session.commit()
                            async with database.session() as session:
                                inputs, committed = await committed_preparation(session, run_id)
                            if committed is None:
                                raise AnalysisFailure("Committed analysis unavailable")
                            parts.clear()
                            pending_messages.clear()
                            manager.relaying.discard(transport_run)
                            transport_run = str(uuid4())
                            # Only terminal transport runs can be followed by a new message.
                            # No abandon/fake fork is involved in this transition.
                            transport.message(
                                project, transport_run, transport_run, planning_instruction(inputs, committed),
                                backend_run_id=run_id, tool_policy="analysis_only",
                            )
                            async with database.session() as session:
                                current = await session.get(ProjectRun, run_id)
                                current.confirmed_answer = {
                                    **(current.confirmed_answer or {}), "planningTransportRunId": transport_run,
                                }
                                await session.commit()
                            manager.relaying.add(transport_run)
                            after_seq = 0
                            analysis_phase = False
                            break
                        if workflow_input is not None:
                            async with database.session() as session:
                                _, committed = await committed_preparation(session, run_id)
                            if committed is None:
                                raise AnalysisFailure("Analysis is stale")
                            if any("CORETEAMS_ANALYSIS" in part for part in parts):
                                raise AnalysisFailure("Analysis in planning turn")
                            question = parse_cli_question("\n".join(parts))
                            if question is not None:
                                if question_key(question["text"]) in previous_answers:
                                    raise RunnerRunError("runner_question_unavailable")
                                async with database.session() as session:
                                    current = await session.get(ProjectRun, run_id)
                                    current.confirmed_answer = {
                                        **(current.confirmed_answer or {}), "questionProtocol": "terminal_question_v1",
                                        "questionAnalysisId": committed.id,
                                    }
                                    await session.commit()
                                await publish(question_asked_event([question]))
                                parts.clear()
                                run_status, done = "completed", True
                                break
                        prepared = parse_plan_frame("\n".join(parts), preparation_stages)
                        if prepared is None:
                            raise RunnerRunError("facilitator_plan_invalid")
                        async with database.session() as session:
                            current = await session.get(ProjectRun, run_id)
                            current.confirmed_answer = {
                                **(current.confirmed_answer or {}), "facilitatorPlan": plan_snapshot(prepared),
                                **({"planAnalysisId": current.confirmed_answer["analysisId"]} if workflow_input is not None else {}),
                            }
                            await session.commit()
                        await publish(message_created_event(prepared.summary))
                        parts.clear()
                    else:
                        for message in pending_messages:
                            await publish(message)
                    run_status, done = "completed", True
                elif kind == "run.failed":
                    run_status, error_code, done = "failed", f"runner_{payload['code']}", True
                    if workflow_input is not None:
                        async with database.session() as session:
                            current = await session.get(ProjectRun, run_id)
                            current.confirmed_answer = {**(current.confirmed_answer or {}), "analysisFailureCause": error_code}
                            await session.commit()
                        error_code = "preliminary_analysis_failed"
                elif kind == "run.outcome_unknown":
                    run_status, error_code, done = "outcome_unknown", payload["code"], True
                if done:
                    break
            if not done:
                await asyncio.sleep(POLL_SECONDS)
        if (run_status == 'completed' and runtime_phase == 'result'
                and manager.bridge.supports(project, 'independent_review_v1')):
            prepared_review = await runner_review_snapshot(app_state, run_id)
            if prepared_review is not None:
                snapshot, reference, review_run = prepared_review
                manager.relaying.discard(transport_run)
                transport.message(project, review_run, review_run, 'Independent exact-version business review',
                    backend_run_id=run_id, tool_policy='independent_review',
                    trusted_agents=[reference], review_snapshot=snapshot)
                transport_run = review_run
                manager.relaying.add(review_run)
                receipt = None
                after_review = 0
                review_done = False
                try:
                    async with asyncio.timeout(min(app_state.settings.cli_question_timeout_seconds, 200)):
                        while not review_done:
                            for event in transport.events(project, review_run, after_review):
                                after_review = event['seq']
                                if after_review > 512:
                                    raise AnalysisFailure('Review event budget exceeded')
                                if event['type'] == 'team.review':
                                    if receipt is not None:
                                        raise AnalysisFailure('Duplicate review proof')
                                    receipt = event['payload']
                                elif event['type'] in {'run.completed', 'run.failed', 'run.outcome_unknown'}:
                                    review_done = True
                                    if event['type'] == 'run.completed' and receipt is not None:
                                        review_evidence = snapshot, reference, receipt
                                    break
                            if not review_done:
                                await asyncio.sleep(POLL_SECONDS)
                except (TimeoutError, AnalysisFailure):
                    # The writer succeeded. Review failure leaves a downloadable unapproved draft.
                    transport.abandon(project, review_run, 'independent_review_failed')
        if run_status == "completed" and output_spec is not None and not keep_transport_run:
            canonical = saved_artifacts.get(output_spec["canonical_path"])
            exported = saved_artifacts.get(output_spec["export_path"])
            if canonical is None or exported is None or canonical[3] != exported[3]:
                raise RunnerRunError("output_contract_failed")
            storage = getattr(app_state, "storage", None)
            if storage is None:
                raise RunnerRunError("storage")
            async with database.session() as session:
                exported_artifact = await session.get(Artifact, exported[0])
                export_key = exported_artifact.storage_key if exported_artifact is not None else None
            if not export_key:
                raise RunnerRunError("storage")
            try:
                stored_export = await storage.get_bounded(
                    export_key, app_state.settings.runner_docx_max_output_bytes
                )
            except StorageError as error:
                raise RunnerRunError("storage") from error
            if (
                len(stored_export) != exported[2]
                or hashlib.sha256(stored_export).hexdigest() != exported[1]
            ):
                raise RunnerRunError("output_contract_failed")
            async with database.session() as session:
                product = await session.scalar(
                    select(ProductRun)
                    .join(ProjectRun, ProjectRun.product_run_id == ProductRun.id)
                    .where(ProjectRun.run_id == run_id)
                )
                if product is None:
                    raise RunnerRunError("output_contract_failed")
                relation = ArtifactExport(
                    source_artifact_id=canonical[0],
                    export_artifact_id=exported[0],
                    product_run_id=product.id,
                    commit_sha=canonical[3],
                    generator=output_spec["generator"],
                    source_sha256=canonical[1],
                    requested_format="docx",
                    detected_format="docx",
                    status="ready",
                    filename=output_spec["export_path"].rsplit("/", 1)[-1],
                    content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    sha256=exported[1],
                    size_bytes=exported[2],
                )
                session.add(relation)
                await session.commit()
    except AnalysisFailure as error:
        run_status, error_code = "failed", "workflow_phase_invalid" if runtime_phase is not None else "preliminary_analysis_failed"
        if runtime_phase == "options":
            comparison_diagnostic = comparison_failure_message(error, attempt_id=run_id, logger=logger)
    except (RunnerRunError, ContainerError) as error:
        run_status, error_code = "failed", str(error)
    except TransportError as error:
        logger.warning("Runner transport rejected run %s: %s", run_id, error)
        run_status, error_code = "failed", f"runner_{error}"
    except asyncio.CancelledError as error:
        run_status, error_code = "outcome_unknown", "heartbeat_lost"
        terminal_error = error
    except Exception:
        logger.exception("Runner request failed for run %s", run_id)
        run_status, error_code = "failed", "claude_request_failed"
    finally:
        if transport_run is not None:
            manager.relaying.discard(transport_run)
            if run_status != "completed" and not keep_transport_run and terminal_error is None:
                try:
                    transport.abandon(project, transport_run, error_code or "gateway_failed")
                except TransportError:
                    pass
        if preparation_stages is not None or runtime_phase is not None:
            parts.clear()
        terminal_event = await asyncio.shield(finalize())

    if terminal_error is not None:
        raise terminal_error
    for event in workflow_public_events:
        await deliver_event(event)
    await deliver_event(terminal_event)
