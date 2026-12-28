"""Оболочка вокруг долгоживущего клиента SDK: читатель сообщений, команды, heartbeat,
сторож PreToolUse и развилки AskUserQuestion. Решения принимает чистый `turn`.

Всё выполняется в одном цикле событий; состояние меняется без `await` между чтением и записью,
поэтому блокировки не нужны. `to_thread` для git commit допустим, потому что на это время
состояние `Committing` не принимает новых ходов.

Порядок записи: при закрытии хода commit → события → `state.json`, при открытии хода —
`state.json` → `query`; команда подтверждается в inbox после записи `state.json`.
"""

import asyncio
import errno
import os
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from enum import IntEnum
from pathlib import Path
from typing import Any, Protocol, assert_never, final

from claude_agent_sdk import (
    HookContext,
    HookInput,
    Message,
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)
from claude_agent_sdk.types import SyncHookJSONOutput

from ctrunner.checkpoint import CheckpointError, CheckpointFailure, FileFact, checkpoint_payload
from ctrunner.diag import diag
from ctrunner.eventlog import Event
from ctrunner.guard import Allow, Deny, Policy, Verdict, check
from ctrunner.health import write_health
from ctrunner.inbox import Inbox
from ctrunner.liveness import Health, Phase, assess
from ctrunner.prompt import turn_started_payload
from ctrunner.protocol import (
    EventKind,
    ForkAnswerCmd,
    JsonValue,
    MessageCmd,
    OutputSpec,
    StopCmd,
    question_texts,
)
from ctrunner.recovery import (
    CLEAN,
    Clean,
    Continue,
    Finalize,
    GiveUp,
    Recovery,
    continuation_prompt,
)
from ctrunner.redact import Redactor
from ctrunner.sdkevents import normalize, session_id_of, to_json
from ctrunner.state import OpenTurn, PersistedState, is_session_id
from ctrunner.team import TrustedAgent
from ctrunner.turn import (
    Commit,
    Committing,
    Effect,
    Halted,
    Idle,
    SendPrompt,
    TurnDone,
    TurnFailedFx,
    TurnState,
    Working,
    next_queued,
    on_command,
    on_commit_failed,
    on_committed,
    on_fork_closed,
    on_fork_open,
    on_message,
)


class EventSink(Protocol):
    def append(self, kind: EventKind, turn_id: str | None, payload: JsonValue) -> Event: ...


class SdkClient(Protocol):
    async def query(self, prompt: str) -> None: ...

    def receive_messages(self) -> AsyncIterator[Message]: ...


class Exit(IntEnum):
    STOPPED = 0
    CRASHED = 1  # Docker перезапустит контейнер
    RECONFIGURE = 2  # clean idle boundary; no query has been sent for queued command


class ReconfigureClient(Exception):
    """The next command needs a new initialized SDK client, not hot reload."""


