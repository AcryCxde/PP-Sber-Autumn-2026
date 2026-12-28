import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from backend.db import Database
from backend.models import Artifact, ArtifactConfirmation, Conversation, Event, Message, Run
from backend.tests.databases import database_url
from backend.repository import (
    RunAcceptanceError,
    accept_run,
    append_artifact,
    append_event,
    create_request,
    finalize_run,
    list_run_events,
    mark_run_running,
    reconcile_orphaned_runs,
)


async def test_request_lifecycle_is_persisted(tmp_path) -> None:
    database = Database(database_url(tmp_path / "repository.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Persist me")

        async with database.session() as session:
            await mark_run_running(session, created.run_id)

        async with database.session() as session:
            finalization = await finalize_run(
                session,
                created.run_id,
                assistant_content="Persisted response",
                status="completed",
                exit_code=0,
                session_id="claude-session",
                duration_ms=200,
                cost_usd=0.5,
                turns=2,
            )

        async with database.session() as session:
            conversation = await session.get(Conversation, created.conversation_id)
            run = await session.get(Run, created.run_id)
            messages = list(
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == created.conversation_id)
                    .order_by(Message.sequence)
                )
            )

        assert conversation is not None
        assert conversation.claude_session_id == "claude-session"
        assert conversation.context_state == "active"
        assert conversation.next_message_seq == 2
        assert run is not None
        assert run.status == "completed"
        assert run.started_at is not None
        assert run.completed_at is not None
        assert run.exit_code == 0
        assert run.duration_ms == 200
        assert run.turns == 2
        assert float(run.cost_usd) == 0.5
        assert finalization.assistant_message is not None
        assert finalization.terminal_event.type == "run.completed"
        assert finalization.terminal_event.payload["assistant_message"]["content"] == "Persisted response"
        assert [(message.sequence, message.role, message.content) for message in messages] == [
            (1, "user", "Persist me"),
            (2, "assistant", "Persisted response"),
        ]
    finally:
        await database.dispose()


@pytest.mark.parametrize('rollback', [False, True])
async def test_diagnostic_finalization_rechecks_terminal_after_stale_read_or_rollback(tmp_path, rollback) -> None:
    database = Database(database_url(tmp_path / 'diagnostic-race.db'))
    await database.create_schema()
    try:
        async with database.session() as session:
            created = await create_request(session, 'request')
        async with database.session() as stale:
            await stale.get(Run, created.run_id)
            if rollback:
                await stale.rollback()
            async with database.session() as winner:
                first = await finalize_run(winner, created.run_id, assistant_content=None,
                    status='failed', exit_code=None, error_code='workflow_phase_invalid', diagnostic='safe diagnostic')
            repeated = await finalize_run(stale, created.run_id, assistant_content='must not persist',
                status='failed', exit_code=None, error_code='workflow_phase_invalid', diagnostic='duplicate diagnostic')
            assert repeated.terminal_event.id == first.terminal_event.id
            assert repeated.diagnostic_event is None
        async with database.session() as session:
            events = list(await session.scalars(select(Event).where(Event.run_id == created.run_id).order_by(Event.seq)))
            assert [e.type for e in events][-2:] == ['message.created', 'run.failed']
            assert sum(e.type == 'message.created' for e in events) == 1
            assert 'duplicate diagnostic' not in str([e.payload for e in events])
    finally:
        await database.dispose()


