"""Проекты CoreTeams: подготовка задачи, этапы и версии результатов.

Состояние этапа не хранится отдельно, а выводится из его последнего запуска:
идёт запуск → working, запуск закончился вопросом агента → waiting, завершился → review,
упал → failed, запусков ещё нет → idle. Так статус переживает перезапуск backend.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import re
import time
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.models import Conversation, Event, Message, Project, ProjectFile, ProjectRun, Run
from backend.public_events import PUBLIC_AGENT_ROLES, project_public_event_data
from backend.repository import ACTIVE_RUN_STATUSES
from backend.scenarios import (
    EXAMPLE_PROJECT,
    NEXT_STAGE_QUESTION_PREFIX,
    OPEN_QUESTION_PREFIX,
    QUESTION_CHECKLIST_INSTRUCTION,
    PromptInput,
    build_facilitator_prompt,
    build_stage_prompt,
    catalog,
    scenario_of,
    stages_for,
    team_for,
)


RUN_KINDS = ("stage", "revision", "answer", "facilitate")


class ProjectRunError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class StageRun:
    link: ProjectRun
    run: Run
    content: str | None
    question: list[dict[str, Any]] | None
    activity: tuple[dict[str, Any], ...] = ()
    queued_questions: tuple[str, ...] = ()
    checklist_question: bool = False
    cli_question_id: str | None = None


@dataclass(frozen=True)
class PreparedRun:
    conversation_id: str
    content: str
    context_mode: str
    stage: int
    display_text: str | None = None
    confirmed_answer: dict[str, Any] | None = None


async def create_project(session: AsyncSession, owner_id: str, *, example: bool) -> Project:
    data = EXAMPLE_PROJECT if example else {}
    name = data.get("name", "")
    conversation = Conversation(owner_id=owner_id, title=name or "Новый проект")
    session.add(conversation)
    await session.flush()
    project = Project(
        owner_id=owner_id,
        conversation_id=conversation.id,
        example=example,
        scenario=data.get("scenario", "other"),
        name=name,
        problem=data.get("problem", ""),
        context=data.get("context", ""),
    )
    session.add(project)
    await session.commit()
    return project


async def owned_project(session: AsyncSession, project_id: str, owner_id: str) -> Project | None:
    return await session.scalar(
        select(Project)
        .where(
            Project.id == project_id,
            Project.owner_id == owner_id,
            Project.deleted.is_(False),
            Project.client_project_id.is_(None),
        )
        # Содержимое файлов не нужно для представления проекта.
        .options(selectinload(Project.files).load_only(
            ProjectFile.id, ProjectFile.name, ProjectFile.size_bytes, ProjectFile.created_at,
        ))
        .execution_options(populate_existing=True)
    )


async def list_projects(session: AsyncSession, owner_id: str) -> list[Project]:
    result = await session.scalars(
        select(Project)
        # Проекты рабочего пространства (контракт V2) живут в своём интерфейсе.
        .where(
            Project.owner_id == owner_id,
            Project.deleted.is_(False),
            Project.client_project_id.is_(None),
        )
        .order_by(Project.updated_at.desc())
    )
    return list(result)


async def stage_runs(session: AsyncSession, project: Project) -> list[StageRun]:
    rows = (
        await session.execute(
            select(ProjectRun, Run)
            .join(Run, Run.id == ProjectRun.run_id)
            .where(ProjectRun.project_id == project.id)
            .order_by(ProjectRun.created_at.asc())
        )
    ).all()
    run_ids = [run.id for _, run in rows]
    # Документ этапа — последнее сообщение запуска: до него Claude пишет промежуточные реплики.
    contents: dict[str, str] = {}
    questions: dict[str, list[dict[str, Any]]] = {}
    cli_question_ids: dict[str, str] = {}
    cli_evidence = {run.id: link.confirmed_answer for link, run in rows
                    if (link.confirmed_answer or {}).get("cliSameRun")}
    activity: dict[str, list[dict[str, Any]]] = {}
    if run_ids:
        for event in await session.scalars(
            select(Event)
            .where(Event.run_id.in_(run_ids), Event.type.in_({"message.created", "question.asked", "agent.progress"}))
            .order_by(Event.run_id, Event.seq)
        ):
            projected = project_public_event_data({**event.payload, "type": event.type})
            if event.type == "question.asked" and "questions" in projected:
                questions[event.run_id] = projected["questions"]
                if event.run_id in cli_evidence:
                    question_id = cli_question_id(event)
                    cli_question_ids[event.run_id] = question_id
                    response = (cli_evidence[event.run_id].get("cliAnswers") or {}).get(question_id)
                    if response:
                        history = activity.setdefault(event.run_id, [])
                        history.append({"seq": f"{event.seq}:question", "role": "facilitator",
                                        "text": response["question"]})
                        history.append({"seq": f"{event.seq}:answer", "role": "user",
                                        "text": response["answer"]})
                        questions.pop(event.run_id)
                        cli_question_ids.pop(event.run_id)
            elif event.type == "message.created" and projected.get("content", "").strip():
                text = projected["content"].strip()
                role = projected.get("role")
                if role not in PUBLIC_AGENT_ROLES:
                    contents[event.run_id] = text
                activity.setdefault(event.run_id, []).append({"seq": event.seq, "role": role if role in PUBLIC_AGENT_ROLES else "facilitator", "text": text})
            elif projected["type"] == "agent.progress":
                activity.setdefault(event.run_id, []).append({"seq": event.seq, "role": projected["role"], "state": projected["state"]})
        # Запуски без событий сообщений (старый формат) — по итоговому ответу ассистента.
        missing = [run_id for run_id in run_ids if run_id not in contents]
        if missing:
            contents.update(
                (
                    await session.execute(
                        select(Message.run_id, Message.content).where(
                            Message.run_id.in_(missing), Message.role == "assistant"
                        )
                    )
                ).all()
            )
    agent_led = any(link.kind == "facilitate" for link, _ in rows)
    pending: dict[int, dict[str, str]] = {}
    answered: dict[int, set[str]] = {}
    result = []
    for link, run in rows:
        content = contents.get(run.id)
        question = questions.get(run.id)
        active_cli_question = cli_question_ids.get(run.id) if run.status in ACTIVE_RUN_STATUSES else None
        if run.id in cli_evidence and not active_cli_question:
            question = None
        queued: tuple[str, ...] = ()
        checklist_question = False
        if agent_led:
            queue = pending.setdefault(link.stage, {})
            resolved = answered.setdefault(link.stage, set())
            for item in accepted_items(link, run):
                key = question_key(item["question"])
                resolved.add(key)
                queue.pop(key, None)
            if run.status == "completed" or run.error_code == "runner_question_unavailable":
                if question is None:
                    for text in open_questions(content or ""):
                        key = question_key(text)
                        if key not in resolved:
                            queue.setdefault(key, text)
                    if queue:
                        checklist_question = True
                        question = [
                            {"text": text, "header": None, "multi_select": False, "options": []}
                            for text in list(queue.values())[:1]
                        ]
            queued = tuple(queue.values())
        result.append(StageRun(link, run, content, question, tuple(activity.get(run.id, ())), queued,
                               checklist_question, active_cli_question))
    return result


def accepted_items(link: ProjectRun, run: Run) -> list[dict[str, str]]:
    evidence = link.confirmed_answer or {}
    if evidence.get("cliSameRun"):
        return list((evidence.get("cliAnswers") or {}).values())
    if evidence.get("accepted") or (run.status == "completed" and "accepted" not in evidence):
        return evidence.get("items", [])
    return []


async def previous_stage_answers(session: AsyncSession, link: ProjectRun) -> dict[str, dict[str, str]]:
    rows = (await session.execute(
        select(ProjectRun, Run).join(Run, Run.id == ProjectRun.run_id)
        .where(ProjectRun.project_id == link.project_id, ProjectRun.stage == link.stage,
               ProjectRun.run_id != link.run_id)
        .order_by(ProjectRun.created_at, ProjectRun.run_id)
    )).all()
    return {question_key(item["question"]): item for prior, run in rows for item in accepted_items(prior, run)}


def question_key(text: str) -> str:
    return " ".join(text.strip().rstrip("?.! ").casefold().split())


def open_questions(content: str) -> list[str]:
    questions = [line.strip().removeprefix(OPEN_QUESTION_PREFIX).strip()[:2000]
                 for line in content.splitlines() if line.strip().startswith(OPEN_QUESTION_PREFIX)]
    if any(questions):
        return [question for question in questions if question]
    # Старые результаты уже могли назвать пробелы в отдельном разделе.
    # При доработке возвращаем их пользователю для решения.
    section = re.split(r"^#{2,6} +Что оста[её]тся гипотезой[ \t]*$", content, maxsplit=1, flags=re.I | re.M)
    if len(section) == 1:
        return []
    body = re.split(r"^#{1,6} +|^" + re.escape(NEXT_STAGE_QUESTION_PREFIX), section[1], maxsplit=1, flags=re.M)[0]
    text = " ".join(line.strip() for line in body.splitlines() if line.strip())
    if not text or text.rstrip(".").casefold() in {"нет", "нет открытых вопросов", "нет открытых гипотез", "—"}:
        return []
    return [f"Команда отметила: {text[:1750]} Какие из этих данных или решений вы можете подтвердить? "
            "По каждому оставшемуся пункту укажите, как его проверить или какой вариант принять для пилота."]


def stage_results(runs: list[StageRun], stage: int) -> list[StageRun]:
    """Версии результата этапа: завершённые запуски с текстом, кроме тех, что закончились вопросом."""
    return [
        item for item in runs
        if item.link.stage == stage
        and item.run.status == "completed"
        and (item.question is None or item.link.accepted)
        and item.content
    ]


def split_stage_result(content: str) -> tuple[str, str | None]:
    document, _, last_line = content.rstrip().rpartition("\n")
    question = last_line.strip().removeprefix(NEXT_STAGE_QUESTION_PREFIX).strip()
    if document.strip() and last_line.strip().startswith(NEXT_STAGE_QUESTION_PREFIX) and question:
        return document.rstrip(), question[:500]
    return content, None


def transition_question(result: StageRun) -> str:
    _, question = split_stage_result(result.content or "")
    if question:
        return question
    if result.link.stage == 0:
        return "Какой вывод из разбора стоит взять за основу следующего этапа и что важно учесть в плане?"
    return "Какой пункт плана нужно проверить первым и по какому признаку вы оцените результат?"


def stage_chat(runs: list[StageRun], active: StageRun | None) -> list[dict[str, Any]]:
    messages = []
    for item in runs:
        def append(key: str, **fields: Any) -> None:
            messages.append({"id": f"{item.run.id}:{key}", "stage": item.link.stage, **fields})

        if item.link.display_text:
            append("input", role="user", text=item.link.display_text)
        for event in item.activity:
            if item is active and item.run.status in ACTIVE_RUN_STATUSES and isinstance(event["seq"], int):
                continue  # Активные сообщения клиент получает из replay WebSocket.
            if item.question and isinstance(event["seq"], int) and "text" in event:
                continue  # Structured question turns display only the question and its response.
            if event.get("role") == "facilitator" and event.get("text") == item.content:
                if item.checklist_question or not item.question or all(question["text"] in item.content for question in item.question):
                    continue  # Документ и вопрос имеют отдельное представление.
            append(str(event["seq"]), **{key: value for key, value in event.items() if key != "seq"})
        if item.question and not item.checklist_question and item is not active:
            for index, question in enumerate(item.question):
                append(f"question:{index}", role="facilitator", text=question["text"])
        decision = (item.link.confirmed_answer or {}).get("transition")
        if decision:
            append("transition-question", role="facilitator", text=decision["question"])
            append("transition-answer", role="user", text=decision["answer"])
    return messages


def stage_phase(project: Project, runs: list[StageRun]) -> tuple[str, StageRun | None]:
    if project.status in {"draft", "ready", "done"}:
        return project.status, None
    current = [item for item in runs if item.link.stage == project.stage]
    if not current:
        return "idle", None
    last = current[-1]
    if last.run.status in ACTIVE_RUN_STATUSES:
        return ("waiting" if last.cli_question_id else "working"), last
    if last.run.status == "completed":
        if last.question is not None:
            legacy_agent_question = last.link.transport_run_id is None and any(
                item.link.kind == "facilitate" for item in runs
            )
            if last.checklist_question or len(last.question) != 1 or legacy_agent_question:
                return "failed", last
            return "waiting", last
        return ("review" if last.content else "failed"), last
    return "failed", last


def _cost(runs: list[StageRun]) -> tuple[float, int]:
    cost = sum((item.run.cost_usd or Decimal(0) for item in runs), Decimal(0))
    duration = sum(item.run.duration_ms or 0 for item in runs)
    return float(cost), duration


def project_summary(project: Project, runs: list[StageRun]) -> dict[str, Any]:
    phase, _ = stage_phase(project, runs)
    stage = stages_for(project.scenario)[project.stage]
    return {
        "id": project.id,
        "name": project.name,
        "scenario": project.scenario,
        "example": project.example,
        "status": project.status,
        "phase": phase,
        "stage": project.stage,
        "stage_title": stage.title,
        "setup_step": project.setup_step,
        "updated_at": project.updated_at,
    }


def project_detail(project: Project, runs: list[StageRun]) -> dict[str, Any]:
    phase, last = stage_phase(project, runs)
    cost_usd, duration_ms = _cost(runs)
    facilitator_history = None
    if any(item.link.kind == "facilitate" for item in runs):
        facilitator_history = []
        for item in runs:
            if item.link.stage != 0:
                continue
            if item.link.display_text:
                facilitator_history.append({"role": "user", "text": item.link.display_text})
            if item.question and not item.checklist_question and not (item is last and phase == "waiting"):
                facilitator_history.extend({"role": "facilitator", "text": question["text"]} for question in item.question)
    results = []
    for stage in range(3):
        versions = stage_results(runs, stage)
        results.append([
            {
                "version": index + 1,
                "run_id": item.run.id,
                "content": split_stage_result(item.content or "")[0],
                "accepted": item.link.accepted,
                "created_at": item.run.completed_at or item.link.created_at,
            }
            for index, item in enumerate(versions)
        ])
    gate = None
    if facilitator_history is not None and phase == "review" and project.stage < 2 and last and last.content:
        decision = (last.link.confirmed_answer or {}).get("transition")
        gate = {"run_id": last.run.id, "question": transition_question(last),
                "answered": bool(decision and decision.get("answer"))}
    return {
        **project_summary(project, runs),
        "conversation_id": project.conversation_id,
        "problem": project.problem,
        "context": project.context,
        "answers": project.answers,
        "custom": project.custom,
        "team_feedback": project.team_feedback,
        "notes": project.notes,
        "question_index": project.question_index,
        "feedback": project.feedback,
        "feedback_note": project.feedback_note,
        "team": [role.__dict__ for role in team_for(project.scenario, project.answers)],
        "results": results,
        "files": [
            {"id": item.id, "name": item.name, "size_bytes": item.size_bytes}
            for item in project.files
        ],
        "active_run_id": last.run.id if last and (phase == "working" or last.cli_question_id) else None,
        "question": last.question if phase == "waiting" and last else None,
        "question_id": (last.cli_question_id or last.run.id) if phase == "waiting" and last else None,
        "technical_run_id": (
            last.run.id if (last.link.confirmed_answer or {}).get("cliSameRun") else last.link.transport_run_id
        ) if last else None,
        "facilitator_history": facilitator_history,
        "chat": stage_chat(runs, last),
        "transition_gate": gate,
        "error_code": (
            last.run.error_code or ("runner_question_unavailable" if last.question else None)
        ) if phase == "failed" and last else None,
        "cost_usd": cost_usd,
        "duration_ms": duration_ms,
        "runs_count": len(runs),
        "created_at": project.created_at,
    }


def _latest(versions: list[StageRun]) -> str | None:
    return split_stage_result(versions[-1].content or "")[0] if versions else None


async def prepare_run(
    session: AsyncSession,
    project: Project,
    *,
    kind: str,
    text: str | None,
    answers: list[str] | None = None,
    question_id: str | None = None,
) -> PreparedRun:
    """Проверяет допустимость перехода и собирает текст запроса к Claude."""
    if kind not in RUN_KINDS:
        raise ProjectRunError("invalid_command", "Некорректный тип запуска проекта.")
    runs = await stage_runs(session, project)
    phase, last = stage_phase(project, runs)
    text = (text or "").strip()
    starting_dialogue = kind == "facilitate"

    if starting_dialogue and (phase != "draft" or project.example or not text):
        raise ProjectRunError("project_state_conflict", "Опишите задачу, чтобы начать диалог в черновике проекта.")

    if kind == "stage" and phase not in {"draft", "idle", "failed"}:
        raise ProjectRunError("project_state_conflict", "Этап уже начат.")
    if kind == "revision" and (phase != "review" or not text):
        raise ProjectRunError("project_state_conflict", "Доработка доступна только для готового результата.")
    confirmed_answer = None
    if kind == "answer":
        if phase != "waiting" or last is None or not last.question:
            raise ProjectRunError("project_state_conflict", "Сейчас команда не ждёт ответа.")
        if last.cli_question_id or question_id != last.run.id:
            raise ProjectRunError("stale_question", "Вопрос изменился. Обновите проект и ответьте на текущий вопрос.")
        values = [value.strip() for value in answers] if answers is not None else [text]
        if len(values) != len(last.question) or not all(values):
            raise ProjectRunError("incomplete_answers", "Ответьте на каждый вопрос команды.")
        items = [{"question": question["text"], "answer": value} for question, value in zip(last.question, values, strict=True)]
        text = values[0] if len(values) == 1 else "\n".join(f"{item['question']} — {item['answer']}" for item in items)
        confirmed_answer = {"questionId": question_id, "transportRunId": last.link.transport_run_id, "items": items}
        if last.link.transport_run_id is not None:
            confirmed_answer["accepted"] = False
            confirmed_answer["transportQuestionId"] = (last.link.confirmed_answer or {}).get("askedTransportQuestionId")
    if phase == "draft" and not starting_dialogue and (not project.name.strip() or not project.problem.strip()):
        raise ProjectRunError("project_incomplete", "Укажите название и задачу проекта.")

    conversation = await session.get(Conversation, project.conversation_id)
    if conversation is None or conversation.status == "deleted":
        raise ProjectRunError("conversation_not_found", "Диалог проекта не найден.")

    agent_led = any(item.link.kind == "facilitate" for item in runs)
    retry_dialogue = kind == "stage" and project.stage == 0 and phase == "failed" and agent_led
    clarifications = [
        f"{item['question']} — {item['answer']}"
        for entry in runs
        for item in accepted_items(entry.link, entry.run)
    ] if agent_led else []
    if starting_dialogue or retry_dialogue:
        context = "\n".join([project.context, *clarifications]) if clarifications else project.context
        content = build_facilitator_prompt(text if starting_dialogue else project.problem, context)
        if last and last.queued_questions:
            content += "\n\n## Открытые вопросы для AskUserQuestion\n" + "\n".join(last.queued_questions)
    elif kind == "answer":
        # Runner сам передаёт следующее сообщение диалога ответом на открытый вопрос.
        content = text
    else:
        previous = None
        if project.stage > 0:
            accepted = [item for item in stage_results(runs, project.stage - 1) if item.link.accepted]
            previous = _latest(accepted)
        decisions = [
            f"Вопрос команды: {decision['question']} Ответ пользователя: {decision['answer']}"
            for item in runs if item.link.accepted
            if (decision := (item.link.confirmed_answer or {}).get("transition")) is not None
        ]
        content = build_stage_prompt(
            PromptInput(
                scenario=scenario_of(project.scenario),
                name=project.name,
                problem=project.problem,
                context=project.context,
                answers=project.answers,
                custom=project.custom,
                team_feedback=project.team_feedback,
                notes=[*project.notes, *decisions],
                material_names=[item.name for item in project.files],
                previous_result=previous,
                current_result=_latest(stage_results(runs, project.stage)),
                revision=text if kind == "revision" else None,
            ),
            project.stage,
            kind,
            agent_led=agent_led,
        )
        if clarifications:
            content += "\n\n## Подтверждённые ответы пользователя\n" + "\n".join(clarifications)
        if last and last.queued_questions and kind == "stage":
            content += "\n\n## Вопросы, которых ещё не касались\n" + "\n".join(last.queued_questions)
            content += "\nЗадай эти вопросы через AskUserQuestion. " + QUESTION_CHECKLIST_INSTRUCTION
    # Промпт этапа самодостаточен: если контекст Claude потерян, начинаем с явного сброса.
    context_mode = "reset" if conversation.context_state == "unavailable" and kind != "answer" else "resume"
    return PreparedRun(conversation.id, content, context_mode, project.stage,
                       text if starting_dialogue or kind in {"answer", "revision"} else None, confirmed_answer)


def cli_question_id(event: Event) -> str:
    return str(uuid5(NAMESPACE_URL, f"coreteams:cli-question:{event.run_id}:{event.seq}"))


async def save_cli_answer(
    session: AsyncSession, project: Project, *, run_id: str, question_id: str, answer: str, request_id: str,
) -> None:
    answer = answer.strip().replace("\x00", "\ufffd")
    if not answer:
        raise ProjectRunError("incomplete_answers", "Введите ответ на вопрос команды.")
    # Acquire the same Run row lock used by finalization, including on SQLite.
    await session.execute(update(Run).where(
        Run.id == run_id,
        Run.conversation_id == project.conversation_id,
    ).values(status=Run.status))
    runs = await stage_runs(session, project)
    phase, last = stage_phase(project, runs)
    entry = next((item for item in runs if item.run.id == run_id), None)
    if entry is not None:
        evidence = entry.link.confirmed_answer or {}
        answers = evidence.get("cliAnswers") or {}
        existing = answers.get(question_id)
        if existing and existing.get("requestId") == request_id and existing["answer"] == answer:
            return
        if any(response.get("requestId") == request_id for response in answers.values()):
            raise ProjectRunError("idempotency_conflict", "Этот ключ уже использован для другого ответа.")
    if phase != "waiting" or last is None or last is not entry or last.cli_question_id != question_id:
        raise ProjectRunError("stale_question", "Вопрос изменился. Обновите проект и ответьте на текущий вопрос.")
    pause = evidence.get("cliCheckpoint")
    if pause is not None and time.time() >= pause["expiresAt"]:
        raise ProjectRunError("stale_question", "Время ожидания ответа истекло. Повторите этап.")
    assert last.question and len(last.question) == 1
    entry.link.confirmed_answer = {
        **evidence,
        "cliAnswers": {**answers, question_id: {
            "question": last.question[0]["text"], "answer": answer, "requestId": request_id,
        }},
    }
    await session.commit()


async def link_run(
    session: AsyncSession, project_id: str, run_id: str, stage: int, kind: str,
    display_text: str | None = None,
    confirmed_answer: dict[str, Any] | None = None,
) -> None:
    project = await session.get(Project, project_id, with_for_update=True, populate_existing=True)
    if project is None or project.deleted:
        raise ProjectRunError("project_not_found", "Проект не найден.")
    if project.stage != stage:
        raise ProjectRunError("project_state_conflict", "Текущий этап изменился. Откройте свежую версию проекта.")
    if kind == "facilitate" and project.status != "draft":
        raise ProjectRunError("project_state_conflict", "Диалог по проекту уже начат.")
    session.add(ProjectRun(
        run_id=run_id, project_id=project_id, stage=stage, kind=kind, display_text=display_text,
        confirmed_answer=confirmed_answer,
    ))
    if project.status == "draft":
        project.status = "active"
        project.stage = 0
        if kind == "facilitate" and display_text is not None:
            project.problem = display_text
            if not project.name.strip():
                project.name = " ".join(display_text.split())[:120]
                conversation = await session.get(Conversation, project.conversation_id)
                if conversation is not None:
                    conversation.title = project.name
    project.updated_at = datetime.now(UTC)


async def review_for_update(
    session: AsyncSession, project: Project, run_id: str | None,
) -> tuple[Project, StageRun, bool]:
    project = await session.scalar(
        select(Project).where(Project.id == project.id, Project.deleted.is_(False))
        .with_for_update().execution_options(populate_existing=True)
    )
    if project is None:
        raise ProjectRunError("project_not_found", "Проект не найден.")
    runs = await stage_runs(session, project)
    phase, _ = stage_phase(project, runs)
    versions = stage_results(runs, project.stage)
    if phase != "review" or not versions:
        raise ProjectRunError("project_state_conflict", "Дождитесь результата и ответьте на открытые вопросы команды.")
    result = versions[-1]
    if run_id is not None and run_id != result.run.id:
        raise ProjectRunError("project_state_conflict", "Результат изменился. Откройте свежую версию.")
    needs_answer = project.stage < 2 and any(item.link.kind == "facilitate" for item in runs)
    return project, result, needs_answer


async def save_transition_answer(session: AsyncSession, project: Project, *, run_id: str, answer: str) -> None:
    project, result, needs_answer = await review_for_update(session, project, run_id)
    if not needs_answer or not answer.strip():
        raise ProjectRunError("transition_answer_required", "Введите ответ на вопрос текущего этапа.")
    result.link.confirmed_answer = {
        **(result.link.confirmed_answer or {}),
        "transition": {"question": transition_question(result), "answer": answer.strip()},
    }
    project.updated_at = datetime.now(UTC)
    await session.commit()


async def approve(session: AsyncSession, project: Project, *, run_id: str | None = None) -> None:
    project, result, needs_answer = await review_for_update(session, project, run_id)
    decision = (result.link.confirmed_answer or {}).get("transition")
    if needs_answer and (run_id != result.run.id or not decision or not decision.get("answer")):
        raise ProjectRunError("transition_answer_required", "Сохраните ответ на вопрос команды перед согласованием.")
    result.link.accepted = True
    if project.stage >= 2:
        project.status = "ready"
    else:
        project.stage += 1
    project.updated_at = datetime.now(UTC)
    await session.commit()


def scenarios_catalog() -> dict[str, Any]:
    return catalog()
