import hashlib
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from sqlalchemy import case, exists, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.model_routing import MODEL_ERROR_MESSAGES
from backend.models import Artifact, ArtifactConfirmation, Conversation, Event, Message, Project, Run, User
from backend.storage import StoredFile
from backend.public_events import (
    SAFE_FAILURE_CODES,
    SAFE_UNKNOWN_CODES,
    TERMINAL_EVENT_TYPES,
    artifact_saved_event,
    context_reset_event,
    run_accepted_event,
    run_started_event,
    message_created_event,
    validate_public_event_data,
)


ACTIVE_RUN_STATUSES = {"pending", "running"}
TERMINAL_RUN_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "outcome_unknown",
}


class RunAcceptanceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CreatedRequest:
    conversation_id: str
    run_id: str
    message_id: str


@dataclass(frozen=True)
class RunAcceptance:
    conversation_id: str
    run_id: str
    client_request_id: str
    context_mode: str
    resume_session_id: str | None
    user_message: Message
    accepted_event: Event
    reset_event: Event | None
    idempotent_replay: bool


class ExecutionPhase(StrEnum):
    BEFORE_EXECUTOR = "before_executor"
    EXECUTOR_STARTED = "executor_started"


@dataclass(frozen=True)
class RunFinalization:
    assistant_message: Message | None
    terminal_event: Event
    context_state: str
    status: str
    diagnostic_event: Event | None = None


@dataclass(frozen=True)
class RunEventPage:
    conversation_id: str
    run_status: str
    events: list[Event]


@dataclass(frozen=True)
class StagedArtifact:
    event: Event
    receipt: Mapping[str, object]
    confirmation_id: str
    artifact_db_id: int
    created: bool


@dataclass(frozen=True)
class ArtifactConfirmationClaim:
    id: str
    run_id: str
    project_id: str
    transport_run_id: str
    artifact_id: str
    receipt: Mapping[str, object]
    attempts: int
    claimed_at: datetime
    created_at: datetime
    recovered_exhausted_claim: bool


# Заголовок пустого диалога, созданного ради вложений; первый запрос заменяет его.
NEW_CONVERSATION_TITLE = "Новый диалог"


def make_title(prompt: str, max_length: int = 80) -> str:
    title = " ".join(prompt.split())
    if len(title) <= max_length:
        return title
    return f"{title[: max_length - 1].rstrip()}…"


def message_payload(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "conversation_id": message.conversation_id,
        "run_id": message.run_id,
        "role": message.role,
        "kind": message.kind,
        "sequence": message.sequence,
        "content": message.content,
        "created_at": message.created_at.isoformat(),
    }


async def _next_message_sequence(
    session: AsyncSession,
    conversation_id: str,
) -> int:
    sequence = await session.scalar(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(next_message_seq=Conversation.next_message_seq + 1)
        .returning(Conversation.next_message_seq)
    )
    if sequence is None:
        raise LookupError(f"Conversation {conversation_id} was not found")
    return sequence


async def _append_event_in_transaction(
    session: AsyncSession,
    run_id: str,
    event_data: Mapping[str, Any],
    *,
    allow_terminal: bool = False,
) -> Event:
    safe_event = validate_public_event_data(event_data)
    statement = update(Run).where(Run.id == run_id)
    if not allow_terminal:
        statement = statement.where(Run.status.not_in(TERMINAL_RUN_STATUSES))

    next_seq = await session.scalar(
        statement
        .values(next_event_seq=Run.next_event_seq + 1)
        .returning(Run.next_event_seq)
    )
    if next_seq is None:
        run_status = await session.scalar(select(Run.status).where(Run.id == run_id))
        if run_status is None:
            raise LookupError(f"Run {run_id} was not found")
        raise ValueError(f"Run {run_id} is already terminal")

    event_type = str(safe_event["type"])
    payload = {key: value for key, value in safe_event.items() if key != "type"}
    event = Event(
        run_id=run_id,
        seq=next_seq,
        type=event_type,
        payload=payload,
    )
    session.add(event)
    await session.flush()
    return event