async def test_postgres_diagnostic_finalizer_waits_conversation_before_run(tmp_path) -> None:
    database = Database(database_url(tmp_path / 'diagnostic-locks.db'))
    if database.engine.dialect.name != 'postgresql':
        await database.dispose()
        pytest.skip('row lock ordering requires PostgreSQL')
    await database.create_schema()
    contender = None
    try:
        async with database.session() as session:
            created = await create_request(session, 'request')
        async def rejected():
            async with database.session() as session:
                return await finalize_run(session, created.run_id, assistant_content=None,
                    status='failed', exit_code=None, error_code='workflow_phase_invalid', diagnostic='safe diagnostic')
        async with database.session() as winner:
            await winner.scalar(select(Conversation).where(Conversation.id == created.conversation_id).with_for_update())
            contender = asyncio.create_task(rejected())
            # Contender must wait on Conversation, not hold Run while waiting.
            await asyncio.sleep(.1)
            assert not contender.done()
            first = await asyncio.wait_for(finalize_run(winner, created.run_id, assistant_content=None,
                status='failed', exit_code=None, error_code='workflow_phase_invalid'), timeout=3)
        repeated = await asyncio.wait_for(contender, timeout=3)
        assert repeated.terminal_event.id == first.terminal_event.id
        assert repeated.diagnostic_event is None
        async with database.session() as session:
            events = list(await session.scalars(select(Event).where(Event.run_id == created.run_id)))
            assert not any(e.type == 'message.created' for e in events)
            assert sum(e.type == 'run.failed' for e in events) == 1
    finally:
        if contender is not None and not contender.done():
            contender.cancel()
        await database.dispose()


async def test_multiple_runs_share_conversation_and_resume_session(tmp_path) -> None:
    database = Database(database_url(tmp_path / "multi-turn.db"))
    await database.create_schema()

    try:
        first_request_id = str(uuid4())
        async with database.session() as session:
            first = await accept_run(
                session,
                conversation_id=None,
                client_request_id=first_request_id,
                content="First turn",
            )

        async with database.session() as session:
            await mark_run_running(session, first.run_id)
            await finalize_run(
                session,
                first.run_id,
                assistant_content="First response",
                status="completed",
                exit_code=0,
                session_id="session-1",
            )

        second_request_id = str(uuid4())
        async with database.session() as session:
            second = await accept_run(
                session,
                conversation_id=first.conversation_id,
                client_request_id=second_request_id,
                content="Second turn",
            )

        assert second.conversation_id == first.conversation_id
        assert second.context_mode == "resume"
        assert second.resume_session_id == "session-1"

        async with database.session() as session:
            await mark_run_running(session, second.run_id)
            await finalize_run(
                session,
                second.run_id,
                assistant_content="Second response",
                status="completed",
                exit_code=0,
                session_id="session-1",
            )

        async with database.session() as session:
            conversations = list(await session.scalars(select(Conversation)))
            messages = list(
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == first.conversation_id)
                    .order_by(Message.sequence)
                )
            )

        assert len(conversations) == 1
        assert [(item.sequence, item.role, item.content) for item in messages] == [
            (1, "user", "First turn"),
            (2, "assistant", "First response"),
            (3, "user", "Second turn"),
            (4, "assistant", "Second response"),
        ]
    finally:
        await database.dispose()


async def test_explicit_context_reset_keeps_chat_and_starts_fresh_session(tmp_path) -> None:
    database = Database(database_url(tmp_path / "context-reset.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            first = await accept_run(
                session,
                conversation_id=None,
                client_request_id=str(uuid4()),
                content="Initial turn",
            )
        async with database.session() as session:
            await mark_run_running(session, first.run_id)
            await finalize_run(
                session,
                first.run_id,
                assistant_content="Initial response",
                status="completed",
                exit_code=0,
                session_id="old-session",
            )

        async with database.session() as session:
            reset = await accept_run(
                session,
                conversation_id=first.conversation_id,
                client_request_id=str(uuid4()),
                content="Start fresh",
                requested_context_mode="reset",
            )

        assert reset.context_mode == "reset"
        assert reset.resume_session_id == "old-session"
        assert reset.reset_event is None

        async with database.session() as session:
            conversation = await session.get(Conversation, first.conversation_id)
            assert conversation.claude_session_id == "old-session"
            await mark_run_running(session, reset.run_id)

        async with database.session() as session:
            conversation = await session.get(Conversation, first.conversation_id)
            messages = list(
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == first.conversation_id)
                    .order_by(Message.sequence)
                )
            )

        assert conversation is not None
        assert conversation.claude_session_id is None
        assert conversation.context_state == "reset"
        assert [(item.sequence, item.role, item.kind) for item in messages] == [
            (1, "user", "text"),
            (2, "assistant", "text"),
            (3, "user", "text"),
            (4, "system", "context_reset"),
        ]
    finally:
        await database.dispose()