def _realpath(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _new_id() -> str:
    return uuid.uuid4().hex


def _no_questions(turn_id: str) -> Sequence[str]:
    return ()


def _no_facts(sha: str) -> Mapping[str, FileFact]:
    return {}


@final
class Session:
    def __init__(  # noqa: PLR0913 — зависимости оболочки передаются явно
        self,
        *,
        log: EventSink,
        redactor: Redactor,
        inbox: Inbox,
        policy: Policy,
        health_file: Path,
        stall_after_s: float,
        state: PersistedState,
        save_state: Callable[[PersistedState], None],
        commit: Callable[[str], str],
        turn_kinds: Callable[[str], frozenset[EventKind]],
        open_questions: Callable[[str], Sequence[str]] = _no_questions,
        file_facts: Callable[[str], Mapping[str, FileFact]] = _no_facts,
        poll_s: float = 1.0,
        heartbeat_s: float = 10.0,
        project_dir: Path | None = None,
        resolve: Callable[[Path], Path] = _realpath,
        independent_review: Callable[[MessageCmd, str | None], Awaitable[dict[str, JsonValue]]]
        | None = None,
    ) -> None:
        self._log = log
        self._redactor = redactor
        self._inbox = inbox
        self._policy = policy
        self._health_file = health_file
        self._stall_after_s = stall_after_s
        self._poll_s = poll_s
        self._heartbeat_s = heartbeat_s
        self._project_dir = project_dir or Path.cwd()
        self._resolve = resolve
        self._saved = state
        self._save_state = save_state
        self._commit_turn = commit
        self._turn_kinds = turn_kinds
        self._open_questions = open_questions
        self._file_facts = file_facts
        self._session_id = state.session_id
        self._last_sha = state.last_sha
        # Попытка автопродолжения относится к конкретному ходу: у нового хода счёт с нуля.
        self._resumed: tuple[str, int] | None = (
            (state.open_turn.turn_id, state.autoresume_count) if state.open_turn else None
        )
        self._state: TurnState = Idle(queue=state.queue)
        self._forks: dict[str, asyncio.Future[dict[str, str]]] = {}
        self._fork_questions: dict[str, tuple[str, ...]] = {}
        self._progress_mono = time.monotonic()
        self._progress_wall = time.time()
        self._stop = asyncio.Event()
        self._fatal: BaseException | None = None
        self._fatal_set = asyncio.Event()
        self._client_agents = self.initial_agents()
        self._independent_review = independent_review

    def initial_agents(self) -> tuple[TrustedAgent, ...]:
        """Roster for the first pending command, fixed until an explicit idle boundary."""
        command = (
            self._saved.open_turn.cmd
            if self._saved.open_turn
            else next(iter(self._saved.queue), None)
        )
        return (
            () if command is None or command.review_snapshot is not None else command.trusted_agents
        )

    def reconfiguration_state(self) -> PersistedState:
        return self._snapshot()

    def _ensure_client_roster(self) -> None:
        if (
            isinstance(self._state, Working)
            and self._state.cmd.trusted_agents != self._client_agents
        ):
            # This command has not emitted TURN_STARTED or queried the SDK yet.
            self._state = Idle((self._state.cmd, *self._state.queue))
            self._save()
            raise ReconfigureClient()

    # --- жизненный цикл -------------------------------------------------------------------

    async def run(self, client: SdkClient, recovery: Recovery = CLEAN) -> Exit:
        await self._ack_redelivered()
        try:
            await self._recover(client, recovery)
        except ReconfigureClient:
            return Exit.RECONFIGURE
        tasks = [
            asyncio.create_task(self._read(client)),
            asyncio.create_task(self._commands(client)),
            asyncio.create_task(self._heartbeat()),
            asyncio.create_task(self._wait_stop()),
            asyncio.create_task(self._wait_fatal()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            for fork in self._forks.values():
                fork.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        errors = [e for t in done if (e := t.exception()) is not None]
        if errors:
            if all(isinstance(error, ReconfigureClient) for error in errors):
                return Exit.RECONFIGURE
            return self.crash(errors[0])
        if any(t.result() is Exit.CRASHED for t in done):
            return self.crash(None)
        self._write_health()
        return Exit.STOPPED

    def request_stop(self) -> None:
        """SIGTERM от `docker stop`."""
        self._stop.set()

    def crash(self, error: BaseException | None) -> Exit:
        """Процессная граница: зафиксировать отказ (best-effort) и выйти с ненулевым кодом."""
        reason = "sdk_crashed"
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            reason = "disk_full"
        detail = "".join(traceback.format_exception(error)) if error is not None else None
        diag("runner_crashed", reason=reason, traceback=self._redactor.apply(detail))
        try:
            write_health(self._health_file, Phase.FAILED, Health.CRASHED, self._progress_wall)
        except OSError as health_error:
            diag("health_write_failed", error=health_error.strerror)
        try:
            # `fatal`: процесс падает, и после рестарта ход может продолжиться — исход ещё не итог.
            payload: dict[str, JsonValue] = {"reason": reason, "fatal": True}
            self._log.append(EventKind.TURN_FAILED, self._turn_id(), payload)
        except OSError as log_error:
            diag("event_write_failed", kind=EventKind.TURN_FAILED.value, error=log_error.strerror)
        return Exit.CRASHED

    def sdk_stderr(self, line: str) -> None:
        print(self._redactor.text(line), file=sys.stderr)

    # --- восстановление -------------------------------------------------------------------

    async def _ack_redelivered(self) -> None:
        """Команды, попавшие в state до рестарта, но не подтверждённые в inbox, подтверждаются
        до старта хода: иначе уже завершившийся ход вернул бы их в обработку как новые."""
        persisted = {c.id for c in self._saved.queue}
        if self._saved.open_turn is not None:
            persisted.add(self._saved.open_turn.cmd.id)
        for delivery in await asyncio.to_thread(self._inbox.peek):
            if delivery.command.id in persisted:
                self._inbox.ack(delivery)

    async def _recover(self, client: SdkClient, recovery: Recovery) -> None:
        """Исключение уходит процессной границе `main.run` и превращается в `crash`."""
        match recovery:
            case Clean():
                await self._start_queued(client)
            case Finalize(turn_id=turn_id, sha=sha):
                logged = self._turn_kinds(turn_id)
                if EventKind.CHECKPOINT not in logged:
                    facts = await asyncio.to_thread(self._facts_of, sha)
                    self._log.append(EventKind.CHECKPOINT, turn_id, checkpoint_payload(sha, facts))
                if EventKind.TURN_COMPLETED not in logged:
                    self._log.append(EventKind.TURN_COMPLETED, turn_id, {})
                self._last_sha = sha
                self._save()  # state закрывается после событий
                await self._start_queued(client)
            case Continue() as step:
                # До turn_interrupted: он помечает forks перенесёнными.
                asked = self._open_questions(step.turn_id)
                self._touch()
                self._resumed = (step.turn_id, step.attempt)
                self._state = Working(step.turn_id, step.cmd, frozenset(), 0, self._state.queue)
                self._save()  # открытый ход и счётчик попыток durable до query
                self._log.append(EventKind.TURN_INTERRUPTED, step.turn_id, {})
                attempt: dict[str, JsonValue] = {"attempt": step.attempt, "mode": step.mode.value}
                self._log.append(EventKind.TURN_RESUMED, step.turn_id, attempt)
                await client.query(continuation_prompt(step, asked))
            case GiveUp(turn_id=turn_id):
                # Падение между событиями и записью state повторит этот путь: журнал не удваивается.
                if EventKind.TURN_FAILED not in self._turn_kinds(turn_id):
                    if (
                        self._saved.open_turn is not None
                        and self._saved.open_turn.cmd.review_snapshot is not None
                        and EventKind.TURN_STARTED not in self._turn_kinds(turn_id)
                    ):
                        self._log.append(EventKind.TURN_STARTED, turn_id, {})
                    self._log.append(EventKind.TURN_INTERRUPTED, turn_id, {})
                    self._log.append(EventKind.TURN_FAILED, turn_id, {"reason": "resume_limit"})
                self._state = Halted(self._state.queue)
                self._save()
            case _:
                assert_never(recovery)

    # --- задачи ---------------------------------------------------------------------------

    async def _read(self, client: SdkClient) -> Exit:
        async for msg in client.receive_messages():
            self._touch()
            if isinstance(self._state, Working) and self._state.cmd.review_snapshot is not None:
                continue  # writer events do not belong to the isolated review turn
            next_state, effects = on_message(self._state, msg)
            payload = normalize(msg)
            if payload is not None:
                if (isinstance(self._state, Working) and self._state.cmd.comparison_result
                        and payload.get("type") == "result"):
                    payload["comparison_terminal"] = isinstance(next_state, Committing) or any(
                        isinstance(effect, TurnFailedFx) for effect in effects
                    )
                self._log.append(EventKind.SDK, self._turn_id(), payload)
            sid = session_id_of(msg)
            if sid is not None and is_session_id(sid):
                self._session_id = sid
            self._state = next_state
            await self._apply(client, effects)
            self._save()
        return Exit.CRASHED  # поток SDK не заканчивается, пока жив процесс CLI

    async def _commands(self, client: SdkClient) -> Exit:
        while True:
            for delivery in await asyncio.to_thread(self._inbox.peek):
                cmd = delivery.command
                match cmd:
                    case MessageCmd():
                        self._state, effects = on_command(self._state, cmd)
                        self._save()  # команда durable (в очереди или как открытый ход) до ack
                        self._inbox.ack(delivery)
                        await self._apply(client, effects)
                    case ForkAnswerCmd():
                        self._inbox.ack(delivery)
                        self._answer(cmd)
                    case StopCmd():
                        self._inbox.ack(delivery)
                        return Exit.STOPPED
                    case _:
                        assert_never(cmd)
            await asyncio.sleep(self._poll_s)

    async def _heartbeat(self) -> Exit:
        while True:
            self._write_health()
            await asyncio.sleep(self._heartbeat_s)

    async def _wait_stop(self) -> Exit:
        await self._stop.wait()
        return Exit.STOPPED

    async def _wait_fatal(self) -> Exit:
        await self._fatal_set.wait()
        if self._fatal is not None:
            raise self._fatal
        return Exit.CRASHED

    # --- эффекты --------------------------------------------------------------------------

    async def _apply(self, client: SdkClient, effects: tuple[Effect, ...]) -> None:
        for effect in effects:
            match effect:
                case SendPrompt(turn_id=turn_id, text=text):
                    if (
                        isinstance(self._state, Working)
                        and self._state.cmd.review_snapshot is not None
                    ):
                        await self._review(turn_id)
                        await self._start_queued(client)
                        continue
                    self._ensure_client_roster()
                    self._touch()
                    self._save()  # открытый ход durable до query
                    self._log.append(EventKind.TURN_STARTED, turn_id, self._started(text))
                    await client.query(text)
                case Commit(turn_id=turn_id):
                    await self._commit(client, turn_id)
                case TurnDone(turn_id=turn_id):
                    self._log.append(EventKind.TURN_COMPLETED, turn_id, {})
                    self._save()  # state закрывается после событий
                    await self._start_queued(client)
                case TurnFailedFx(turn_id=turn_id, reason=reason):
                    self._log.append(EventKind.TURN_FAILED, turn_id, {"reason": reason})
                    self._save()
                    await self._start_queued(client)
                case _:
                    assert_never(effect)

    async def _review(self, turn_id: str) -> None:
        if not isinstance(self._state, Working):
            raise RuntimeError("review requires active command")
        command = self._state.cmd
        self._save()  # paid attempt durable before the isolated query
        self._log.append(EventKind.TURN_STARTED, turn_id, {})
        try:
            if self._independent_review is None:
                raise ValueError("independent reviewer unavailable")
            receipt = await self._independent_review(command, self._session_id)
        except (ValueError, OSError, TimeoutError):
            self._log.append(EventKind.TURN_FAILED, turn_id, {"reason": "result_error"})
        else:
            self._log.append(EventKind.REVIEW_COMPLETED, turn_id, receipt)
            self._log.append(EventKind.TURN_COMPLETED, turn_id, {})
        if not isinstance(self._state, Working):
            raise RuntimeError("review state changed unexpectedly")
        self._state = Idle(self._state.queue)
        self._save()

    def _started(self, prompt: str) -> dict[str, JsonValue]:
        # `SendPrompt` рождается вместе с `Working`: команда хода уже в состоянии.
        if not isinstance(self._state, Working):
            raise RuntimeError(f"expected Working, got {type(self._state).__name__}")
        payload = turn_started_payload(prompt, self._state.cmd)
        if self._state.cmd.trusted_agents:
            payload["trusted_agents"] = [a.to_json() for a in self._state.cmd.trusted_agents]
        return payload

    async def _start_queued(self, client: SdkClient) -> None:
        if isinstance(self._state, Idle):
            self._state, effects = next_queued(self._state)
            await self._apply(client, effects)

    async def _commit(self, client: SdkClient, turn_id: str) -> None:
        self._touch()
        try:
            output = self._committing().cmd.output
            if output is not None:
                await asyncio.to_thread(self._validate_output, output)
            sha = await asyncio.to_thread(self._commit_turn, turn_id)
        except CheckpointError as error:
            detail = self._redactor.text(error.detail)
            diag("checkpoint_failed", reason=error.failure.value, detail=detail)
            self._state, effects = on_commit_failed(self._committing(), error.failure.value)
        else:
            facts = await asyncio.to_thread(self._facts_of, sha)
            self._log.append(EventKind.CHECKPOINT, turn_id, checkpoint_payload(sha, facts))
            self._last_sha = sha
            self._state, effects = on_committed(self._committing())
        await self._apply(client, effects)

    def _validate_output(self, output: OutputSpec) -> None:
        project_root = self._resolve(self._project_dir)
        canonical = self._resolve(project_root / output.canonical_path)
        exported = self._resolve(project_root / output.export_path)
        try:
            if canonical.parent.parent != project_root or exported.parent.parent != project_root:
                raise ValueError("unsafe_output_path")
            if not canonical.is_file() or canonical.is_symlink():
                raise ValueError("canonical_missing")
            if not exported.is_file() or exported.is_symlink():
                raise ValueError("docx_missing")
            source = canonical.read_bytes()
            if not source or len(source) > 2 * 1024 * 1024 or b"\x00" in source:
                raise ValueError("canonical_invalid")
            source.decode("utf-8")
            if exported.stat().st_size > 20 * 1024 * 1024:
                raise ValueError("docx_too_large")
            completed = subprocess.run(  # noqa: S603 — fixed tool; paths passed as argv
                [
                    "/usr/local/bin/ctrunner-docx",
                    "validate",
                    "--input",
                    output.canonical_path,
                    "--output",
                    output.export_path,
                ],
                cwd=project_root,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if completed.returncode != 0:
                raise ValueError("docx_invalid")
        except (OSError, UnicodeError, subprocess.SubprocessError, ValueError) as error:
            raise CheckpointError(CheckpointFailure.FAILED, f"output_contract:{error}") from error

    def _facts_of(self, sha: str) -> Mapping[str, FileFact]:
        """Размер и sha256 файлов коммита. Не прочиталось — события артефактов уйдут без них."""
        try:
            return self._file_facts(sha)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            diag("file_facts_failed", error=type(error).__name__)
            return {}

    def _committing(self) -> Committing:
        # Пока идёт commit, состояние меняют только очередь команд и ничего больше.
        if not isinstance(self._state, Committing):
            raise RuntimeError(f"expected Committing, got {type(self._state).__name__}")
        return self._state

    def _snapshot(self) -> PersistedState:
        open_turn = _open_turn(self._state)
        return PersistedState(
            session_id=self._session_id,
            open_turn=open_turn,
            last_sha=self._last_sha,
            autoresume_count=self._attempt_of(open_turn),
            queue=self._state.queue,
        )

    def _attempt_of(self, open_turn: OpenTurn | None) -> int:
        if open_turn is None or self._resumed is None or self._resumed[0] != open_turn.turn_id:
            return 0
        return self._resumed[1]

    def _save(self) -> None:
        """Пишет только изменившееся: потоковые сообщения не должны давать fsync на каждый токен."""
        snapshot = self._snapshot()
        if snapshot != self._saved:
            self._save_state(snapshot)
            self._saved = snapshot

    def fork_questions(self, fork_id: str) -> tuple[str, ...] | None:
        """Тексты вопросов открытой развилки; `None` — такой развилки нет или она закрыта."""
        fork = self._forks.get(fork_id)
        if fork is None or fork.done():
            return None
        return self._fork_questions.get(fork_id)

    def _answer(self, cmd: ForkAnswerCmd) -> None:
        fork = self._forks.get(cmd.fork_id)
        if fork is None or fork.done():
            diag("fork_answer_dropped", fork_id=cmd.fork_id, command_id=cmd.id)
            return
        fork.set_result(cmd.answers)

    # --- обратные вызовы SDK --------------------------------------------------------------

    async def pre_tool_use(
        self, hook_input: HookInput, tool_use_id: str | None, context: HookContext
    ) -> SyncHookJSONOutput:
        self._touch()
        if hook_input["hook_event_name"] != "PreToolUse":
            return {}
        verdict = self._verdict(
            hook_input["tool_name"], hook_input["tool_input"], hook_input["cwd"]
        )
        match verdict:
            case Allow():
                return {}
            case Deny(path=path, reason=reason):
                payload: dict[str, JsonValue] = {
                    "tool": hook_input["tool_name"],
                    "path": path,
                    "agent_id": hook_input.get("agent_id"),
                }
                self._record(EventKind.ACCESS_DENIED, payload)
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            case _:
                assert_never(verdict)

    def _preparation_denied(self, tool: str) -> bool:
        # The command is durable before query, including fork answers and recovery.
        # A closed allowlist also rejects MCP, custom tools and delegated execution.
        state = self._state
        if not isinstance(state, Working | Committing):
            return False
        allowed = {
            "analysis_only": {"Read", "Glob", "Grep"},
            "read_only_preparation": {"Read", "Glob", "Grep", "AskUserQuestion"},
            "read_only_business": {"Read", "Glob", "Grep", "Agent", "Task"},
            "write_business": {"Read", "Glob", "Grep", "Agent", "Task", "Write"},
        }.get(state.cmd.tool_policy or "")
        return allowed is not None and tool not in allowed

    def _verdict(self, tool: str, tool_input: dict[str, Any], cwd: str) -> Verdict:
        if self._preparation_denied(tool):
            return Deny("?", "инструмент запрещён политикой текущей фазы подготовки")
        try:
            state = self._state
            if (
                isinstance(state, Working | Committing)
                and state.cmd.tool_policy == "write_business"
                and tool == "Write"
            ):
                raw = tool_input.get("file_path")
                if not isinstance(raw, str) or state.cmd.business_output_path is None:
                    return Deny("?", "не указан путь результата")
                target = self._resolve(Path(cwd) / raw)
                lexical = self._resolve(self._project_dir) / state.cmd.business_output_path
                canonical = self._resolve(lexical)
                # Even an in-project symlink must not redirect a canonical write
                # onto another private file. The result path itself is pinned.
                if target != canonical or canonical != lexical:
                    return Deny("?", "запись разрешена только в файл результата")
            return check(tool, tool_input, Path(cwd), self._policy, self._resolve)
        except Exception as error:  # сбой сторожа не должен пропускать вызов
            return Deny("?", f"сторож не смог проверить вызов: {type(error).__name__}")

    async def can_use_tool(
        self, tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        self._touch()
        if self._preparation_denied(tool_name):
            return PermissionResultDeny(
                message="инструмент запрещён политикой текущей фазы подготовки"
            )
        state = self._state
        if (
            isinstance(state, Working | Committing)
            and state.cmd.tool_policy == "write_business"
            and tool_name == "Write"
        ):
            verdict = self._verdict(tool_name, tool_input, str(self._project_dir))
            if isinstance(verdict, Deny):
                return PermissionResultDeny(message=verdict.reason)
        if tool_name != "AskUserQuestion":
            return PermissionResultAllow()
        fork_id = _new_id()
        fork: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()
        questions = to_json(tool_input.get("questions", []))
        self._forks[fork_id] = fork
        self._fork_questions[fork_id] = question_texts(questions)  # до записи: ответ не опередит
        self._fork_opened()
        try:
            self._record(EventKind.FORK_QUESTION, {"fork_id": fork_id, "questions": questions})
            answers = await fork  # без таймаута: человек думает, это не зависание
        finally:
            del self._forks[fork_id]
            del self._fork_questions[fork_id]
            self._fork_closed()
        self._touch()
        answered: dict[str, JsonValue] = {"fork_id": fork_id, "answers": {**answers}}
        self._record(EventKind.FORK_ANSWERED, answered)
        return PermissionResultAllow(updated_input={**tool_input, "answers": answers})

    # --- вспомогательное ------------------------------------------------------------------

    def _record(self, kind: EventKind, payload: JsonValue) -> None:
        """Запись из обратного вызова SDK: ошибку диска нельзя вернуть в SDK, она роняет runner."""
        try:
            self._log.append(kind, self._turn_id(), payload)
        except OSError as error:
            if self._fatal is None:
                self._fatal = error
                self._fatal_set.set()

    def _fork_opened(self) -> None:
        if isinstance(self._state, Working):
            self._state = on_fork_open(self._state)

    def _fork_closed(self) -> None:
        # Развилка могла открыться вне хода (Idle) и тогда не учитывалась.
        if isinstance(self._state, Working) and self._state.forks > 0:
            self._state = on_fork_closed(self._state)

    def _turn_id(self) -> str | None:
        state = self._state
        return state.turn_id if isinstance(state, Working | Committing) else None

    def _touch(self) -> None:
        self._progress_mono = time.monotonic()
        self._progress_wall = time.time()

    def _write_health(self) -> None:
        phase = self._state.phase
        health = assess(
            phase,
            last_progress_at=self._progress_mono,
            now=time.monotonic(),
            stall_after_s=self._stall_after_s,
        )
        write_health(self._health_file, phase, health, self._progress_wall)


def _open_turn(state: TurnState) -> OpenTurn | None:
    match state:
        case Working() | Committing():
            return OpenTurn(state.turn_id, state.cmd)
        case Idle() | Halted():
            return None
        case _:
            assert_never(state)
