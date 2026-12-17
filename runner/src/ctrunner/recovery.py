"""Планировщик восстановления: что делать с ходом, застигнутым рестартом. Без ввода-вывода."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, assert_never, final

from ctrunner.checkpoint import Head
from ctrunner.prompt import task_prompt
from ctrunner.protocol import MessageCmd
from ctrunner.state import PersistedState

MAX_AUTORESUME: Final = 3


class ResumeMode(StrEnum):
    RESUME = "resume"  # SDK-сессия продолжается по session_id
    FRESH = "fresh"  # транскрипта нет: новая сессия, задача повторяется


@final
@dataclass(frozen=True, slots=True)
class Clean:
    """Прерванного хода нет."""


@final
@dataclass(frozen=True, slots=True)
class Finalize:
    """Commit хода успел, не успели события и state: ход завершён, повторять нельзя."""

    turn_id: str
    sha: str


@final
@dataclass(frozen=True, slots=True)
class Continue:
    turn_id: str
    cmd: MessageCmd
    attempt: int
    mode: ResumeMode


@final
@dataclass(frozen=True, slots=True)
class GiveUp:
    """Лимит автопродолжений исчерпан: ход провален, дальше решает человек."""

    turn_id: str


type Recovery = Clean | Finalize | Continue | GiveUp

CLEAN: Final = Clean()


def plan(state: PersistedState, head: Head, *, resumable: bool) -> Recovery:
    turn = state.open_turn
    if turn is None:
        return CLEAN
    if turn.cmd.review_snapshot is not None:
        return GiveUp(turn.turn_id)  # unknown paid outcome: never automatically repeat a review
    if head.turn_id == turn.turn_id:
        return Finalize(turn.turn_id, head.sha)
    if state.autoresume_count >= MAX_AUTORESUME:
        return GiveUp(turn.turn_id)
    mode = ResumeMode.RESUME if resumable else ResumeMode.FRESH
    return Continue(turn.turn_id, turn.cmd, state.autoresume_count + 1, mode)


def continuation_prompt(step: Continue, asked: Sequence[str] = ()) -> str:
    """Задача повторяется целиком в обоих режимах: модель могла не успеть её увидеть.
    `asked` — вопросы пользователю, оставшиеся без ответа в момент падения."""
    match step.mode:
        case ResumeMode.RESUME:
            preface = "Работа над задачей прервана перезапуском контейнера."
        case ResumeMode.FRESH:
            preface = (
                "Работа над задачей прервана перезапуском контейнера, "
                "контекст прежней сессии потерян."
            )
        case _:
            assert_never(step.mode)
    return (
        f"{preface} Сначала проверь `git status` и `git diff`: часть работы уже сделана, "
        f"не повторяй её.\n\nЗадача:\n{task_prompt(step.cmd)}{_unanswered_block(asked)}"
    )


def _unanswered_block(asked: Sequence[str]) -> str:
    if not asked:
        return ""
    listed = "\n".join(f"- {' '.join(question.split())}" for question in asked)
    return (
        "\n\nПеред прерыванием ты задал пользователю вопросы через AskUserQuestion, "
        f"ответ получен не был:\n{listed}\n"
        "Задай эти вопросы заново через AskUserQuestion и дождись ответа, прежде чем продолжать."
    )
