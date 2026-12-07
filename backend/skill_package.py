"""Build the downloadable PPS-285 skill from confirmed CSV rules."""

import csv
import io
import json
import re
import stat
import unicodedata
from pathlib import Path
from typing import Annotated
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


SKILL_NAME = "coreteams-csv-readiness"
ColumnName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class SkillRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requiredColumns: list[ColumnName] = Field(min_length=1, max_length=32)
    uniqueColumns: list[ColumnName] = Field(default_factory=list, max_length=32)

    @field_validator("requiredColumns", "uniqueColumns")
    @classmethod
    def validate_columns(cls, names: list[str]) -> list[str]:
        if len(set(names)) != len(names):
            raise ValueError("Название столбца повторяется")
        if any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for name in names for char in name):
            raise ValueError("Название столбца должно быть в одной строке без управляющих символов")
        return names


SKILL_MD = f"""---
name: {SKILL_NAME}
description: Проверяет готовность новой CSV-таблицы к загрузке по согласованным обязательным столбцам и ключу дублей. Используйте перед импортом аналогичной таблицы.
---

# Проверка готовности CSV к загрузке

## Когда применять

Перед загрузкой **новой** таблицы того же типа. Этот скилл проверяет таблицу,
но не меняет её и не выполняет загрузку. Не применяйте правила одного типа таблицы
к другому без согласования с пользователем.

## Вход и предусловия

- Пользователь указывает путь к одному CSV в UTF-8 (с BOM или без), с запятой,
  заголовками в первой строке и не более 5 МиБ, 50 000 строк данных и 256 столбцов.
- Проверка требует Python 3 и доступа на чтение CSV. Согласованные имена находятся
  в [rules.json](references/rules.json). Уточните вводные, если файла нет или его схема другая.

## Шаги

1. Прочитайте `references/rules.json`, чтобы знать обязательные столбцы и составной ключ.
2. Из каталога этого скилла запустите `python3 scripts/check_csv.py -- <путь-к-файлу>`.
   Передайте путь одним аргументом. Не меняйте правила или входной файл для получения нужного ответа.
3. Прочитайте JSON проверки и запишите вывод по [шаблону](references/result-template.md).
4. Укажите номера строк и причины. Не переписывайте содержимое ячеек в итог и не
   называйте таблицу проверенной, если программа не отработала или вернула `not_checked`.

## Выход и критерии

- `ready` (код 0) означает, что во всех строках есть значения в обязательных столбцах,
  строки совпадают с заголовками по ширине, а согласованный непустой ключ уникален.
  При пустом списке столбцов ключа дубли не проверяются, и это надо указать в выводе.
- `not_ready` (код 1) означает обнаруженные ошибки. Номер строки — первая физическая
  строка записи. Для дубля указаны повтор и строка первого появления. Для пустого
  столбца `column` указывает его имя. Отчёт показывает не более первых 100 ошибок.
- `not_checked` (код 2) означает, что проверку не удалось закончить. Объясните причину
  и что нужно сделать для повторной проверки. Выход за лимиты и повреждённый CSV сюда относятся.
- Пробелы по краям заголовков и значений ключа не учитываются. Регистр значим.
  Пустые физические строки пропускаются. Таблица без строк данных не готова.

## Пример и повторная проверка

См. [пример входа](references/example-input.md) и [чек-лист](references/acceptance-checklist.md).
Для пробного запуска используйте отдельную таблицу с заранее известными ошибками.
"""

README_MD = """# Скилл CoreTeams для проверки CSV

Скилл упакован со специально выбранными для проекта правилами.
Установите каталог `coreteams-csv-readiness` в среду с поддержкой `SKILL.md` и Python 3.
Укажите помощнику путь к новому CSV и попросите применить скилл. Также можно запустить
проверку напрямую из каталога скилла: `python3 scripts/check_csv.py -- <путь-к-файлу>`.

- `SKILL.md` — что проверять и как сообщить результат.
- `references/rules.json` — обязательные столбцы и ключ дублей.
- `REPORT.md` и `manifest.json` — источник и статус этой версии.

Скачивание не запускает скилл. Перед реальным применением проверьте его на новом CSV
с известным результатом по `references/acceptance-checklist.md`.
"""

RESULT_MD = """# Результат проверки CSV

- Готовность: готова / не готова / не проверена.
- Проверенные правила: обязательные столбцы, составной ключ либо «дубли не проверялись».
- Проверено строк данных и найдено ошибок: из `checkedRows` и `issueCount`.
- Строки с ошибками и причины: из `issues`. При `issuesTruncated` отметьте, что список неполный.
- Следующий шаг: исправить перечисленные ошибки, подготовить читаемый CSV или перейти к загрузке.

Готовность означает прохождение только этих правил. Загрузка ещё не выполнена.
"""