async def _existing_acceptance(
    session: AsyncSession,
    run: Run,
    *,
    requested_conversation_id: str | None,
    requested_content: str,
    requested_context_mode: str,
    owner_id: str | None = None,
) -> RunAcceptance:
    if owner_id is not None:
        conversation = await session.get(Conversation, run.conversation_id)
        if conversation is None or conversation.owner_id != owner_id:
            # Тот же ответ, что и при несовпадении запроса: чужой run не раскрывается.
            raise RunAcceptanceError(
                "idempotency_conflict",
                "client_request_id уже использован для другого запроса.",
            )
    user_message = await session.scalar(
        select(Message)
        .where(Message.run_id == run.id, Message.role == "user")
        .order_by(Message.sequence.asc())
    )
    accepted_event = await session.scalar(
        select(Event)
        .where(Event.run_id == run.id, Event.type == "run.accepted")
        .order_by(Event.seq.asc())
    )
    reset_event = await session.scalar(
        select(Event)
        .where(Event.run_id == run.id, Event.type == "context.reset")
        .order_by(Event.seq.asc())
    )
    if user_message is None or accepted_event is None:
        raise RunAcceptanceError(
            "idempotency_state_invalid",
            "Существующий запрос не содержит canonical acknowledgement.",
        )

    conversation_matches = (
        requested_conversation_id is None
        or requested_conversation_id == run.conversation_id
    )
    mode_matches = (
        requested_context_mode == "resume"
        and run.context_mode in {"new", "resume"}
    ) or requested_context_mode == run.context_mode
    if (
        not conversation_matches
        or user_message.content != requested_content
        or not mode_matches
    ):
        raise RunAcceptanceError(
            "idempotency_conflict",
            "client_request_id уже использован для другого запроса.",
        )

    return RunAcceptance(
        conversation_id=run.conversation_id,
        run_id=run.id,
        client_request_id=run.client_request_id,
        context_mode=run.context_mode,
        resume_session_id=run.resume_session_id,
        user_message=user_message,
        accepted_event=accepted_event,
        reset_event=reset_event,
        idempotent_replay=True,
    )


async def accept_run_in_transaction(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    client_request_id: str,
    content: str,
    requested_context_mode: str = "resume",
    owner_id: str | None = None,
) -> RunAcceptance:
    """Flush acceptance without committing; the caller owns commit, rollback and races.

    Allows a service to atomically persist its domain link alongside acceptance.
    Unlike accept_run, integrity failures propagate without discarding caller work.
    """
    existing_run = await session.scalar(
        select(Run).where(Run.client_request_id == client_request_id)
    )
    if existing_run is not None:
        return await _existing_acceptance(
            session,
            existing_run,
            requested_conversation_id=conversation_id,
            requested_content=content,
            requested_context_mode=requested_context_mode,
            owner_id=owner_id,
        )

    if requested_context_mode not in {"resume", "reset"}:
        raise RunAcceptanceError("invalid_context_mode", "Некорректный context_mode.")

    if conversation_id is None and owner_id is not None and await session.scalar(select(User.ai_frozen).where(User.id == owner_id)):
        raise RunAcceptanceError("ai_access_frozen", "AI-доступ временно приостановлен.")

    if conversation_id is None:
        if requested_context_mode == "reset":
            raise RunAcceptanceError(
                "invalid_context_mode",
                "Нельзя сбросить контекст нового диалога.",
            )
        conversation = Conversation(
            owner_id=owner_id,
            title=make_title(content),
            context_state="new",
            next_message_seq=0,
        )
        session.add(conversation)
        await session.flush()
    else:
        conversation = await session.scalar(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            conversation is None
            or conversation.status == "deleted"
            or (owner_id is not None and conversation.owner_id != owner_id)
        ):
            raise RunAcceptanceError(
                "conversation_not_found",
                "Диалог не найден.",
            )

        active_run = await session.scalar(
            select(Run).where(
                Run.conversation_id == conversation.id,
                Run.status.in_(ACTIVE_RUN_STATUSES),
            )
        )
        if active_run is not None:
            raise RunAcceptanceError(
                "conversation_busy",
                "В этом диалоге уже выполняется запрос.",
            )

        if requested_context_mode == "resume" and conversation.context_state == "unavailable":
            raise RunAcceptanceError(
                "conversation_context_unavailable",
                "Сохранённый контекст недоступен. Выполните явный сброс.",
            )
        if conversation.next_message_seq == 0 and conversation.title == NEW_CONVERSATION_TITLE:
            conversation.title = make_title(content)

    if owner_id is not None and await session.scalar(select(User.ai_frozen).where(User.id == owner_id)):
        raise RunAcceptanceError("ai_access_frozen", "AI-доступ временно приостановлен.")

    previous_session_id = conversation.claude_session_id
    if requested_context_mode == "reset":
        context_mode = "reset"
    elif conversation.claude_session_id:
        context_mode = "resume"
    else:
        context_mode = "new"

    run = Run(
        conversation=conversation,
        status="pending",
        client_request_id=client_request_id,
        context_mode=context_mode,
        resume_session_id=previous_session_id if context_mode in {"resume", "reset"} else None,
    )
    session.add(run)
    await session.flush()

    user_message = Message(
        conversation_id=conversation.id,
        run_id=run.id,
        role="user",
        kind="text",
        sequence=await _next_message_sequence(session, conversation.id),
        content=content,
    )
    session.add(user_message)
    await session.flush()

    accepted_event = await _append_event_in_transaction(
        session,
        run.id,
        run_accepted_event(
            client_request_id=client_request_id,
            context_mode=context_mode,
            message=message_payload(user_message),
        ),
    )
    conversation.updated_at = datetime.now(UTC)
    await session.flush()

    return RunAcceptance(
        conversation_id=conversation.id,
        run_id=run.id,
        client_request_id=client_request_id,
        context_mode=context_mode,
        resume_session_id=run.resume_session_id,
        user_message=user_message,
        accepted_event=accepted_event,
        reset_event=None,
        idempotent_replay=False,
    )