async def test_run_acceptance_is_idempotent_and_rejects_busy_conversation(tmp_path) -> None:
    database = Database(database_url(tmp_path / "acceptance.db"))
    await database.create_schema()

    try:
        request_id = str(uuid4())
        async with database.session() as session:
            first = await accept_run(
                session,
                conversation_id=None,
                client_request_id=request_id,
                content="Create once",
            )

        async with database.session() as session:
            replay = await accept_run(
                session,
                conversation_id=None,
                client_request_id=request_id,
                content="Create once",
            )

        assert replay.run_id == first.run_id
        assert replay.conversation_id == first.conversation_id
        assert replay.idempotent_replay is True

        async with database.session() as session:
            with pytest.raises(RunAcceptanceError) as error:
                await accept_run(
                    session,
                    conversation_id=first.conversation_id,
                    client_request_id=str(uuid4()),
                    content="Parallel turn",
                )
        assert error.value.code == "conversation_busy"
    finally:
        await database.dispose()


async def test_concurrent_duplicate_client_request_is_idempotent(tmp_path) -> None:
    database = Database(database_url(tmp_path / "concurrent-idempotency.db"))
    await database.create_schema()

    try:
        request_id = str(uuid4())

        async def accept() -> tuple[str, str, bool]:
            async with database.session() as session:
                accepted = await accept_run(
                    session,
                    conversation_id=None,
                    client_request_id=request_id,
                    content="Same request",
                )
                return (
                    accepted.conversation_id,
                    accepted.run_id,
                    accepted.idempotent_replay,
                )

        first, second = await asyncio.gather(accept(), accept())
        assert first[:2] == second[:2]
        assert sorted([first[2], second[2]]) == [False, True]

        async with database.session() as session:
            assert len(list(await session.scalars(select(Conversation)))) == 1
            assert len(list(await session.scalars(select(Run)))) == 1
    finally:
        await database.dispose()


