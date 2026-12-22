"""Local Files personal-context fetch provider."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import stat as stat_module
import threading
import zipfile
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import pdfplumber
from pydantic import ValidationError

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    candidate_in_time_range,
    select_latest_candidates,
)
from openjiuwen.harness.personal_context.fetch.local_markdown import (
    EXTENSIONS as _MARKDOWN_EXTENSIONS,
    OFFICE_EXTENSIONS,
    convert_document,
)
from openjiuwen.harness.personal_context.fetch.retry import classify_file_error, retry_provider_read
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
_SUPPORTED_EXTENSIONS = {".md", ".txt", ".json", ".pdf", ".docx"} | _MARKDOWN_EXTENSIONS | _IMAGE_EXTENSIONS
_SKIPPED_DIRECTORIES = {".git", ".venv", "node_modules", "__pycache__", ".personal_context"}
FILE_CONVERSION_INVALID = "PCS_LOCAL_FILE_CONVERSION_INVALID"
_BATCH_SIZE = 20
_DEFAULT_MAX_ITEMS = 100
_TEXT_MAX_SIZE = 1 * 1024 * 1024
_PDF_MAX_SIZE = 20 * 1024 * 1024
_DOCX_MAX_SIZE = 20 * 1024 * 1024
_DOCX_MAX_XML_SIZE = 64 * 1024 * 1024
_RAW_SNAPSHOT_MAX_SIZE = 2 * 1024 * 1024
_MAX_CONTENT_CHARS = 2_000_000
_READ_CHUNK_SIZE = 64 * 1024


class LocalFilesFetchService(ContextFetchService):
    """Scan one configured local directory and emit file changes."""

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id
        try:
            _validate_selection_cursor(cursor)
            root = await asyncio.to_thread(_root_dir, self._config)
            metadata = await retry_provider_read(
                lambda: asyncio.to_thread(_scan_files, root),
                provider="local_files",
                operation_name="directory_scan",
                classify=classify_file_error,
            )
            candidates: list[dict[str, object]] = []
            for item in metadata:
                mtime_ns = _integer(item.get("mtime_ns"), name="mtime_ns")
                size = _integer(item.get("size"), name="size")
                path = Path(str(item["path"])).resolve()
                candidate_time = (
                    datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=UTC).isoformat().replace("+00:00", "Z")
                )
                candidate = {
                    **item,
                    "stable_id": os.path.normcase(str(path)),
                    "revision_id": hashlib.sha256(f"{mtime_ns}:{size}".encode()).hexdigest(),
                    "candidate_time": candidate_time,
                    "resource_lane": "file",
                    "locator": str(path),
                    "root_dir": str(root),
                }
                if candidate_in_time_range(candidate_time, self._config.time_range, run_started_at):
                    candidates.append(candidate)
            limit = self._config.max_items_per_run or _DEFAULT_MAX_ITEMS
            return select_latest_candidates(
                tuple(candidates), cursor, limit, retry_quarantined=include_failed
            )
        except asyncio.CancelledError:
            raise
        except BaseError:
            raise
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR,
                error_msg="local files preparation failed",
                cause=exc,
            ) from None

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ) -> AsyncIterator[FetchBatch]:
        next_cursor = dict(cursor) if cursor is not None else {}
        try:
            root = await asyncio.to_thread(_root_dir, self._config)
            if not candidates:
                yield FetchBatch(batch_id="batch-0", items=(), next_cursor=next_cursor)
                return
            batch_index = 0
            for start in range(0, len(candidates), _BATCH_SIZE):
                end = start + _BATCH_SIZE
                chunk = candidates[start:end]
                items: list[RawChangeItem] = []
                success_offsets: list[int] = []
                skipped_offsets: list[int] = []
                failures: list[dict[str, object]] = []
                for offset, candidate in enumerate(chunk):
                    item_ref = _candidate_item_ref(candidate, root=root)
                    if candidate.get("extension") in _IMAGE_EXTENSIONS and not self._vision_enabled:
                        skipped_offsets.append(offset)
                        continue
                    try:
                        materialize = partial(_materialize_async, candidate)
                        if candidate.get("extension") in _IMAGE_EXTENSIONS:
                            materialize = partial(_materialize_image_async, candidate, home=self._home,
                                                  service_id=self._config.service_id, run_id=run_id)
                        materialized = await retry_provider_read(
                            materialize,
                            provider="local_files",
                            operation_name="file_read",
                            classify=classify_file_error,
                        )
                    except BaseError as exc:
                        if exc.code != StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code:
                            raise
                        failures.append(_file_failure(offset, item_ref))
                        continue
                    content = materialized.get("content")
                    if not isinstance(content, str):
                        raise _fetch_error("local file materialization returned invalid content")
                    if (candidate.get("extension") == ".pptx" and not self._vision_enabled
                            and not re.sub(r"(?m)^## Slide \d+\s*$", "", content).strip()):
                        skipped_offsets.append(offset)
                        continue
                    if self._vision_enabled and candidate.get("extension") == ".pdf":
                        from openjiuwen.harness.personal_context.visual_assets import pdf_assets
                        images = await pdf_assets(
                            Path(str(candidate["path"])), home=self._home,
                            service_id=self._config.service_id, run_id=run_id,
                            expected_revision=str(materialized.get("content_revision_id") or ""),
                        )
                        if images:
                            marked = _visual_markers(content, images)
                            materialized = {**materialized, "images": images, "text_content": content,
                                            "content": marked}
                            content = marked
                    if self._vision_enabled and candidate.get("extension") in {".docx", ".pptx"}:
                        from openjiuwen.harness.personal_context.visual_assets import failed_visual_asset, office_assets
                        from openjiuwen.harness.personal_context.visual_io import run_visual_io
                        try:
                            images = await run_visual_io(
                                office_assets, Path(str(candidate["path"])), home=self._home,
                                service_id=self._config.service_id, run_id=run_id,
                                expected_revision=str(materialized.get("content_revision_id") or ""),
                            )
                        except (OSError, ValueError, zipfile.BadZipFile):
                            images = (failed_visual_asset(0),)
                        if images:
                            text_body = content
                            if candidate.get("extension") == ".pptx" and not re.sub(
                                r"(?m)^## Slide \d+\s*$", "", content
                            ).strip():
                                text_body = ""
                            marked = _visual_markers(content, images)
                            materialized = {**materialized, "images": images, "text_content": text_body,
                                            "content": marked}
                            content = marked
                    if candidate.get("extension") in _IMAGE_EXTENSIONS | {".md", ".html", ".htm"}:
                        from openjiuwen.harness.personal_context.visual_assets import (
                            failed_visual_asset, image_references, local_markdown_assets,
                            text_without_images,
                        )
                        from openjiuwen.harness.personal_context.visual_io import run_visual_io
                        images = ()
                        text_body = (
                            "" if candidate.get("extension") in _IMAGE_EXTENSIONS else text_without_images(content)
                        )
                        references = image_references(content)
                        if references and not text_body.strip() and not self._vision_enabled:
                            skipped_offsets.append(offset)
                            continue
                        if self._vision_enabled:
                            if candidate.get("extension") in _IMAGE_EXTENSIONS:
                                try:
                                    images = (await run_visual_io(_store_image, materialized, home=self._home,
                                              service_id=self._config.service_id, run_id=run_id),)
                                except (OSError, ValueError, BaseError):
                                    images = (failed_visual_asset(0),)
                            elif references:
                                try:
                                    images = await run_visual_io(local_markdown_assets, content,
                                         source=Path(str(candidate["path"])),
                                         source_root=root, home=self._home,
                                         service_id=self._config.service_id, run_id=run_id)
                                except ValueError:
                                    images = (failed_visual_asset(0),)
                        if images or references:
                            materialized = {**materialized, "images": images, "text_content": text_body,
                                            "visual_text": text_body if not images else None}
                    if not content.strip():
                        skipped_offsets.append(offset)
                        continue
                    try:
                        item = _change_item(root, materialized)
                    except ValidationError:
                        failures.append({
                            "offset": offset,
                            "item_ref": safe_file_item_ref(item_ref) or f"item-{start + offset + 1}",
                            "code": StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code,
                            "message": FILE_CONVERSION_INVALID,
                        })
                        continue
                    items.append(item)
                    success_offsets.append(offset)
                yield FetchBatch(
                    batch_id=f"batch-{batch_index}",
                    items=tuple(items),
                    attempted_count=len(chunk),
                    success_offsets=tuple(success_offsets),
                    skipped_offsets=tuple(skipped_offsets),
                    failures=tuple(failures),
                    next_cursor=next_cursor,
                )
                batch_index += 1
        except asyncio.CancelledError:
            raise
        except BaseError:
            raise
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR,
                error_msg="local files fetch failed",
                cause=exc,
            ) from None


def _file_failure(offset: int, item_ref: str) -> dict[str, object]:
    return {
        "offset": offset,
        "item_ref": item_ref,
        "code": StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code,
        "message": "文件读取或解析失败",
    }


def _file_error(message: str, cause: BaseException | None = None) -> BaseError:
    return build_error(StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR, error_msg=message, cause=cause)


def _fetch_error(message: str, cause: BaseException | None = None) -> BaseError:
    return build_error(StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR, error_msg=message, cause=cause)


def _root_dir(config: PersonalContextFetchServiceConfig) -> Path:
    value = config.source.get("root_dir")
    if not isinstance(value, str) or not value.strip():
        raise _file_error("local files root directory is invalid")
    root = Path(value).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise _file_error("local files root directory is unavailable")
    return root


def _validate_selection_cursor(cursor: dict[str, object] | None) -> None:
    if cursor is None:
        return
    if not isinstance(cursor, Mapping) or set(cursor) - {"_selection"}:
        raise ValueError("local files cursor contains unsupported fields")


def _integer(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"cursor {name} is invalid")
    return value


def safe_file_item_ref(value: object) -> str | None:
    """Return an exact, display-safe path relative to an already-validated source root."""

    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        return None
    if re.search(r'[\\:\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]', value):
        return None
    if any(part in {"", ".", ".."} for part in value.split("/")):
        return None
    return value


def _candidate_item_ref(candidate: Mapping[str, object], *, root: Path) -> str:
    relative_path = candidate.get("relative_path")
    path_value = candidate.get("path")
    extension = candidate.get("extension")
    if not isinstance(relative_path, str) or not relative_path.strip() or len(relative_path) > 256:
        raise _fetch_error("local file candidate relative path is invalid")
    if not isinstance(path_value, (str, Path)) or not isinstance(extension, str):
        raise _fetch_error("local file candidate shape is invalid")
    path = Path(path_value).resolve()
    if not _inside(path, root) or path.relative_to(root).as_posix() != relative_path:
        raise _fetch_error("local file candidate path is invalid")
    _integer(candidate.get("mtime_ns"), name="mtime_ns")
    _integer(candidate.get("size"), name="size")
    return relative_path


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _scan_error(error: OSError) -> None:
    raise _file_error("local files directory scan failed", error)


def _scan_files(root: Path) -> list[dict[str, Any]]:
    """Return bounded metadata only; file content is materialized later."""

    candidates: list[dict[str, Any]] = []
    try:
        for current_root, dirnames, filenames in os.walk(
            root,
            topdown=True,
            followlinks=False,
            onerror=_scan_error,
        ):
            current = Path(current_root)
            kept_dirs: list[str] = []
            for dirname in sorted(dirnames, key=lambda value: (value.casefold(), value)):
                if dirname.casefold() in _SKIPPED_DIRECTORIES:
                    continue
                path = current / dirname
                if path.is_symlink():
                    continue
                resolved = path.resolve()
                try:
                    is_directory = stat_module.S_ISDIR(resolved.stat().st_mode)
                except OSError as exc:
                    raise _file_error("local files directory metadata read failed", exc) from None
                if _inside(resolved, root) and is_directory:
                    kept_dirs.append(dirname)
            dirnames[:] = kept_dirs

            for filename in sorted(filenames, key=lambda value: (value.casefold(), value)):
                path = current / filename
                if filename.startswith("~$"):
                    continue
                if path.is_symlink() or path.suffix.casefold() not in _SUPPORTED_EXTENSIONS:
                    continue
                resolved = path.resolve()
                if not _inside(resolved, root):
                    continue
                try:
                    stat = resolved.stat()
                except OSError as exc:
                    raise _file_error("local files metadata read failed", exc) from None
                if not stat_module.S_ISREG(stat.st_mode):
                    continue
                relative_path = resolved.relative_to(root).as_posix()
                candidates.append(
                    {
                        "relative_path": relative_path,
                        "path": resolved,
                        "mtime_ns": stat.st_mtime_ns,
                        "size": stat.st_size,
                        "extension": resolved.suffix.casefold(),
                    }
                )
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local files metadata scan failed", exc) from None
    return candidates


def _max_size(extension: str) -> int:
    normalized = extension.casefold()
    if normalized in _IMAGE_EXTENSIONS:
        return 8 * 1024 * 1024
    if normalized == ".pdf":
        return _PDF_MAX_SIZE
    if normalized == ".docx":
        return _DOCX_MAX_SIZE
    if normalized in OFFICE_EXTENSIONS:
        return 20 * 1024 * 1024
    return _TEXT_MAX_SIZE


def _visual_markers(content: str, images: tuple[dict[str, object], ...]) -> str:
    marked = content + "\n\n" + "\n".join(f"![]({image['id']})" for image in images)
    return marked if len(marked) <= _MAX_CONTENT_CHARS else content


def _store_image(candidate: Mapping[str, Any], *, home: Path, service_id: str, run_id: str):
    from openjiuwen.harness.personal_context.visual_assets import store_visual_asset
    data = _read_checked(Path(str(candidate["path"])), extension=str(candidate["extension"]))
    if _revision_id(data) != candidate["content_revision_id"]:
        raise ValueError("image changed during visual extraction")
    return store_visual_asset(data, home=home, service_id=service_id, run_id=run_id, image_id="image-0")


async def _materialize_image_async(candidate: Mapping[str, Any], *, home: Path, service_id: str, run_id: str):
    from openjiuwen.harness.personal_context.visual_io import run_visual_io

    def materialize(*, home, service_id, run_id):
        return _materialize_candidate(candidate)

    try:
        return await run_visual_io(materialize, home=home, service_id=service_id, run_id=run_id)
    except ValueError as exc:
        raise _file_error("local image read failed", exc) from None


def _read_checked(path: Path, *, extension: str) -> bytes:
    """Read one bounded file while checking its metadata before/after."""

    try:
        before = path.stat()
        maximum = _max_size(extension)
        if before.st_size > maximum:
            raise ValueError("file exceeds the provider size limit")

        chunks: list[bytes] = []
        total = 0
        with path.open("rb") as stream:
            while True:
                remaining = maximum - total
                chunk = stream.read(min(_READ_CHUNK_SIZE, remaining + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum:
                    raise ValueError("file exceeds the provider size limit")
                chunks.append(chunk)
        after = path.stat()
        if after.st_mtime_ns != before.st_mtime_ns or after.st_size != before.st_size or total != before.st_size:
            raise OSError(getattr(errno, "ESTALE", 116), "file changed while it was being read")
        return b"".join(chunks)
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local file read failed", exc) from None


async def _materialize_async(candidate: Mapping[str, Any]) -> dict[str, Any]:
    if candidate["extension"] not in _MARKDOWN_EXTENSIONS:
        return await asyncio.to_thread(_materialize_candidate, candidate)
    cancelled = threading.Event()
    try:
        return await asyncio.to_thread(_materialize_candidate, candidate, cancelled=cancelled.is_set)
    finally:
        cancelled.set()


def _materialize_candidate(
    candidate: Mapping[str, Any], *, cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    path = Path(str(candidate["path"]))
    extension = str(candidate["extension"])
    try:
        raw_bytes = _read_checked(path, extension=extension)
        content_revision_id = _revision_id(raw_bytes)
        conversion_metadata: dict[str, object] = {}
        if extension in _IMAGE_EXTENSIONS:
            content, content_truncated = f"![](<{path.name}>)", False
        elif extension == ".pdf":
            content, content_truncated = _read_pdf(path)
        elif extension == ".docx":
            content, content_truncated = _read_docx(path)
        elif extension in _MARKDOWN_EXTENSIONS:
            converted = convert_document(path, extension, max_chars=_MAX_CONTENT_CHARS, cancelled=cancelled)
            if converted["source_hash"] != content_revision_id:
                raise ValueError("file changed during document conversion")
            content = str(converted["content"])
            content_truncated = bool(converted["content_truncated"])
            conversion_metadata = dict(converted["conversion_metadata"])
        else:
            content = raw_bytes.decode("utf-8")
            content_truncated = len(content) > _MAX_CONTENT_CHARS
            if content_truncated:
                content = content[:_MAX_CONTENT_CHARS]
        current = path.stat()
        if current.st_mtime_ns != candidate["mtime_ns"] or current.st_size != candidate["size"]:
            raise ValueError("file changed between fingerprint and materialization")
        return {
            **candidate,
            "content_revision_id": content_revision_id,
            "content": content,
            "raw_snapshot": raw_bytes if len(raw_bytes) <= _RAW_SNAPSHOT_MAX_SIZE else None,
            "content_truncated": content_truncated,
            "conversion_metadata": conversion_metadata,
        }
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local file materialization failed", exc) from None


def _read_pdf(path: Path) -> tuple[str, bool]:
    try:
        parts: list[str] = []
        total = 0
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                if not text:
                    continue
                if parts:
                    text = "\n" + text
                remaining = _MAX_CONTENT_CHARS - total
                if len(text) > remaining:
                    parts.append(text[:remaining])
                    return "".join(parts), True
                parts.append(text)
                total += len(text)
                if total >= _MAX_CONTENT_CHARS:
                    return "".join(parts), True
        return "".join(parts), False
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local PDF extraction failed", exc) from None


def _read_docx(path: Path) -> tuple[str, bool]:
    """Extract text from an OOXML .docx file (paragraphs and tables in document order)."""
    try:
        import docx as python_docx
        from docx.table import Table as _DocxTable
        from docx.text.paragraph import Paragraph as _DocxParagraph
    except ImportError as exc:
        raise _file_error("python-docx is required for .docx extraction", exc) from None
    try:
        with zipfile.ZipFile(str(path)) as archive:
            xml_size = sum(
                info.file_size
                for info in archive.infolist()
                if info.filename.startswith("word/") and info.filename.endswith(".xml")
            )
        if xml_size > _DOCX_MAX_XML_SIZE:
            raise _file_error(
                f"docx decompressed XML size {xml_size} exceeds limit {_DOCX_MAX_XML_SIZE}"
            )
        document = python_docx.Document(str(path))
        parts: list[str] = []
        total = 0

        def _append(text: str) -> bool:
            nonlocal total
            if not text:
                return False
            if parts:
                text = "\n" + text
            remaining = _MAX_CONTENT_CHARS - total
            if len(text) > remaining:
                parts.append(text[:remaining])
                total = _MAX_CONTENT_CHARS
                return True
            parts.append(text)
            total += len(text)
            return total >= _MAX_CONTENT_CHARS

        for child in document.element.body.iterchildren():
            tag = child.tag
            if tag.endswith("}p"):
                if _append(_DocxParagraph(child, document).text):
                    return "".join(parts), True
            elif tag.endswith("}tbl"):
                table = _DocxTable(child, document)
                for row in table.rows:
                    cells = [cell.text.replace("\n", " ").strip() for cell in row.cells]
                    if _append(" | ".join(cells)):
                        return "".join(parts), True
        return "".join(parts), False
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local DOCX extraction failed", exc) from None


def _revision_id(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _logical_id(root: Path, relative_path: str) -> str:
    root_digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()
    return f"local_files:{root_digest}:{relative_path}"


def _change_item(root: Path, change: Mapping[str, object]) -> RawChangeItem:
    path = str(change["relative_path"])
    absolute_path = Path(str(change["path"])).resolve()
    metadata = {
        "path": path,
        "root_dir": str(root),
        "size": _integer(change["size"], name="size"),
        "mtime_ns": _integer(change["mtime_ns"], name="mtime_ns"),
        "raw_snapshot_available": change.get("raw_snapshot") is not None,
        "content_truncated": bool(change.get("content_truncated", False)),
    }
    metadata.update(cast(dict[str, object], change.get("conversion_metadata", {})))
    raw_snapshot = cast(str | bytes | None, change.get("raw_snapshot"))
    return RawChangeItem(
        logical_id=_logical_id(root, path),
        revision_id=str(change["content_revision_id"]),
        operation="upsert",
        title=path,
        content=str(change["content"]),
        original_ref=str(absolute_path),
        metadata=metadata,
        raw_snapshot=raw_snapshot,
        images=cast(tuple[dict[str, object], ...], change.get("images", ())),
        text_content=cast(str | None, change.get("text_content")),
        visual_text=cast(str | None, change.get("visual_text")),
    )