async def client_request_exists(
    session: AsyncSession,
    client_request_id: str,
) -> bool:
    run_id = await session.scalar(
        select(Run.id).where(Run.client_request_id == client_request_id)
    )
    return run_id is not None


async def accept_run(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    client_request_id: str,
    content: str,
    requested_context_mode: str = "resume",
    owner_id: str | None = None,
    on_accept: Callable[[str], Awaitable[None]] | None = None,
) -> RunAcceptance:
    """owner_id: владелец нового диалога; существующий диалог и повтор запроса должны быть его."""
    try:
        acceptance = await accept_run_in_transaction(
            session,
            conversation_id=conversation_id,
            client_request_id=client_request_id,
            content=content,
            requested_context_mode=requested_context_mode,
            owner_id=owner_id,
        )
        if not acceptance.idempotent_replay:
            if on_accept is not None:
                await on_accept(acceptance.run_id)
            await session.commit()
        return acceptance
    except IntegrityError:
        await session.rollback()

        existing_run = await session.scalar(
            select(Run).where(Run.client_request_id == client_request_id)
        )
        if existing_run is not None:
            return await _existing_acceptance(
                session,
                existing_run,
                requested_conversation_id=conversation_id,
                requested_content=content,
                requested_context_mode=requested_context_mode,
                owner_id=owner_id,
            )

        if conversation_id is not None:
            active_run = await session.scalar(
                select(Run).where(
                    Run.conversation_id == conversation_id,
                    Run.status.in_(ACTIVE_RUN_STATUSES),
                )
            )
            if active_run is not None:
                raise RunAcceptanceError(
                    "conversation_busy",
                    "В этом диалоге уже выполняется запрос.",
                )
        raise


async def create_request(
    session: AsyncSession,
    prompt: str,
    *,
    owner_id: str | None = None,
) -> CreatedRequest:
    accepted = await accept_run(
        session,
        conversation_id=None,
        client_request_id=str(uuid4()),
        content=prompt,
        owner_id=owner_id,
    )
    return CreatedRequest(
        conversation_id=accepted.conversation_id,
        run_id=accepted.run_id,
        message_id=accepted.user_message.id,
    )


async def apply_run_context_reset(
    session: AsyncSession, run: Run, conversation: Conversation,
) -> Event | None:
    """Apply reset intent under the caller's conversation/Run locks, without commit."""
    if run.context_mode != "reset":
        return None
    existing = await session.scalar(select(Event).where(
        Event.run_id == run.id, Event.type == "context.reset"))
    if existing is not None:
        return None
    conversation.claude_session_id = None
    conversation.context_state = "reset"
    reset_message = Message(
        conversation_id=conversation.id, run_id=run.id, role="system", kind="context_reset",
        sequence=await _next_message_sequence(session, conversation.id),
        content="Контекст был явно сброшен.",
    )
    session.add(reset_message)
    await session.flush()
    return await _append_event_in_transaction(
        session, run.id, context_reset_event(message_payload(reset_message)),
    )


async def mark_run_running(session: AsyncSession, run_id: str) -> Event | None:
    locked = await _lock_run_context(session, run_id)
    if locked is None:
        raise LookupError(f"Run {run_id} was not found")
    run, conversation = locked
    if run.status != "pending":
        return None

    await apply_run_context_reset(session, run, conversation)
    run.status = "running"
    run.started_at = datetime.now(UTC)
    event = await _append_event_in_transaction(
        session,
        run_id,
        run_started_event(),
    )
    await session.commit()
    return event


def _terminal_event_data(
    run: Run,
    conversation: Conversation,
    assistant_message: Message | None,
) -> dict[str, Any]:
    if run.status == "completed":
        return {
            "type": "run.completed",
            "schema_version": 1,
            "status": "completed",
            "client_request_id": run.client_request_id,
            "session_state": conversation.context_state,
            "assistant_message": (
                message_payload(assistant_message) if assistant_message else None
            ),
        }

    if run.status == "outcome_unknown":
        code = (
            run.error_code
            if run.error_code in SAFE_UNKNOWN_CODES
            else "heartbeat_lost"
        )
        return {
            "type": "run.outcome_unknown",
            "schema_version": 1,
            "status": "outcome_unknown",
            "error_code": code,
            "message": "Не удалось определить результат запуска.",
            "session_state": conversation.context_state,
            "retryable": False,
            "can_reset_context": True,
        }

    code = (
        run.error_code
        if run.error_code in SAFE_FAILURE_CODES
        else "claude_request_failed"
    )
    return {
        "type": "run.failed",
        "schema_version": 1,
        "status": run.status,
        "error_code": code,
        "message": MODEL_ERROR_MESSAGES.get(code, "Запрос ассистентом завершился с ошибкой."),
        "session_state": conversation.context_state,
        "retryable": code in {"claude_cli_failed", "result_error"},
        "can_reset_context": conversation.context_state == "unavailable",
    }


