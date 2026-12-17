"""Bounded immutable source reads and server-only delivery conversions.

No request workspace, shell, browser renderer, model or remote resource is used.
The caller authorizes the project and producing Run before constructing snapshots,
and releases its read transaction before calling the I/O functions here.
"""

import asyncio
import hashlib
import html
import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from backend.config import Settings
from backend.product import ProductError
from backend.storage import ObjectStorage, StorageError


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
GENERATOR = "coreteams-docx-node-v1"
# One app per serving process; verified exports never acquire this capacity.
DOCX_CONCURRENCY = 2
DOCX_QUEUE_TIMEOUT_SECONDS = 2.0
DOCX_RESPONSE_TIMEOUT_SECONDS = 35.0
DOCX_CLEANUP_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True)
class SourceSnapshot:
    storage_key: str | None
    sha256: str | None
    size_bytes: int | None
    inline: str | None
    truncated: bool = False


async def read_snapshot(snapshot: SourceSnapshot, storage: ObjectStorage | None, limit: int) -> bytes:
    """Require a persisted digest and a complete copy; never hash a preview as a receipt."""
    if (snapshot.sha256 is None or re.fullmatch(r"[0-9a-f]{64}", snapshot.sha256) is None
            or snapshot.size_bytes is None or not 0 <= snapshot.size_bytes <= limit):
        raise ProductError(503, "source_unavailable", "Полный исходный документ или его контрольная сумма недоступны")
    if snapshot.storage_key:
        if storage is None:
            raise ProductError(503, "source_unavailable", "Хранилище исходного документа недоступно")
        try:
            async with asyncio.timeout(30):
                data = await storage.get_bounded(snapshot.storage_key, limit)
        except (StorageError, TimeoutError) as error:
            raise ProductError(503, "source_unavailable", "Не удалось прочитать исходный документ") from error
    else:
        if snapshot.truncated or snapshot.inline is None:
            raise ProductError(503, "source_unavailable", "Полный исходный документ недоступен")
        data = snapshot.inline.encode("utf-8")
    if len(data) != snapshot.size_bytes or hashlib.sha256(data).hexdigest() != snapshot.sha256:
        raise ProductError(503, "source_unavailable", "Полный исходный документ не прошёл проверку целостности")
    return data


def utf8_source(data: bytes) -> str:
    if b"\x00" in data:
        raise ProductError(503, "source_unavailable", "Исходный документ содержит недопустимые байты")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProductError(409, "source_not_text", "Нужен полный UTF-8 исходник документа") from error


async def read_source(snapshot: SourceSnapshot, storage: ObjectStorage | None, limit: int) -> bytes:
    data = await read_snapshot(snapshot, storage, limit)
    utf8_source(data)
    return data


def html_document(data: bytes, title: str) -> bytes:
    """Show all Markdown as escaped text, never active HTML, URLs, CSS or scripts."""
    text = utf8_source(data)
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; '
        'style-src &#39;unsafe-inline&#39;; base-uri &#39;none&#39;; form-action &#39;none&#39;">'
        f'<title>{html.escape(title)}</title><style>'
        'body{margin:0;background:#fff;color:#172c35;font:17px/1.6 system-ui,sans-serif}'
        'main{max-width:880px;margin:auto;padding:32px 16px}'
        'pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit}'
        '</style></head><body><main><pre>'
        f'{html.escape(text)}</pre></main></body></html>'
    ).encode("utf-8")


def docx_available(settings: Settings) -> bool:
    return (settings.product_docx_node.is_file() and os.access(settings.product_docx_node, os.X_OK)
            and settings.product_docx_cli.is_file()
            and (settings.product_docx_cli.parent.parent / "node_modules/docx/package.json").is_file())


