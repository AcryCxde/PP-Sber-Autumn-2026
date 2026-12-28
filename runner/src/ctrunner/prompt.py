"""Промпт хода и запись о начале хода из команды `message`. Без ввода-вывода."""

import re
from typing import Final

from ctrunner.protocol import JsonValue, MessageCmd

BLOCK_TITLE: Final = "Роли / Этап / Входные файлы:"
OUTPUT_TITLE: Final = "Контракт итогового файла (доверенные параметры оркестратора):"
_LINE_BREAK_RE: Final = re.compile(r"\r\n|[\n\r\x0b\x0c\x85  ]")


def _one_line(value: str) -> str:
    """Роль и этап приходят от клиента: перевод строки не должен начинать новую строку промпта."""
    return _LINE_BREAK_RE.sub(r"\\n", value)


def task_prompt(cmd: MessageCmd) -> str:
    """Текст команды, а при заданных ролях, этапе или файлах — ещё и отдельный блок под ним."""
    lines: list[str] = []
    if cmd.roles:
        lines.append(f"Роли: {', '.join(_one_line(r) for r in cmd.roles)}")
    if cmd.stage is not None:
        lines.append(f"Этап: {_one_line(cmd.stage)}")
    if cmd.input_files:
        lines.append("Входные файлы (относительно /workspace/project):")
        lines.extend(f"- {_one_line(p)}" for p in cmd.input_files)
    result = cmd.text if not lines else "\n".join([cmd.text, "", BLOCK_TITLE, *lines])
    if cmd.output is None:
        return result
    output = cmd.output
    build_command = (
        f"ctrunner-docx build --input {_one_line(output.canonical_path)} "
        f"--output {_one_line(output.export_path)}"
    )
    contract = [
        OUTPUT_TITLE,
        f"- Канонический Markdown: {_one_line(output.canonical_path)}",
        f"- DOCX для выдачи: {_one_line(output.export_path)}",
        f"- Генератор: {_one_line(output.generator)}",
        "Сначала сохрани полный итоговый Markdown. Затем обязательно вызови Bash-команду:",
        build_command,
        "Не создавай свой converter и не устанавливай пакеты. "
        "Не объявляй результат готовым при ошибке команды.",
    ]
    return "\n".join([result, "", *contract])


def turn_started_payload(prompt: str, cmd: MessageCmd) -> dict[str, JsonValue]:
    """Поля входа пишутся в журнал только если заданы: прежние записи не меняются."""
    payload: dict[str, JsonValue] = {"prompt": prompt}
    if cmd.comparison_result:
        payload["comparison_result"] = True
    if cmd.roles:
        payload["roles"] = list(cmd.roles)
    if cmd.stage is not None:
        payload["stage"] = cmd.stage
    if cmd.input_files:
        payload["input_files"] = list(cmd.input_files)
    if cmd.output is not None:
        payload["output"] = {
            "format": cmd.output.format,
            "canonical_path": cmd.output.canonical_path,
            "export_path": cmd.output.export_path,
            "generator": cmd.output.generator,
        }
    return payload