async def _lock_run_context(
    session: AsyncSession, run_id: str,
) -> tuple[Run, Conversation] | None:
    """Lock context then its run, before any confirmation child mutation.

    Acceptance uses the same conversation lock. Refresh identity-map values after
    waiting so READ COMMITTED decisions use the newly committed owner/state.
    """
    conversation_id = await session.scalar(select(Run.conversation_id).where(Run.id == run_id))
    if conversation_id is None:
        return None
    conversation = await session.scalar(
        select(Conversation).where(Conversation.id == conversation_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if conversation is None:
        raise LookupError(f"Conversation {conversation_id} was not found")
    run = await session.scalar(
        select(Run).where(Run.id == run_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    return (run, conversation) if run is not None else None


async def fail_unadmitted_run(
    session: AsyncSession, run_id: str,
) -> RunFinalization | None:
    """Fail only work that has not been claimed by another executor."""
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(text("BEGIN IMMEDIATE"))
    locked = await _lock_run_context(session, run_id)
    if locked is None:
        return None
    run, _ = locked
    if run.status != "pending" or run.admitted_at is not None:
        return None
    return await finalize_run(
        session, run_id, assistant_content=None, status="failed",
        exit_code=None, error_code="ai_policy_unavailable",
    )


async def finalize_run(
    session: AsyncSession,
    run_id: str,
    *,
    assistant_content: str | None,
    status: str,
    exit_code: int | None,
    session_id: str | None = None,
    duration_ms: int | None = None,
    cost_usd: float | None = None,
    turns: int | None = None,
    error: str | None = None,
    error_code: str | None = None,
    diagnostic: str | None = None,
    commit: bool = True,
    execution_phase: ExecutionPhase = ExecutionPhase.EXECUTOR_STARTED,
) -> RunFinalization:
    del error
    if status not in TERMINAL_RUN_STATUSES:
        raise ValueError(f"Unsupported terminal run status: {status}")

    locked = await _lock_run_context(session, run_id)
    if locked is None:
        raise LookupError(f"Run {run_id} was not found")
    run, conversation = locked

    assistant_message = await session.scalar(
        select(Message).where(Message.run_id == run.id, Message.role == "assistant")
    )
    if run.status in TERMINAL_RUN_STATUSES:
        terminal_event = await session.scalar(
            select(Event)
            .where(Event.run_id == run.id, Event.type.in_(TERMINAL_EVENT_TYPES))
            .order_by(Event.seq.desc())
        )
        if terminal_event is None:
            terminal_event = await _append_event_in_transaction(
                session,
                run.id,
                _terminal_event_data(run, conversation, assistant_message),
                allow_terminal=True,
            )
            if commit:
                await session.commit()
        return RunFinalization(
            assistant_message=assistant_message,
            terminal_event=terminal_event,
            context_state=conversation.context_state,
            status=run.status,
        )

    if status == "completed" and run.context_mode == "resume":
        if session_id != run.resume_session_id:
            status = "failed"
            error_code = "claude_session_mismatch"

    if status == "completed":
        confirmation_pending = await session.scalar(
            select(
                exists().where(
                    ArtifactConfirmation.run_id == run.id,
                    ArtifactConfirmation.status.in_(("pending", "confirming")),
                )
            )
        )
        if confirmation_pending:
            status = "outcome_unknown"
            error_code = "artifact_confirmation_pending"

    if assistant_content:
        assistant_message = Message(
            conversation_id=conversation.id,
            run_id=run.id,
            role="assistant",
            kind="text",
            sequence=await _next_message_sequence(session, conversation.id),
            content=assistant_content,
        )
        session.add(assistant_message)
        await session.flush()

    # This append belongs to the terminal transaction: after the locked status
    # check, before terminal, with Conversation → Run locks held until commit.
    diagnostic_event = None
    if diagnostic:
        diagnostic_event = await _append_event_in_transaction(
            session, run.id, message_created_event(diagnostic),
        )

    now = datetime.now(UTC)
    run.status = status
    run.completed_at = now
    run.exit_code = exit_code
    run.duration_ms = duration_ms
    run.cost_usd = Decimal(str(cost_usd)) if cost_usd is not None else None
    run.turns = turns
    run.error = None
    run.error_code = error_code
    run.claude_session_id = session_id
    conversation.updated_at = now

    if status == "completed" and session_id:
        conversation.claude_session_id = session_id
        conversation.context_state = "active"
    elif status == "completed":
        conversation.claude_session_id = None
        conversation.context_state = "unavailable"
    # A subscriber failure before executor handoff cannot invalidate a resume
    # context. Leave the locked current value untouched rather than restoring a
    # captured session over a concurrent context change. Reset is not reversible.
    elif (execution_phase != ExecutionPhase.BEFORE_EXECUTOR or run.context_mode != "resume") and (
        status == "outcome_unknown" or error_code in {
            "artifact_save_failed",
            "claude_cli_failed",
            "claude_request_failed",
            "claude_session_unavailable",
            "claude_session_mismatch",
            "claude_session_state_uncertain",
        }
    ):
        conversation.claude_session_id = None
        conversation.context_state = "unavailable"

    terminal_event = await _append_event_in_transaction(
        session,
        run.id,
        _terminal_event_data(run, conversation, assistant_message),
        allow_terminal=True,
    )
    if commit:
        await session.commit()
    return RunFinalization(
        assistant_message=assistant_message,
        terminal_event=terminal_event,
        context_state=conversation.context_state,
        status=run.status,
        diagnostic_event=diagnostic_event,
    )


async def append_event(
    session: AsyncSession,
    run_id: str,
    event_data: Mapping[str, Any],
    *,
    commit: bool = True,
) -> Event:
    event = await _append_event_in_transaction(session, run_id, event_data)
    if commit:
        await session.commit()
    return event


async def stage_runner_artifact(
    session: AsyncSession,
    run_id: str,
    *,
    project_id: str,
    transport_run_id: str,
    artifact_id: str,
    path: str,
    content: str | None,
    source_bytes: bytes,
    version_id: str,
    sha256: str,
    max_bytes: int | None = None,
    stored: StoredFile | None = None,
) -> StagedArtifact:
    """Stage an exact runner artifact with its event and confirmation intent.

    The caller owns the transaction and must commit or roll back this work.
    """
    if stored is None:
        if content is None:
            raise ValueError("Artifact has no durable snapshot")
        try:
            encoded_content = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("Artifact content is not valid UTF-8") from error
        if "\x00" in content or encoded_content != source_bytes:
            raise ValueError("Artifact content does not match source bytes")
        if max_bytes is not None and len(source_bytes) > max_bytes:
            raise ValueError("Artifact exceeds the configured size limit")
    elif stored.sha256 != sha256 or stored.size_bytes != len(source_bytes):
        raise ValueError("Stored object does not match source bytes")
    if hashlib.sha256(source_bytes).hexdigest() != sha256:
        raise ValueError("Artifact hash does not match source bytes")

    existing_confirmation = await session.scalar(
        select(ArtifactConfirmation).where(
            ArtifactConfirmation.run_id == run_id,
            ArtifactConfirmation.artifact_id == artifact_id,
        )
    )
    if existing_confirmation is not None:
        if (
            existing_confirmation.project_id != project_id
            or existing_confirmation.transport_run_id != transport_run_id
            or existing_confirmation.version_id != version_id
            or existing_confirmation.sha256 != sha256
            or existing_confirmation.size_bytes != len(source_bytes)
        ):
            raise ValueError("Artifact confirmation conflicts with persisted identity")
        event = await session.scalar(
            select(Event).where(
                Event.run_id == run_id,
                Event.seq == existing_confirmation.source_event_seq,
            )
        )
        if event is None:
            raise ValueError("Artifact confirmation is missing its source event")
        existing_artifact = await session.scalar(select(Artifact).where(
            Artifact.run_id == run_id,
            Artifact.event_seq == existing_confirmation.source_event_seq,
        ))
        if existing_artifact is None:
            raise ValueError("Artifact confirmation is missing its artifact snapshot")
        return StagedArtifact(
            event=event,
            receipt=MappingProxyType(dict(existing_confirmation.receipt)),
            confirmation_id=existing_confirmation.id,
            artifact_db_id=existing_artifact.id,
            created=False,
        )

    event = await _append_event_in_transaction(
        session,
        run_id,
        artifact_saved_event(
            path=path,
            size_bytes=len(source_bytes),
            truncated=False,
            num_lines=content.count("\n") + 1 if content is not None else None,
        ),
    )
    artifact = Artifact(
        run_id=run_id,
        event_seq=event.seq,
        path=path,
        content=content,
        size_bytes=len(source_bytes),
        truncated=False,
        storage_key=stored.key if stored else None,
        sha256=stored.sha256 if stored else hashlib.sha256(source_bytes).hexdigest(),
        content_type=stored.content_type if stored else None,
        git_path=path,
        commit_sha=version_id,
    )
    receipt = {
        "artifact_id": artifact_id,
        "version_id": version_id,
        "size_bytes": len(source_bytes),
        "download": f"/api/runs/{run_id}/events/{event.seq}/file",
    }
    confirmation = ArtifactConfirmation(
        run_id=run_id,
        project_id=project_id,
        transport_run_id=transport_run_id,
        artifact_id=artifact_id,
        source_event_seq=event.seq,
        version_id=version_id,
        receipt=receipt,
        sha256=sha256,
        size_bytes=len(source_bytes),
        status="pending",
    )
    session.add_all([artifact, confirmation])
    await session.flush()

    persisted = await session.execute(
        select(
            Artifact.run_id,
            Artifact.event_seq,
            Artifact.path,
            Artifact.content,
            Artifact.size_bytes,
            Artifact.truncated,
            Event.type,
            Event.payload,
            ArtifactConfirmation.project_id,
            ArtifactConfirmation.transport_run_id,
            ArtifactConfirmation.artifact_id,
            ArtifactConfirmation.version_id,
            ArtifactConfirmation.receipt,
            ArtifactConfirmation.sha256,
            ArtifactConfirmation.size_bytes,
            ArtifactConfirmation.status,
        )
        .join(Event, (Event.run_id == Artifact.run_id) & (Event.seq == Artifact.event_seq))
        .join(
            ArtifactConfirmation,
            (ArtifactConfirmation.run_id == Artifact.run_id)
            & (ArtifactConfirmation.source_event_seq == Artifact.event_seq),
        )
        .where(Artifact.run_id == run_id, Artifact.event_seq == event.seq)
    )
    row = persisted.one_or_none()
    expected = (
        run_id, event.seq, path, content, len(source_bytes), False,
        "artifact.saved", event.payload, project_id, transport_run_id, artifact_id, version_id,
        receipt, sha256, len(source_bytes), "pending",
    )
    if row is None or tuple(row) != expected:
        raise ValueError("Persisted artifact staging data did not match input")
    return StagedArtifact(
        event=event,
        receipt=MappingProxyType(receipt),
        confirmation_id=confirmation.id,
        artifact_db_id=artifact.id,
        created=True,
    )


async def claim_due_artifact_confirmations(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int,
    lease_seconds: float,
    max_attempts: int,
    exclude_ids: Collection[str] = (),
) -> list[ArtifactConfirmationClaim]:
    """Atomically lease a deterministic bounded set of due confirmation intents."""
    if limit <= 0 or lease_seconds <= 0 or max_attempts <= 0:
        raise ValueError("Confirmation claim settings must be positive")
    lease_expires_at = now - timedelta(seconds=lease_seconds)
    due = (
        (ArtifactConfirmation.status == "pending")
        & (
            (ArtifactConfirmation.next_attempt_at.is_(None))
            | (ArtifactConfirmation.next_attempt_at <= now)
        )
    ) | (
        (ArtifactConfirmation.status == "confirming")
        & (ArtifactConfirmation.claimed_at <= lease_expires_at)
    )
    candidates = (await session.execute(
        select(
            ArtifactConfirmation.id,
            ArtifactConfirmation.status,
            ArtifactConfirmation.attempts,
        )
        .where(
            due,
            ArtifactConfirmation.id.not_in(exclude_ids),
            (ArtifactConfirmation.attempts < max_attempts)
            | (
                (ArtifactConfirmation.status == "confirming")
                & (ArtifactConfirmation.attempts == max_attempts)
            ),
        )
        .order_by(ArtifactConfirmation.next_attempt_at, ArtifactConfirmation.created_at, ArtifactConfirmation.id)
        .limit(limit),
    )).all()
    claims: list[ArtifactConfirmationClaim] = []
    for confirmation_id, prior_status, prior_attempts in candidates:
        claimed = await session.scalar(
            update(ArtifactConfirmation)
            .where(
                ArtifactConfirmation.id == confirmation_id,
                due,
                (ArtifactConfirmation.attempts < max_attempts)
                | (
                    (ArtifactConfirmation.status == "confirming")
                    & (ArtifactConfirmation.attempts == max_attempts)
                ),
            )
            .values(
                status="confirming",
                attempts=case(
                    (ArtifactConfirmation.attempts < max_attempts, ArtifactConfirmation.attempts + 1),
                    else_=ArtifactConfirmation.attempts,
                ),
                claimed_at=now,
                next_attempt_at=None,
                error_category=None,
                updated_at=now,
            )
            .returning(ArtifactConfirmation)
        )
        if claimed is not None:
            claims.append(ArtifactConfirmationClaim(
                id=claimed.id,
                run_id=claimed.run_id,
                project_id=claimed.project_id,
                transport_run_id=claimed.transport_run_id,
                artifact_id=claimed.artifact_id,
                receipt=MappingProxyType(dict(claimed.receipt)),
                attempts=claimed.attempts,
                claimed_at=now,
                created_at=claimed.created_at,
                recovered_exhausted_claim=(
                    prior_status == "confirming" and prior_attempts == max_attempts
                ),
            ))
    await session.commit()
    return claims


async def claim_pending_artifact_abandons(
    session: AsyncSession,
    *,
    limit: int,
) -> list[ArtifactConfirmationClaim]:
    """Claim bounded terminal transport notices not confirmed as delivered."""
    candidate_ids = list(await session.scalars(
        select(ArtifactConfirmation.id)
        .where(
            ArtifactConfirmation.status == "conflicted",
            ArtifactConfirmation.abandon_delivered.is_(False),
        )
        .order_by(ArtifactConfirmation.updated_at, ArtifactConfirmation.id)
        .limit(limit),
    ))
    return [
        ArtifactConfirmationClaim(
            id=confirmation.id,
            run_id=confirmation.run_id,
            project_id=confirmation.project_id,
            transport_run_id=confirmation.transport_run_id,
            artifact_id=confirmation.artifact_id,
            receipt=MappingProxyType(dict(confirmation.receipt)),
            attempts=confirmation.attempts,
            claimed_at=confirmation.claimed_at or datetime.now(UTC),
            created_at=confirmation.created_at,
            recovered_exhausted_claim=False,
        )
        for confirmation_id in candidate_ids
        if (confirmation := await session.get(ArtifactConfirmation, confirmation_id)) is not None
    ]


async def mark_artifact_abandon_delivered(
    session: AsyncSession,
    claim: ArtifactConfirmationClaim,
) -> bool:
    changed = await session.scalar(
        update(ArtifactConfirmation)
        .where(
            ArtifactConfirmation.id == claim.id,
            ArtifactConfirmation.status == "conflicted",
            ArtifactConfirmation.abandon_delivered.is_(False),
        )
        .values(abandon_delivered=True, updated_at=datetime.now(UTC))
        .returning(ArtifactConfirmation.id)
    )
    await session.commit()
    return changed is not None


async def mark_artifact_confirmation_confirmed(
    session: AsyncSession,
    claim: ArtifactConfirmationClaim,
) -> bool:
    if await _lock_run_context(session, claim.run_id) is None:
        return False
    changed = await session.scalar(
        update(ArtifactConfirmation)
        .where(
            ArtifactConfirmation.id == claim.id,
            ArtifactConfirmation.run_id == claim.run_id,
            ArtifactConfirmation.status == "confirming",
            ArtifactConfirmation.attempts == claim.attempts,
            ArtifactConfirmation.claimed_at == claim.claimed_at,
        )
        .values(status="confirmed", claimed_at=None, next_attempt_at=None,
                error_category=None, updated_at=datetime.now(UTC))
        .returning(ArtifactConfirmation.id)
    )
    return changed is not None


async def mark_artifact_confirmation_conflicted(
    session: AsyncSession,
    claim: ArtifactConfirmationClaim,
    *,
    category: str,
) -> bool:
    if await _lock_run_context(session, claim.run_id) is None:
        return False
    changed = await session.scalar(
        update(ArtifactConfirmation)
        .where(
            ArtifactConfirmation.id == claim.id,
            ArtifactConfirmation.run_id == claim.run_id,
            ArtifactConfirmation.status == "confirming",
            ArtifactConfirmation.attempts == claim.attempts,
            ArtifactConfirmation.claimed_at == claim.claimed_at,
        )
        .values(status="conflicted", claimed_at=None, next_attempt_at=None,
                error_category=category, updated_at=datetime.now(UTC))
        .returning(ArtifactConfirmation.id)
    )
    return changed is not None


async def reschedule_artifact_confirmation(
    session: AsyncSession,
    claim: ArtifactConfirmationClaim,
    *,
    category: str,
    next_attempt_at: datetime,
) -> bool:
    if await _lock_run_context(session, claim.run_id) is None:
        return False
    changed = await session.scalar(
        update(ArtifactConfirmation)
        .where(
            ArtifactConfirmation.id == claim.id,
            ArtifactConfirmation.run_id == claim.run_id,
            ArtifactConfirmation.status == "confirming",
            ArtifactConfirmation.attempts == claim.attempts,
            ArtifactConfirmation.claimed_at == claim.claimed_at,
        )
        .values(status="pending", claimed_at=None, next_attempt_at=next_attempt_at,
                error_category=category, updated_at=datetime.now(UTC))
        .returning(ArtifactConfirmation.id)
    )
    await session.commit()
    return changed is not None


async def append_artifact(
    session: AsyncSession,
    run_id: str,
    *,
    path: str,
    content: str | None,
    size_bytes: int | None,
    truncated: bool,
    num_lines: int | None,
    stored: StoredFile | None = None,
) -> Event:
    """stored — исходные байты в объектном хранилище; тогда файл скачивается целиком."""
    event = await _append_event_in_transaction(
        session,
        run_id,
        artifact_saved_event(
            path=path,
            size_bytes=size_bytes,
            truncated=truncated,
            num_lines=num_lines,
        ),
    )
    session.add(
        Artifact(
            run_id=run_id,
            event_seq=event.seq,
            path=path,
            content=content,
            size_bytes=size_bytes,
            truncated=truncated,
            storage_key=stored.key if stored else None,
            sha256=stored.sha256 if stored else (
                hashlib.sha256(content.encode("utf-8")).hexdigest()
                if content is not None and not truncated and "\u0000" not in content
                and len(content.encode("utf-8")) == size_bytes else None
            ),
            content_type=stored.content_type if stored else None,
        )
    )
    await session.commit()
    return event


async def finalize_artifact_confirmation_success(
    session: AsyncSession,
    run_id: str,
    *,
    commit: bool = True,
) -> Event | None:
    """Promote a terminal run withheld solely for pending artifact delivery."""
    locked = await _lock_run_context(session, run_id)
    if locked is None:
        return None
    run, conversation = locked
    if (
        run.status != "outcome_unknown"
        or run.error_code != "artifact_confirmation_pending"
    ):
        return None
    confirmation_pending = await session.scalar(
        select(
            exists().where(
                ArtifactConfirmation.run_id == run.id,
                ArtifactConfirmation.status.in_(("pending", "confirming")),
            )
        )
    )
    if confirmation_pending:
        return None
    # Message sequence, allocated under Conversation's lock, is the durable
    # acceptance order. Run UUIDs and completion times cannot identify ownership.
    current_owner = await session.scalar(
        select(Message.run_id)
        .where(Message.conversation_id == conversation.id, Message.role == "user")
        .order_by(Message.sequence.desc())
        .limit(1)
    )
    assistant_message = await session.scalar(
        select(Message).where(Message.run_id == run.id, Message.role == "assistant")
    )
    run.status = "completed"
    run.error_code = None
    if current_owner == run.id:
        if run.claude_session_id:
            conversation.claude_session_id = run.claude_session_id
            conversation.context_state = "active"
        conversation.updated_at = datetime.now(UTC)
    terminal_event = await _append_event_in_transaction(
        session,
        run_id,
        _terminal_event_data(run, conversation, assistant_message),
        allow_terminal=True,
    )
    if commit:
        await session.commit()
    return terminal_event


async def finalize_artifact_confirmation_failure(
    session: AsyncSession,
    run_id: str,
    *,
    commit: bool = True,
) -> Event | None:
    """Terminally mark the owning run unknown when artifact delivery cannot converge."""
    locked = await _lock_run_context(session, run_id)
    if locked is None:
        return None
    run, conversation = locked
    if run.status in TERMINAL_RUN_STATUSES:
        if not (
            run.status == "outcome_unknown"
            and run.error_code == "artifact_confirmation_pending"
        ):
            return None
        run.error_code = "artifact_confirmation_failed"
        terminal_event = await _append_event_in_transaction(
            session,
            run_id,
            _terminal_event_data(run, conversation, None),
            allow_terminal=True,
        )
        if commit:
            await session.commit()
        return terminal_event
    finalization = await finalize_run(
        session,
        run_id,
        assistant_content=None,
        status="outcome_unknown",
        exit_code=run.exit_code,
        session_id=None,
        error_code="artifact_confirmation_failed",
        commit=commit,
    )
    return finalization.terminal_event


async def reconcile_orphaned_runs(
    session: AsyncSession, *, keep_run_ids: Collection[str] = (),
) -> list[Event]:
    statement = select(Run).where(Run.status.in_(ACTIVE_RUN_STATUSES)).order_by(Run.id)
    if keep_run_ids:
        statement = statement.where(Run.id.not_in(keep_run_ids))
    active_runs = list(await session.scalars(statement))
    terminal_events: list[Event] = []
    for run in active_runs:
        # Delivery recovery remains independent: a saved file is not evidence
        # that execution completed, and no worker reattaches this orphaned run.
        finalization = await finalize_run(
            session,
            run.id,
            assistant_content=None,
            status="outcome_unknown",
            exit_code=run.exit_code,
            session_id=None,
            error_code="backend_restarted",
        )
        terminal_events.append(finalization.terminal_event)
    return terminal_events


async def list_run_events(
    session: AsyncSession,
    run_id: str,
    *,
    after_seq: int,
    limit: int,
) -> RunEventPage | None:
    run = await session.get(Run, run_id)
    if run is None:
        return None

    result = await session.scalars(
        select(Event)
        .where(Event.run_id == run_id, Event.seq > after_seq)
        .order_by(Event.seq.asc())
        .limit(limit)
    )
    return RunEventPage(
        conversation_id=run.conversation_id,
        run_status=run.status,
        events=list(result),
    )


async def list_conversation_events(
    session: AsyncSession,
    conversation_id: str,
    *,
    offset: int,
    limit: int,
) -> list[Event] | None:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None or conversation.status == "deleted":
        return None

    result = await session.scalars(
        select(Event)
        .join(Run, Run.id == Event.run_id)
        .where(Run.conversation_id == conversation_id)
        .order_by(Event.id.asc())
        .offset(offset)
        .limit(limit)
    )
    return list(result)


async def list_conversations(
    session: AsyncSession,
    *,
    limit: int,
    offset: int,
    owner_id: str | None = None,
    standalone: bool = False,
) -> list[Conversation]:
    query = select(Conversation).where(Conversation.status != "deleted")
    if owner_id is not None:
        query = query.where(Conversation.owner_id == owner_id)
    if standalone:
        # Диалоги проектов показываются в «Моих проектах», а не в свободном чате.
        query = query.where(~exists().where(Project.conversation_id == Conversation.id))
    result = await session.scalars(
        query
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result)


async def get_active_run_ids(
    session: AsyncSession,
    conversation_ids: list[str],
) -> dict[str, str]:
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Run.conversation_id, Run.id).where(
            Run.conversation_id.in_(conversation_ids),
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
    )
    return {conversation_id: run_id for conversation_id, run_id in rows}


async def list_messages(
    session: AsyncSession,
    conversation_id: str,
) -> list[Message] | None:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None or conversation.status == "deleted":
        return None

    result = await session.scalars(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.sequence.asc())
    )
    return list(result)


async def delete_conversation(session: AsyncSession, conversation_id: str) -> str:
    """Мягкое удаление: диалог пропадает из списков. Возвращает deleted | not_found | busy."""
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None or conversation.status == "deleted":
        return "not_found"
    active_run = await session.scalar(
        select(Run.id).where(
            Run.conversation_id == conversation.id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
    )
    if active_run is not None:
        return "busy"
    conversation.status = "deleted"
    conversation.updated_at = datetime.now(UTC)
    await session.commit()
    return "deleted"
