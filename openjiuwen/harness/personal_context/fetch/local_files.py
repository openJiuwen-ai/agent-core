"""Local Files personal-context fetch provider."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import os
import re
import stat as stat_module
import threading
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import pdfplumber
from pydantic import ValidationError

from openjiuwen.core.common.exception.errors import BaseError, Termination
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    _failure_resource_prefix,
    _selection_copy,
    candidate_in_time_range,
    pending_candidate_resources,
    select_latest_candidates,
)
from openjiuwen.harness.personal_context.fetch.local_markdown import (
    EXTENSIONS as _MARKDOWN_EXTENSIONS,
    OFFICE_EXTENSIONS,
    convert_document,
    render_document,
)
from openjiuwen.harness.personal_context.fetch.retry import classify_file_error, retry_provider_read
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".gif"}
_PASSTHROUGH_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
_NORMALIZED_IMAGE_FORMATS = {
    ".webp": "WEBP", ".bmp": "BMP", ".tiff": "TIFF", ".tif": "TIFF", ".gif": "GIF",
}
_MAX_IMAGE_PIXELS = 20_000_000
_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr"}
_AUDIO_MAX_SIZE = 200 * 1024 * 1024
_VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".flv", ".wmv", ".mpeg", ".mpg", ".ts",
}
_VIDEO_MAX_SIZE = 2 * 1024 * 1024 * 1024
_VIDEO_SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa", ".lrc")
_SUPPORTED_EXTENSIONS = (
    {".md", ".txt", ".json", ".pdf", ".docx"}
    | _MARKDOWN_EXTENSIONS
    | _IMAGE_EXTENSIONS
    | _AUDIO_EXTENSIONS
    | _VIDEO_EXTENSIONS
)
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

    def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
        super().__init__(config, home=home)
        self._audio_transcriber: Callable[..., Awaitable[dict[str, object]]] | None = None
        self._subtitle_dependencies: dict[tuple[str, str, str], str] = {}

    def subtitle_dependency(self, candidate: Mapping[str, object]) -> str | None:
        key = _candidate_version_key(candidate)
        return self._subtitle_dependencies.get(key) if key is not None else None

    def set_audio_transcriber(
        self, audio_transcriber: Callable[..., Awaitable[dict[str, object]]] | None
    ) -> None:
        """Set the optional host-injected local audio transcriber."""
        self._audio_transcriber = audio_transcriber

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id
        self._subtitle_dependencies.clear()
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
            documents = tuple(item for item in candidates
                              if item.get("extension") not in _AUDIO_EXTENSIONS | _VIDEO_EXTENSIONS)
            media = tuple(item for item in candidates
                          if item.get("extension") in _AUDIO_EXTENSIONS | _VIDEO_EXTENSIONS)
            selected = select_latest_candidates(documents, cursor, limit, retry_quarantined=include_failed)
            remaining = limit - len(selected)
            return selected + (select_latest_candidates(media, cursor, remaining,
                retry_quarantined=include_failed) if remaining else ())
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
        self._subtitle_dependencies.clear()
        next_cursor = dict(cursor) if cursor is not None else {}
        try:
            root = await asyncio.to_thread(_root_dir, self._config)
            if not candidates:
                yield FetchBatch(batch_id="batch-0", items=(), next_cursor=next_cursor)
                return
            batch_index = 0
            completed_keys = _completed_version_keys(cursor)
            read_subtitles: dict[tuple[str, str, str], str] = {}
            pending = pending_candidate_resources(cursor)
            start = 0
            while start < len(candidates):
                end = start + 1
                if candidates[start].get("extension") not in _AUDIO_EXTENSIONS | _VIDEO_EXTENSIONS:
                    while end < min(start + _BATCH_SIZE, len(candidates)) and (
                        candidates[end].get("extension") not in _AUDIO_EXTENSIONS | _VIDEO_EXTENSIONS
                    ):
                        end += 1
                chunk = candidates[start:end]
                items: list[RawChangeItem] = []
                success_offsets: list[int] = []
                skipped_offsets: list[int] = []
                failures: list[dict[str, object]] = []
                for offset, candidate in enumerate(chunk):
                    item_ref = _candidate_item_ref(candidate, root=root)
                    extension = candidate.get("extension")
                    is_audio = extension in _AUDIO_EXTENSIONS
                    is_video = extension in _VIDEO_EXTENSIONS
                    is_media = is_audio or is_video
                    if extension in _IMAGE_EXTENSIONS and not self._vision_enabled:
                        skipped_offsets.append(offset)
                        continue
                    if is_video:
                        subtitle_key = await asyncio.to_thread(_matching_subtitle_key, candidate, root=root)
                        if subtitle_key in completed_keys:
                            skipped_offsets.append(offset)
                            continue
                        if subtitle_key in read_subtitles and _failure_resource_prefix(candidate) not in pending:
                            key = _candidate_version_key(candidate)
                            if key is not None:
                                self._subtitle_dependencies[key] = read_subtitles[subtitle_key]
                                skipped_offsets.append(offset)
                                continue
                    try:
                        materialize = partial(_materialize_async, candidate)
                        if is_media:
                            materialize = partial(
                                _materialize_audio_async, candidate, transcriber=self._audio_transcriber
                            )
                        elif extension in _IMAGE_EXTENSIONS:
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
                        failure = _file_failure(offset, item_ref)
                        if is_media:
                            prefix = "视频转写失败" if is_video else "音频转写失败"
                            detail = _error_reason(exc) or prefix
                            message = detail if detail.startswith(prefix) else f"{prefix}：{detail}"
                            failure["message"] = message[:256]
                        failures.append(failure)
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
                    if extension in _VIDEO_SUBTITLE_EXTENSIONS:
                        key = _candidate_version_key(candidate)
                        if key is not None:
                            read_subtitles[key] = item.logical_id
                outcomes = sorted(zip(success_offsets, items), key=lambda pair: pair[0])
                yield FetchBatch(
                    batch_id=f"batch-{batch_index}",
                    items=tuple(item for _, item in outcomes),
                    attempted_count=len(chunk),
                    success_offsets=tuple(offset for offset, _ in outcomes),
                    skipped_offsets=tuple(sorted(skipped_offsets)),
                    failures=tuple(failures),
                    next_cursor=next_cursor,
                )
                batch_index += 1
                start = end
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
        finally:
            self._subtitle_dependencies.clear()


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
                if resolved.suffix.casefold() == ".ts" and not _is_transport_stream(resolved):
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


def _is_transport_stream(path: Path) -> bool:
    """Distinguish MPEG transport streams from TypeScript using bounded headers."""
    try:
        with path.open("rb") as stream:
            header = stream.read(5 * 204)
    except OSError:
        return False
    # Standard TS, M2TS timestamps and RS-protected TS packets.
    for stride, start in ((188, 0), (192, 4), (204, 0)):
        if all(
            len(header) > offset + 3
            and header[offset] == 0x47
            and header[offset + 3] & 0x30
            for offset in (start, start + stride, start + 2 * stride)
        ):
            return True
    return False


def _max_size(extension: str) -> int:
    normalized = extension.casefold()
    if normalized in _IMAGE_EXTENSIONS:
        return 8 * 1024 * 1024
    if normalized in _AUDIO_EXTENSIONS:
        return _AUDIO_MAX_SIZE
    if normalized in _VIDEO_EXTENSIONS:
        return _VIDEO_MAX_SIZE
    if normalized == ".pdf":
        return _PDF_MAX_SIZE
    if normalized == ".docx":
        return _DOCX_MAX_SIZE
    if normalized in OFFICE_EXTENSIONS:
        return 20 * 1024 * 1024
    return _TEXT_MAX_SIZE


def _candidate_version_key(candidate: Mapping[str, object]) -> tuple[str, str, str] | None:
    lane = candidate.get("resource_lane")
    stable_id = candidate.get("stable_id")
    revision_id = candidate.get("revision_id")
    if not all(isinstance(value, str) and value for value in (lane, stable_id, revision_id)):
        return None
    return str(lane), str(stable_id), str(revision_id)


def _completed_version_keys(cursor: Mapping[str, object] | None) -> set[tuple[str, str, str]]:
    try:
        completed = _selection_copy(cursor).get("completed", [])
    except Exception:
        return set()
    keys: set[tuple[str, str, str]] = set()
    if isinstance(completed, list):
        for receipt in completed:
            if isinstance(receipt, Mapping):
                key = _candidate_version_key(receipt)
                if key is not None:
                    keys.add(key)
    return keys


def _matching_subtitle_key(
    candidate: Mapping[str, Any],
    *,
    root: Path,
) -> tuple[str, str, str] | None:
    """Return the version of a complete, valid same-name sibling subtitle."""
    try:
        video_path = Path(str(candidate["path"]))
        video_stat = video_path.stat()
        if not stat_module.S_ISREG(video_stat.st_mode):
            return None
        if video_stat.st_size > _VIDEO_MAX_SIZE:
            return None
        if video_stat.st_mtime_ns != candidate.get("mtime_ns") or video_stat.st_size != candidate.get("size"):
            return None
        stem = video_path.stem.casefold()
        matches: list[tuple[int, str, str, Path, str]] = []
        with os.scandir(video_path.parent) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith("~$"):
                    continue
                path = Path(entry.path)
                subtitle_extension = path.suffix.casefold()
                if subtitle_extension not in _VIDEO_SUBTITLE_EXTENSIONS:
                    continue
                if path.stem.casefold() != stem or entry.is_symlink():
                    continue
                resolved = path.resolve()
                if not _inside(resolved, root):
                    continue
                try:
                    stat = resolved.stat()
                except OSError:
                    continue
                if not stat_module.S_ISREG(stat.st_mode):
                    continue
                priority = _VIDEO_SUBTITLE_EXTENSIONS.index(subtitle_extension)
                matches.append((priority, name.casefold(), name, resolved, subtitle_extension))
        if not matches:
            return None
        matches.sort(key=lambda item: (item[0], item[1], item[2]))
        _, _, _, subtitle_path, subtitle_extension = matches[0]
        before = subtitle_path.stat()
        if before.st_size > _max_size(subtitle_extension):
            return None
        raw = _read_checked(subtitle_path, extension=subtitle_extension)
        rendered = render_document(raw, subtitle_extension, str(subtitle_path), _MAX_CONTENT_CHARS)
        content = rendered.get("content")
        if not isinstance(content, str) or not content.strip():
            return None
        metadata = rendered.get("conversion_metadata")
        if rendered.get("content_truncated") or (
            isinstance(metadata, Mapping) and metadata.get("conversion_degraded")
        ):
            return None
        after = subtitle_path.stat()
        if after.st_mtime_ns != before.st_mtime_ns or after.st_size != before.st_size:
            return None
        revision_id = hashlib.sha256(f"{before.st_mtime_ns}:{before.st_size}".encode()).hexdigest()
        key = ("file", os.path.normcase(str(subtitle_path)), revision_id)
        return key
    except Exception:
        return None


def _visual_markers(content: str, images: tuple[dict[str, object], ...]) -> str:
    marked = content + "\n\n" + "\n".join(f"![]({image['id']})" for image in images)
    return marked if len(marked) <= _MAX_CONTENT_CHARS else content


def _store_image(candidate: Mapping[str, Any], *, home: Path, service_id: str, run_id: str):
    from openjiuwen.harness.personal_context.visual_assets import store_visual_asset
    data = _read_checked(Path(str(candidate["path"])), extension=str(candidate["extension"]))
    if _revision_id(data) != candidate["content_revision_id"]:
        raise ValueError("image changed during visual extraction")
    extension = str(candidate["extension"]).casefold()
    if extension not in _PASSTHROUGH_IMAGE_EXTENSIONS:
        data = _normalize_image(data, extension)
    return store_visual_asset(data, home=home, service_id=service_id, run_id=run_id, image_id="image-0")


def _normalize_image(data: bytes, extension: str) -> bytes:
    """Decode one newly supported image and re-encode it as PNG or JPEG.

    Animated and multi-page inputs keep only the first frame or the primary image.
    Cancellation is checked around every expensive stage, and every intermediate
    image is released before returning or raising.
    """
    from PIL import Image, ImageOps

    from openjiuwen.harness.personal_context import visual_assets
    from openjiuwen.harness.personal_context.visual_io import check_visual_io

    expected = _NORMALIZED_IMAGE_FORMATS.get(extension)
    if expected is None:
        raise ValueError("image format is not normalized")
    source = image = converted = None
    try:
        check_visual_io()
        with io.BytesIO(data) as stream, Image.open(stream) as source:
            if source.format != expected:
                raise ValueError("image content does not match its extension")
            if source.width * source.height > _MAX_IMAGE_PIXELS:
                raise ValueError("image dimensions exceed limit")
            check_visual_io()
            source.load()
            if source.width * source.height > _MAX_IMAGE_PIXELS:
                raise ValueError("image dimensions exceed limit")
            check_visual_io()
            image = ImageOps.exif_transpose(source)
            if image is None:
                image = source
            check_visual_io()
            transparent = image.mode in {"RGBA", "LA", "PA"} or (
                image.mode == "P" and image.info.get("transparency") is not None
            )
            converted = image.convert("RGBA" if transparent else "RGB")
            check_visual_io()
            with io.BytesIO() as output:
                if transparent:
                    converted.save(output, format="PNG")
                else:
                    converted.save(output, format="JPEG", quality=90)
                result = output.getvalue()
            check_visual_io()
    except Image.DecompressionBombError as exc:
        raise ValueError("image dimensions exceed limit") from exc
    finally:
        for handle in (converted, image if image is not source else None, source):
            if handle is not None:
                handle.close()
    if len(result) > visual_assets.MAX_IMAGE_BYTES:
        raise ValueError("image exceeds size limit")
    return result


async def _materialize_image_async(candidate: Mapping[str, Any], *, home: Path, service_id: str, run_id: str):
    from openjiuwen.harness.personal_context.visual_io import run_visual_io

    def materialize(*, home, service_id, run_id):
        return _materialize_candidate(candidate)

    try:
        return await run_visual_io(materialize, home=home, service_id=service_id, run_id=run_id)
    except ValueError as exc:
        raise _file_error("local image read failed", exc) from None


async def _materialize_audio_async(
    candidate: Mapping[str, Any],
    *,
    transcriber: Callable[..., Awaitable[dict[str, object]]] | None,
) -> dict[str, Any]:
    """Transcribe one bounded local audio or video file through the host-injected seam."""
    path = Path(str(candidate["path"]))
    extension = str(candidate["extension"])
    is_video = extension.casefold() in _VIDEO_EXTENSIONS
    noun = "视频" if is_video else "音频"
    prefix = f"{noun}转写失败"
    try:
        content_revision_id = await asyncio.to_thread(_hash_checked, path, extension=extension)
    except BaseError as exc:
        raise _file_error(f"{prefix}：{_audio_read_detail(exc, noun=noun)}", exc) from None
    except Exception as exc:
        raise _file_error(f"{prefix}：无法读取{noun}文件", exc) from None
    try:
        current = await asyncio.to_thread(path.stat)
        if current.st_mtime_ns != candidate["mtime_ns"] or current.st_size != candidate["size"]:
            raise _file_error(f"{prefix}：{noun}文件在读取后发生变化")
        if transcriber is None:
            raise _file_error(f"{prefix}：未配置语音识别服务")
        try:
            result = await transcriber(path, extension=extension, expected_revision_id=content_revision_id)
        except (asyncio.CancelledError, Termination):
            raise
        except BaseError as exc:
            if exc.code == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code:
                raise
            raise _file_error(f"{prefix}：语音识别服务返回错误（状态码 {exc.code}）", exc) from None
        except Exception as exc:
            raise _file_error(f"{prefix}：{_audio_error_detail(exc)}", exc) from None
        if not isinstance(result, Mapping):
            raise _file_error(f"{prefix}：转写结果格式无效")
        content = result.get("content")
        if not isinstance(content, str) or not content.strip():
            raise _file_error(f"{prefix}：未识别到可转写的{noun}内容")
        content_truncated = len(content) > _MAX_CONTENT_CHARS
        if content_truncated:
            content = content[:_MAX_CONTENT_CHARS]
        metadata_prefix = "video" if is_video else "audio"
        conversion_metadata: dict[str, object] = {
            f"{metadata_prefix}_transcription": True,
            f"{metadata_prefix}_extension": extension.casefold(),
        }
        for key in ("segment_count", "duration_seconds"):
            value = result.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                conversion_metadata[key] = value
        model = result.get("model")
        if isinstance(model, str) and model.strip():
            conversion_metadata["model"] = model.strip()[:256]
        post_revision = await asyncio.to_thread(_hash_checked, path, extension=extension)
        if post_revision != content_revision_id:
            raise _file_error(f"{prefix}：{noun}文件在转写期间发生变化")
        final = await asyncio.to_thread(path.stat)
        if final.st_mtime_ns != candidate["mtime_ns"] or final.st_size != candidate["size"]:
            raise _file_error(f"{prefix}：{noun}文件在转写期间发生变化")
        return {
            **candidate,
            "content_revision_id": content_revision_id,
            "content": content,
            "raw_snapshot": None,
            "content_truncated": content_truncated,
            "conversion_metadata": conversion_metadata,
        }
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error(f"{prefix}：本地{noun}读取或校验失败", exc) from None


def _audio_error_detail(exc: BaseException) -> str:
    """Return one bounded, single-line detail for an audio transcription failure."""
    detail = getattr(exc, "detail", None)
    text = detail if isinstance(detail, str) and detail.strip() else str(exc)
    text = " ".join(text.split())
    return text[:240] or "未知错误"


def _error_reason(exc: BaseError) -> str:
    """Return the raw reason of one Core error without its status prefix."""
    params = getattr(exc, "params", None)
    if isinstance(params, Mapping):
        raw = params.get("error_msg")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return str(exc.message or "").strip()


def _audio_read_detail(exc: BaseError, *, noun: str = "音频") -> str:
    """Return one Chinese reason for a failed bounded read of a local audio or video file."""
    cause = getattr(exc, "cause", None)
    if isinstance(cause, ValueError):
        return f"{noun}文件超过大小上限"
    if isinstance(cause, OSError) and getattr(cause, "errno", None) == getattr(errno, "ESTALE", 116):
        return f"{noun}文件在读取期间发生变化"
    return f"无法读取{noun}文件"


def _hash_checked(path: Path, *, extension: str) -> str:
    """Hash one bounded file in chunks while checking its metadata before/after."""

    try:
        before = path.stat()
        maximum = _max_size(extension)
        if before.st_size > maximum:
            raise ValueError("file exceeds the provider size limit")

        digest = hashlib.sha256()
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
                digest.update(chunk)
        after = path.stat()
        if after.st_mtime_ns != before.st_mtime_ns or after.st_size != before.st_size or total != before.st_size:
            raise OSError(getattr(errno, "ESTALE", 116), "file changed while it was being read")
        return digest.hexdigest()
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _file_error("local file read failed", exc) from None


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