async def test_events_are_append_only_and_paginated_by_sequence(tmp_path) -> None:
    database = Database(database_url(tmp_path / "events.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Stream events")

        async with database.session() as session:
            first = await append_event(
                session,
                created.run_id,
                {"type": "message.created", "schema_version": 1, "content": "one"},
            )

        async with database.session() as session:
            second = await append_event(
                session,
                created.run_id,
                {"type": "message.created", "schema_version": 1, "content": "two"},
            )

        assert (first.seq, second.seq) == (2, 3)

        async with database.session() as session:
            page = await list_run_events(
                session,
                created.run_id,
                after_seq=1,
                limit=10,
            )

        assert page is not None
        assert page.conversation_id == created.conversation_id
        assert [event.seq for event in page.events] == [2, 3]

        async with database.session() as session:
            session.add(
                Event(
                    run_id=created.run_id,
                    seq=3,
                    type="message",
                    payload={"schema_version": 1, "content": "duplicate"},
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await database.dispose()


async def test_concurrent_event_appends_allocate_unique_sequences(tmp_path) -> None:
    database = Database(database_url(tmp_path / "concurrent-events.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Concurrent stream")

        async def append(index: int) -> Event:
            async with database.session() as session:
                return await append_event(
                    session,
                    created.run_id,
                    {
                        "type": "message.created",
                        "schema_version": 1,
                        "content": str(index),
                    },
                )

        events = await asyncio.gather(*(append(index) for index in range(20)))
        assert sorted(event.seq for event in events) == list(range(2, 22))
    finally:
        await database.dispose()


async def test_terminal_event_is_last_and_rejects_late_append(tmp_path) -> None:
    database = Database(database_url(tmp_path / "terminal.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Finish once")
        async with database.session() as session:
            await mark_run_running(session, created.run_id)
            finalization = await finalize_run(
                session,
                created.run_id,
                assistant_content="Done",
                status="completed",
                exit_code=0,
                session_id="session-1",
            )
        async with database.session() as session:
            with pytest.raises(ValueError, match="already terminal"):
                await append_event(
                    session,
                    created.run_id,
                    {
                        "type": "message.created",
                        "schema_version": 1,
                        "content": "late",
                    },
                )
        async with database.session() as session:
            events = list(
                await session.scalars(
                    select(Event)
                    .where(Event.run_id == created.run_id)
                    .order_by(Event.seq)
                )
            )
        assert events[-1].id == finalization.terminal_event.id
        assert events[-1].type == "run.completed"
    finally:
        await database.dispose()


async def test_reconcile_orphaned_runs_keeps_retryable_artifact_confirmation(tmp_path) -> None:
    database = Database(database_url(tmp_path / "orphaned-confirmation.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Interrupted")
        async with database.session() as session:
            await mark_run_running(session, created.run_id)
            session.add(ArtifactConfirmation(
                run_id=created.run_id,
                project_id="project-1",
                transport_run_id=created.run_id,
                artifact_id="artifact-1",
                source_event_seq=1,
                version_id="v1",
                receipt={"artifact_id": "artifact-1", "version_id": "v1", "size_bytes": 1,
                         "download": "/artifact"},
                sha256="a" * 64,
                size_bytes=1,
                status="pending",
            ))
            await session.commit()
        async with database.session() as session:
            events = await reconcile_orphaned_runs(session)
            assert len(events) == 1
            assert events[0].payload["error_code"] == "backend_restarted"
        async with database.session() as session:
            run = await session.get(Run, created.run_id)
            assert run is not None and run.status == "outcome_unknown"
            confirmation = await session.scalar(
                select(ArtifactConfirmation).where(ArtifactConfirmation.run_id == created.run_id)
            )
            assert confirmation is not None and confirmation.status == "pending"
    finally:
        await database.dispose()


async def test_reconcile_orphaned_runs_is_idempotent(tmp_path) -> None:
    database = Database(database_url(tmp_path / "orphaned.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Interrupted")
        async with database.session() as session:
            await mark_run_running(session, created.run_id)
        async with database.session() as session:
            first = await reconcile_orphaned_runs(session)
        async with database.session() as session:
            second = await reconcile_orphaned_runs(session)
            run = await session.get(Run, created.run_id)
            conversation = await session.get(Conversation, created.conversation_id)
            terminal_events = list(
                await session.scalars(
                    select(Event).where(
                        Event.run_id == created.run_id,
                        Event.type == "run.outcome_unknown",
                    )
                )
            )

        assert len(first) == 1
        assert second == []
        assert run is not None and run.status == "outcome_unknown"
        assert conversation is not None
        assert conversation.context_state == "unavailable"
        assert conversation.claude_session_id is None
        assert len(terminal_events) == 1
        assert terminal_events[0].payload["error_code"] == "backend_restarted"
    finally:
        await database.dispose()


async def test_foreign_keys_cascade_history(tmp_path) -> None:
    database = Database(database_url(tmp_path / "foreign-keys.db"))
    await database.create_schema()

    try:
        async with database.session() as session:
            created = await create_request(session, "Delete me")

        async with database.session() as session:
            stored_event = await append_event(
                session,
                created.run_id,
                {"type": "message.created", "schema_version": 1, "content": "delete"},
            )

        async with database.session() as session:
            await session.execute(
                delete(Conversation).where(Conversation.id == created.conversation_id)
            )
            await session.commit()

        async with database.session() as session:
            assert await session.get(Run, created.run_id) is None
            assert await session.get(Message, created.message_id) is None
            assert await session.get(Event, stored_event.id) is None
    finally:
        await database.dispose()


async def test_agent_output_with_nul_is_stored(tmp_path) -> None:
    # Postgres отвергает NUL в тексте; файл агента с таким байтом не должен ронять запуск.
    database = Database(database_url(tmp_path / "nul.db"))
    await database.create_schema()
    try:
        async with database.session() as session:
            created = await create_request(session, "Файл")
        async with database.session() as session:
            await append_artifact(
                session, created.run_id, path="data.bin", content="a\x00b",
                size_bytes=3, truncated=False, num_lines=1,
            )
        async with database.session() as session:
            assert await session.scalar(select(Artifact.content)) == "a�b"
    finally:
        await database.dispose()