EXAMPLE_MD = """# Пример входа

`example.csv` — синтетическая таблица с одной строкой данных и обязательными заголовками
из правил скилла. Данные не взяты из пользовательского файла. Из каталога скилла запустите:

```sh
python3 scripts/check_csv.py -- references/example.csv
```

Ожидаемый результат: статус `ready`, `checkedRows` равно 1, `issueCount` равно 0.
Этот пример не заменяет пробный запуск. Для него подготовьте отдельный CSV,
например, с пустым обязательным значением и дублем ключа, если он задан.
"""

CHECKLIST_MD = """# Чек-лист пробного запуска

- [ ] Распакован архив нужной версии. Идентификаторы сверены с `manifest.json`.
- [ ] Использован новый CSV, не вложенный пример. Ожидаемые ошибки записаны до запуска.
- [ ] Сверены обязательные столбцы, пустые значения и дубли ключа, если он задан.
- [ ] Фактические статус, номера строк и причины совпали с ожиданиями.
- [ ] Отдельный корректный CSV получил `ready`. Проверка не изменила ни один входной файл.
- [ ] Сохранены версия, результат прогона и ошибки. Само скачивание проверкой не считается.
"""

FILES = frozenset({
    "SKILL.md", "README.md", "REPORT.md", "manifest.json", "references/rules.json",
    "references/example-input.md", "references/example.csv", "references/result-template.md",
    "references/acceptance-checklist.md", "scripts/check_csv.py",
})


def build_skill_zip(
    rules: SkillRules, *, project_id: str, run_id: str, artifact_id: str, version: int,
) -> bytes:
    """Build and validate a reproducible snapshot without running the skill."""
    manifest = {
        "projectId": project_id,
        "runId": run_id,
        "artifactId": artifact_id,
        "version": version,
        "status": "not_run",
    }
    example = io.StringIO(newline="")
    writer = csv.writer(example, lineterminator="\n")
    columns = list(dict.fromkeys(rules.requiredColumns + rules.uniqueColumns))
    writer.writerow(columns)
    writer.writerow([f"example-{index}" for index in range(1, len(columns) + 1)])
    contents: dict[str, str | bytes] = {
        "SKILL.md": SKILL_MD,
        "README.md": README_MD,
        "REPORT.md": (
            "# Протокол скилла\n\n"
            "Статус: **Черновик (NOT_RUN)**. Структура пакета проверена при сборке, "
            "пробный запуск на новых данных не выполнялся.\n\n"
            "Идентификаторы проекта, запуска, результата и его версия записаны в `manifest.json`.\n"
            "Согласованные правила находятся в `references/rules.json`.\n"
        ),
        "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        "references/rules.json": rules.model_dump_json(indent=2) + "\n",
        "references/example-input.md": EXAMPLE_MD,
        "references/example.csv": example.getvalue(),
        "references/result-template.md": RESULT_MD,
        "references/acceptance-checklist.md": CHECKLIST_MD,
        "scripts/check_csv.py": Path(__file__).with_name("skills").joinpath("csv_readiness.py").read_bytes(),
    }
    snapshot = build_deterministic_zip(SKILL_NAME, contents)
    _validate_skill_zip(snapshot, manifest, rules)
    return snapshot


def build_deterministic_zip(name: str, contents: dict[str, str | bytes]) -> bytes:
    """Store regular files with stable ordering, timestamp and permissions."""
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_STORED) as archive:
        for path, content in sorted(contents.items()):
            entry = ZipInfo(f"{name}/{path}", date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(entry, content)
    return buffer.getvalue()


def _validate_skill_zip(snapshot: bytes, manifest: dict[str, str | int], rules: SkillRules) -> None:
    def path(name: str) -> str:
        return f"{SKILL_NAME}/{name}"

    with ZipFile(io.BytesIO(snapshot)) as archive:
        entries = archive.namelist()
        if len(entries) != len(FILES) or set(entries) != {path(name) for name in FILES} or archive.testzip():
            raise ValueError("Неверная структура архива скилла")
        skill = archive.read(path("SKILL.md")).decode("utf-8")
        frontmatter, separator, body = skill.removeprefix("---\n").partition("\n---\n")
        if not skill.startswith("---\n") or not separator or not body.strip() or not re.fullmatch(
            rf"name: {re.escape(SKILL_NAME)}\ndescription: [^\n]{{1,1024}}", frontmatter,
        ):
            raise ValueError("В SKILL.md должны быть корректные имя и описание")
        if json.loads(archive.read(path("manifest.json"))) != manifest:
            raise ValueError("Неверный манифест скилла")
        if SkillRules.model_validate_json(archive.read(path("references/rules.json"))) != rules:
            raise ValueError("Правила скилла не совпадают с согласованными")