def validate_docx(data: bytes, source_sha256: str, limit: int) -> None:
    """Check the bounded OOXML bytes and #50's embedded source digest."""
    if not 0 < len(data) <= limit:
        raise ProductError(503, "output_format_unavailable", "DOCX превышает допустимый размер")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1024 or sum(item.file_size for item in members) > limit:
                raise ValueError("unbounded_docx")
            if not {"[Content_Types].xml", "word/document.xml", "docProps/core.xml"}.issubset(archive.namelist()):
                raise ValueError("missing_docx_member")
            if f"source-sha256={source_sha256}".encode() not in archive.read("docProps/core.xml"):
                raise ValueError("source_digest_mismatch")
            if b"<w:t" not in archive.read("word/document.xml"):
                raise ValueError("empty_docx")
            if archive.testzip() is not None:
                raise ValueError("corrupt_docx")
    except (zipfile.BadZipFile, ValueError, KeyError, RuntimeError, NotImplementedError, zlib.error, EOFError) as error:
        raise ProductError(503, "output_format_unavailable", "DOCX не прошёл проверку сохранённой версии") from error


async def generate_docx(data: bytes, title: str, settings: Settings, limiter: asyncio.Semaphore) -> bytes:
    if not docx_available(settings):
        raise ProductError(503, "output_format_unavailable", "DOCX сейчас недоступен")
    if len(data) > settings.runner_docx_max_source_bytes:
        raise ProductError(503, "output_format_unavailable", "Исходник превышает лимит конвертера DOCX")
    try:
        async with asyncio.timeout(DOCX_QUEUE_TIMEOUT_SECONDS):
            await limiter.acquire()
    except TimeoutError as error:
        raise ProductError(503, "output_format_unavailable", "Конвертер DOCX занят. Повторите скачивание позже") from error
    try:
        return await _generate_docx(data, title, settings)
    finally:
        limiter.release()


async def _generate_docx(data: bytes, title: str, settings: Settings) -> bytes:
    # Only the trusted pinned script executes; source and title are data/argv, not code.
    # A separate temporary cwd cannot load anything from a project workspace.
    with tempfile.TemporaryDirectory(prefix="coreteams-export-") as directory:
        root = Path(directory)
        (root / "source.md").write_bytes(data)
        env = {
            "PATH": "/usr/bin:/bin",
            "CTRUNNER_DOCX_MAX_SOURCE_BYTES": str(settings.runner_docx_max_source_bytes),
            "CTRUNNER_DOCX_MAX_OUTPUT_BYTES": str(settings.runner_docx_max_output_bytes),
        }
        if os.name == "nt" and "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]
        with tempfile.TemporaryFile() as receipt:
            try:
                process = await asyncio.create_subprocess_exec(
                    str(settings.product_docx_node), str(settings.product_docx_cli),
                    "build", "--input", "source.md", "--output", "result.docx", "--title", title,
                    cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=receipt, stderr=subprocess.DEVNULL,
                )
            except OSError as error:
                raise ProductError(503, "output_format_unavailable", "Не удалось запустить конвертер DOCX") from error
            try:
                async with asyncio.timeout(settings.product_docx_timeout_seconds):
                    await process.wait()
            except TimeoutError as error:
                raise ProductError(503, "output_format_unavailable", "Конвертер DOCX не завершился вовремя") from error
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass  # Exited between returncode check and kill.
                    # Route teardown shares this one-second cleanup reserve. A
                    # second cancellation still unwinds the capacity finally.
                    try:
                        async with asyncio.timeout(DOCX_CLEANUP_TIMEOUT_SECONDS):
                            await process.wait()
                    except TimeoutError as error:
                        raise ProductError(503, "output_format_unavailable", "Не удалось завершить конвертер DOCX") from error
            if process.returncode != 0:
                raise ProductError(503, "output_format_unavailable", "Не удалось создать DOCX")
            try:
                output = root / "result.docx"
                if not output.is_file() or output.stat().st_size > settings.runner_docx_max_output_bytes:
                    raise ValueError("invalid_output")
                result = output.read_bytes()
                receipt.seek(0)
                report = json.loads(receipt.read(4097))
                if (report.get("generator") != GENERATOR
                        or report.get("sourceSha256") != hashlib.sha256(data).hexdigest()
                        or report.get("sha256") != hashlib.sha256(result).hexdigest()
                        or report.get("sizeBytes") != len(result)):
                    raise ValueError("invalid_receipt")
            except (OSError, ValueError, AttributeError) as error:
                raise ProductError(503, "output_format_unavailable", "Конвертер DOCX не подтвердил точную версию") from error
    validate_docx(result, hashlib.sha256(data).hexdigest(), settings.runner_docx_max_output_bytes)
    return result
