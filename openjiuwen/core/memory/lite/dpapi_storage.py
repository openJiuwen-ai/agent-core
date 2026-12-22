# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Windows DPAPI storage for lite memory.

Legacy Markdown and SQLite files are never modified. Secure mode uses sibling
``.dpapi`` files, per-target locks, and an in-memory SQLite connection. Envelope
v1 remains readable; v2 wraps a random AES key with CurrentUser DPAPI.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import tempfile
from typing import Callable, Optional, Union

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes
from filelock import FileLock

from openjiuwen.core.common.security.windows_dpapi import protect_data, unprotect_data

DPAPI_ENV_VAR = "JIUWEN_MEMORY_LITE_DPAPI"
DPAPI_SUFFIX = ".dpapi"
_ENVELOPE_MAGIC = b"OPENJIUWEN-MEMORY-LITE\x00"
_V1_ENVELOPE_VERSION = 1
_ENVELOPE_VERSION = 2
_AES_KEY_BYTES = 32
_GCM_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_MARKDOWN_KIND = "markdown"
_DATABASE_KIND = "sqlite"
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQL_DUMP_MAGIC = b"OPENJIUWEN-MEMORY-LITE-SQL-DUMP\x00"
_SQL_DUMP_VERSION = 1
_SQLITE_VEC_EXTENSION = "sqlite_vec"
_VEC0_MODULE_PATTERN = re.compile(r"\bUSING\s+vec0\s*\(", re.IGNORECASE)
_VIRTUAL_TABLE_PATTERN = re.compile(r"^\s*CREATE\s+VIRTUAL\s+TABLE\b", re.IGNORECASE)
_MOUNT_ESCAPE_PATTERN = re.compile(r"\\([0-7]{3})")


class MemoryLiteSecurityError(RuntimeError):
    """Base error for secure lite-memory storage."""


class MemoryNotMigratedError(MemoryLiteSecurityError):
    """Raised instead of reading a legacy plaintext file in secure mode."""


class MemoryEnvelopeError(MemoryLiteSecurityError):
    """Raised when a protected envelope is malformed or fails verification."""


class MemoryStorageConflictError(MemoryLiteSecurityError):
    """Raised when a protected target changed or the connection must be reloaded."""


class MemoryStorageWriteError(MemoryLiteSecurityError):
    """Raised when SQLite committed in memory but durable state must be reloaded."""


def env_dpapi_enabled() -> bool:
    """Return whether the process environment opts in to DPAPI memory storage."""
    return os.getenv(DPAPI_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def is_dpapi_enabled(settings: Optional[object] = None) -> bool:
    """Resolve explicit ``MemorySettings.dpapi_enabled`` before the environment."""
    configured = getattr(settings, "dpapi_enabled", None) if settings is not None else None
    if configured is not None:
        return bool(configured)
    return env_dpapi_enabled()


def protected_path(path: Union[str, os.PathLike[str]]) -> str:
    """Return the independent encrypted-copy path for a legacy file."""
    return os.fspath(path) + DPAPI_SUFFIX


def protected_file_lock(path: Union[str, os.PathLike[str]]) -> FileLock:
    """Return the shared lock used by readers, writers, and migration for one target."""
    return FileLock(protected_path(path) + ".lock")


def relative_memory_path(path: Union[str, os.PathLike[str]], root: Union[str, os.PathLike[str]]) -> str:
    """Return the stable, slash-separated path used as DPAPI context."""
    absolute_path = os.path.abspath(os.fspath(path))
    absolute_root = os.path.abspath(os.fspath(root))
    return os.path.relpath(absolute_path, absolute_root).replace("\\", "/")


def coding_memory_storage_root(workspace_root: Union[str, os.PathLike[str]], memory_dir: str) -> str:
    """Resolve the top-level coding_memory root shared by nested project workspaces."""
    absolute_dir = os.path.abspath(memory_dir)
    root = os.path.abspath(os.fspath(workspace_root))
    conventional_root = os.path.join(root, "coding_memory")
    try:
        if os.path.commonpath([conventional_root, absolute_dir]) == conventional_root:
            return conventional_root
    except ValueError:
        pass
    drive, tail = os.path.splitdrive(absolute_dir)
    parts = tail.split(os.sep)
    if "coding_memory" in parts:
        index = parts.index("coding_memory")
        return drive + os.sep.join(parts[:index + 1]) or os.sep
    return absolute_dir


def _dpapi_v1_context(relative_path: str, kind: str) -> str:
    return f"openjiuwen.memory-lite.v1/{kind}/{relative_path}"


def _dpapi_key_context(relative_path: str, kind: str) -> str:
    return f"openjiuwen.memory-lite.v2.data-key/{kind}/{relative_path}"


def _gcm_aad(relative_path: str, kind: str) -> bytes:
    return f"openjiuwen.memory-lite.v2/{kind}/{relative_path}".encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wrap_data_key(data_key: bytes, relative_path: str, kind: str) -> bytes:
    if len(data_key) != _AES_KEY_BYTES:
        raise ValueError("AES-256 data keys must contain exactly 32 bytes")
    return protect_data(data_key, context=_dpapi_key_context(relative_path, kind))


def _encode_envelope(
    plaintext: bytes,
    relative_path: str,
    kind: str,
    *,
    data_key: bytes,
    wrapped_data_key: bytes,
) -> bytes:
    nonce = get_random_bytes(_GCM_NONCE_BYTES)
    cipher = AES.new(data_key, AES.MODE_GCM, nonce=nonce, mac_len=_GCM_TAG_BYTES)
    cipher.update(_gcm_aad(relative_path, kind))
    ciphertext, tag = cipher.encrypt_and_digest(plaintext)
    header = {
        "version": _ENVELOPE_VERSION,
        "kind": kind,
        "path": relative_path,
        "cipher": "AES-256-GCM",
        "key_wrap": "DPAPI-CurrentUser",
        "wrapped_key": base64.b64encode(wrapped_data_key).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }
    return _ENVELOPE_MAGIC + json.dumps(
        header, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _parse_envelope_header(envelope: bytes, relative_path: str, kind: str) -> dict:
    if not envelope.startswith(_ENVELOPE_MAGIC):
        raise MemoryEnvelopeError("Not an openJiuwen lite-memory DPAPI envelope")
    try:
        header = json.loads(envelope[len(_ENVELOPE_MAGIC):].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MemoryEnvelopeError("Invalid lite-memory DPAPI envelope header") from exc
    if not isinstance(header, dict):
        raise MemoryEnvelopeError("Lite-memory DPAPI envelope header must be an object")
    if header.get("kind") != kind or header.get("path") != relative_path:
        raise MemoryEnvelopeError("Lite-memory DPAPI path or content kind does not match")
    return header


def _decode_base64_field(header: dict, name: str) -> bytes:
    try:
        return base64.b64decode(header[name], validate=True)
    except (KeyError, TypeError, binascii.Error) as exc:
        raise MemoryEnvelopeError(f"Invalid lite-memory DPAPI field: {name}") from exc


def _verify_legacy_plaintext_hash(plaintext: bytes, header: dict, *, required: bool) -> None:
    expected_hash = header.get("plaintext_sha256")
    if expected_hash is None and not required:
        return
    if not isinstance(expected_hash, str) or not hmac.compare_digest(_sha256(plaintext), expected_hash):
        raise MemoryEnvelopeError("Lite-memory DPAPI plaintext hash does not match")


def _decode_envelope_details(
    envelope: bytes,
    relative_path: str,
    kind: str,
    *,
    data_key: Optional[bytes] = None,
) -> tuple[bytes, Optional[bytes], Optional[bytes]]:
    header = _parse_envelope_header(envelope, relative_path, kind)
    version = header.get("version")
    if version == _V1_ENVELOPE_VERSION:
        protected = _decode_base64_field(header, "ciphertext")
        plaintext = unprotect_data(protected, context=_dpapi_v1_context(relative_path, kind))
        _verify_legacy_plaintext_hash(plaintext, header, required=True)
        return plaintext, None, None
    if version != _ENVELOPE_VERSION:
        raise MemoryEnvelopeError(f"Unsupported lite-memory DPAPI version: {version!r}")
    if header.get("cipher") != "AES-256-GCM" or header.get("key_wrap") != "DPAPI-CurrentUser":
        raise MemoryEnvelopeError("Unsupported lite-memory cipher or key wrapping")

    wrapped_data_key = _decode_base64_field(header, "wrapped_key")
    if data_key is None:
        data_key = unprotect_data(wrapped_data_key, context=_dpapi_key_context(relative_path, kind))
    if len(data_key) != _AES_KEY_BYTES:
        raise MemoryEnvelopeError("Unwrapped lite-memory data key is not 32 bytes")
    nonce = _decode_base64_field(header, "nonce")
    tag = _decode_base64_field(header, "tag")
    ciphertext = _decode_base64_field(header, "ciphertext")
    if len(nonce) != _GCM_NONCE_BYTES or len(tag) != _GCM_TAG_BYTES:
        raise MemoryEnvelopeError("Invalid AES-GCM nonce or authentication tag length")
    try:
        cipher = AES.new(data_key, AES.MODE_GCM, nonce=nonce, mac_len=_GCM_TAG_BYTES)
        cipher.update(_gcm_aad(relative_path, kind))
        plaintext = cipher.decrypt_and_verify(ciphertext, tag)
    except (TypeError, ValueError) as exc:
        raise MemoryEnvelopeError("Lite-memory AES-GCM authentication failed") from exc
    # Early v2 envelopes carried this field. Verify it when present, but new v2
    # envelopes rely on GCM alone and do not expose an offline guessing oracle.
    _verify_legacy_plaintext_hash(plaintext, header, required=False)
    return plaintext, data_key, wrapped_data_key


def _decode_envelope(
    envelope: bytes,
    relative_path: str,
    kind: str,
    *,
    data_key: Optional[bytes] = None,
) -> bytes:
    return _decode_envelope_details(envelope, relative_path, kind, data_key=data_key)[0]


def _read_envelope(path: str, root: str, kind: str) -> tuple[bytes, bytes, str]:
    encrypted_path = protected_path(path)
    if not os.path.isfile(encrypted_path):
        if os.path.exists(path):
            raise MemoryNotMigratedError(
                f"Secure memory has not been migrated: {path}; expected {encrypted_path}"
            )
        raise FileNotFoundError(encrypted_path)
    with open(encrypted_path, "rb") as encrypted_file:
        envelope = encrypted_file.read()
    relative_path = relative_memory_path(path, root)
    return _decode_envelope(envelope, relative_path, kind), envelope, _sha256(envelope)


def read_protected_bytes(
    path: Union[str, os.PathLike[str]],
    root: Union[str, os.PathLike[str]],
    *,
    kind: str,
) -> bytes:
    """Decrypt a sibling copy, never falling back to the legacy source."""
    return _read_envelope(os.fspath(path), os.fspath(root), kind)[0]


def read_protected_markdown(
    path: Union[str, os.PathLike[str]], root: Union[str, os.PathLike[str]]
) -> str:
    """Read UTF-8 Markdown exclusively from its protected sibling."""
    return read_protected_bytes(path, root, kind=_MARKDOWN_KIND).decode("utf-8", errors="replace")


def read_protected_markdown_snapshot(
    path: Union[str, os.PathLike[str]], root: Union[str, os.PathLike[str]]
) -> tuple[str, str]:
    """Return Markdown and the authenticated envelope hash for optimistic updates."""
    plaintext, _, envelope_hash = _read_envelope(os.fspath(path), os.fspath(root), _MARKDOWN_KIND)
    return plaintext.decode("utf-8", errors="replace"), envelope_hash


def _current_protected_sha256(path: str) -> Optional[str]:
    encrypted_path = protected_path(path)
    if not os.path.isfile(encrypted_path):
        return None
    with open(encrypted_path, "rb") as encrypted_file:
        return _sha256(encrypted_file.read())


def _verify_expected_hash(path: str, expected_protected_sha256: Optional[str]) -> None:
    if expected_protected_sha256 is not None:
        current = _current_protected_sha256(path)
        if current != expected_protected_sha256:
            raise MemoryStorageConflictError(f"Protected memory changed before replacement: {path}")


def _write_envelope_atomic(
    path: Union[str, os.PathLike[str]],
    root: Union[str, os.PathLike[str]],
    plaintext: bytes,
    *,
    kind: str,
    data_key: Optional[bytes] = None,
    wrapped_data_key: Optional[bytes] = None,
    expected_protected_sha256: Optional[str] = None,
) -> str:
    """Write and verify an envelope; callers hold ``protected_file_lock(path)``."""
    legacy_path = os.path.abspath(os.fspath(path))
    encrypted_path = protected_path(legacy_path)
    relative_path = relative_memory_path(legacy_path, root)
    _verify_expected_hash(legacy_path, expected_protected_sha256)
    if data_key is None:
        data_key = get_random_bytes(_AES_KEY_BYTES)
    if wrapped_data_key is None:
        wrapped_data_key = _wrap_data_key(data_key, relative_path, kind)
    envelope = _encode_envelope(
        plaintext,
        relative_path,
        kind,
        data_key=data_key,
        wrapped_data_key=wrapped_data_key,
    )
    parent = os.path.dirname(encrypted_path) or "."
    os.makedirs(parent, exist_ok=True)

    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(encrypted_path)}.", suffix=".tmp", dir=parent
    )
    replaced = False
    try:
        with os.fdopen(file_descriptor, "wb") as temporary_file:
            temporary_file.write(envelope)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        with open(temporary_path, "rb") as temporary_file:
            written_envelope = temporary_file.read()
        if _decode_envelope(written_envelope, relative_path, kind, data_key=data_key) != plaintext:
            raise MemoryEnvelopeError("Protected write verification failed before replacement")

        _verify_expected_hash(legacy_path, expected_protected_sha256)
        os.replace(temporary_path, encrypted_path)
        replaced = True
        with open(encrypted_path, "rb") as encrypted_file:
            final_envelope = encrypted_file.read()
        if _decode_envelope(final_envelope, relative_path, kind, data_key=data_key) != plaintext:
            raise MemoryEnvelopeError("Protected write verification failed after replacement")
        return _sha256(final_envelope)
    finally:
        if not replaced:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def transform_protected_markdown(
    path: Union[str, os.PathLike[str]],
    root: Union[str, os.PathLike[str]],
    transform: Callable[[str], str],
    *,
    expected_protected_sha256: Optional[str] = None,
) -> str:
    """Atomically read, transform, and replace one protected Markdown target."""
    legacy_path = os.fspath(path)
    root = os.fspath(root)
    with protected_file_lock(legacy_path):
        _verify_expected_hash(legacy_path, expected_protected_sha256)
        if os.path.isfile(protected_path(legacy_path)):
            current = read_protected_markdown(legacy_path, root)
        elif os.path.exists(legacy_path):
            raise MemoryNotMigratedError(f"Refusing to replace unmigrated secure memory: {legacy_path}")
        else:
            current = ""
        updated = transform(current)
        _write_envelope_atomic(
            legacy_path,
            root,
            updated.encode("utf-8"),
            kind=_MARKDOWN_KIND,
            expected_protected_sha256=expected_protected_sha256,
        )
        return updated


def write_protected_markdown(
    path: Union[str, os.PathLike[str]],
    root: Union[str, os.PathLike[str]],
    content: str,
    *,
    append: bool = False,
    prepend_newline: bool = False,
    expected_protected_sha256: Optional[str] = None,
) -> None:
    """Write only the protected Markdown sibling, leaving legacy Markdown untouched."""
    def replace(current: str) -> str:
        if append:
            return current + ("\n" if prepend_newline else "") + content
        return content

    transform_protected_markdown(
        path,
        root,
        replace,
        expected_protected_sha256=expected_protected_sha256,
    )


def protected_markdown_to_logical_path(filename: str) -> Optional[str]:
    """Map ``name.md.dpapi`` to ``name.md``; ignore unrelated files."""
    if filename.endswith(DPAPI_SUFFIX):
        logical_name = filename[:-len(DPAPI_SUFFIX)]
        if logical_name.endswith(".md"):
            return logical_name
    if filename.endswith(".md"):
        return filename
    return None


def _normalize_sqlite_image_for_memory(database_image: bytes) -> bytes:
    """Clear on-disk WAL header flags before using an image in ``:memory:``."""
    if len(database_image) >= 100 and database_image.startswith(_SQLITE_HEADER):
        normalized = bytearray(database_image)
        normalized[18] = 1
        normalized[19] = 1
        return bytes(normalized)
    return database_image


def _sqlite_serialize_api_available() -> bool:
    """Return whether this Python build exposes the optional binary serializer."""
    return callable(getattr(sqlite3.Connection, "serialize", None))


def _sqlite_deserialize_api_available() -> bool:
    """Return whether this Python build exposes the optional binary deserializer."""
    return callable(getattr(sqlite3.Connection, "deserialize", None))


def _virtual_table_schemas(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    cursor = connection.cursor()
    try:
        rows = cursor.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
    finally:
        cursor.close()
    return [
        (row[0], row[1])
        for row in rows
        if _VIRTUAL_TABLE_PATTERN.match(row[1])
    ]


def _sql_dump_extensions(virtual_schemas: list[tuple[str, str]]) -> list[str]:
    if any(_VEC0_MODULE_PATTERN.search(sql) for _, sql in virtual_schemas):
        return [_SQLITE_VEC_EXTENSION]
    return []


def _load_sql_dump_extensions(connection: sqlite3.Connection, extensions: list[str]) -> None:
    for extension in extensions:
        if extension != _SQLITE_VEC_EXTENSION:
            raise MemoryEnvelopeError(f"Unsupported SQL dump extension: {extension!r}")
        try:
            import sqlite_vec

            connection.enable_load_extension(True)
            try:
                sqlite_vec.load(connection)
            finally:
                connection.enable_load_extension(False)
        except Exception as exc:
            raise MemoryEnvelopeError("sqlite-vec is required to restore this memory database") from exc


def _quote_sql_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _sql_value_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        if "\x00" in value:
            encoded = value.encode("utf-8").hex()
            return f"CAST(X'{encoded}' AS TEXT)"
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bytes):
        return f"X'{value.hex()}'"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NULL"
        if math.isinf(value):
            return "9e999" if value > 0 else "-9e999"
        return repr(value)
    raise MemoryEnvelopeError(f"Unsupported SQLite value type: {type(value).__name__}")


def _iter_table_inserts(schema_cursor, data_cursor, table_name: str, has_rowid: Optional[bool]):
    quoted_name = _quote_sql_identifier(table_name)
    columns = schema_cursor.execute(f"PRAGMA table_info({quoted_name})").fetchall()
    column_names = [row[1] for row in columns]
    if not column_names:
        return
    if has_rowid is None:
        raise MemoryEnvelopeError(f"Could not determine SQLite rowid layout for table: {table_name}")
    select_names = list(column_names)
    if has_rowid:
        lower_names = {name.lower() for name in column_names}
        rowid_name = None
        for candidate in ("_rowid_", "rowid", "oid"):
            if candidate not in lower_names:
                rowid_name = candidate
                break
        if rowid_name is None:
            raise MemoryEnvelopeError(f"Cannot access the SQLite rowid for table: {table_name}")
        select_names.insert(0, rowid_name)
    quoted_columns = ", ".join(_quote_sql_identifier(name) for name in select_names)
    prefix = f"INSERT INTO {quoted_name} ({quoted_columns}) VALUES ("
    query = f"SELECT {quoted_columns} FROM {quoted_name}"
    for row in data_cursor.execute(query):
        values = ", ".join(_sql_value_literal(value) for value in row)
        yield prefix + values + ");"


def _iter_sql_dump(connection: sqlite3.Connection):
    """Generate a lossless SQL dump using only DB-API cursor operations."""
    schema_cursor = connection.cursor()
    data_cursor = connection.cursor()
    try:
        yield "BEGIN TRANSACTION;"
        tables = schema_cursor.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
        table_names = {row[0] for row in tables}
        rowid_tables = {}
        for row in schema_cursor.execute(
            "SELECT name, wr FROM pragma_table_list WHERE schema = 'main'"
        ):
            rowid_tables[row[0]] = row[1] == 0
        for table_name, sql in tables:
            if table_name in {"sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}:
                continue
            if _VIRTUAL_TABLE_PATTERN.match(sql):
                # The caller replaces this portable marker with the actual DDL.
                yield "PRAGMA writable_schema=ON;"
                yield "INSERT INTO sqlite_master VALUES('table', 'virtual', 'virtual', 0, 'virtual');"
                continue
            yield sql + ";"
            yield from _iter_table_inserts(
                schema_cursor,
                data_cursor,
                table_name,
                rowid_tables.get(table_name),
            )

        if "sqlite_sequence" in table_names:
            has_sequence_rows = data_cursor.execute(
                "SELECT EXISTS(SELECT 1 FROM sqlite_sequence)"
            ).fetchone()[0]
            if has_sequence_rows:
                yield "DELETE FROM sqlite_sequence;"
                yield from _iter_table_inserts(
                    schema_cursor,
                    data_cursor,
                    "sqlite_sequence",
                    rowid_tables.get("sqlite_sequence"),
                )

        schema_objects = schema_cursor.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type IN ('view', 'index', 'trigger') AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
        for row in schema_objects:
            yield row[0] + ";"
        if "sqlite_stat1" in table_names or "sqlite_stat4" in table_names:
            # Statistics are derived data. Rebuild them for the destination
            # driver instead of restoring stat4 where SQLite does not support it.
            yield "ANALYZE;"
        yield "COMMIT;"
    finally:
        schema_cursor.close()
        data_cursor.close()


def _serialize_sql_dump(connection: sqlite3.Connection) -> bytes:
    """Serialize committed state as portable SQL, including virtual-table shadow data."""
    virtual_schemas = _virtual_table_schemas(connection)
    _load_sql_dump_extensions(connection, _sql_dump_extensions(virtual_schemas))
    schema_by_name = iter(sql for _, sql in virtual_schemas)
    virtual_insert_prefixes = tuple(
        f'INSERT INTO "{name.replace(chr(34), chr(34) * 2)}"'
        for name, _ in virtual_schemas
    )
    statements = []
    for statement in _iter_sql_dump(connection):
        # stdlib iterdump writes virtual tables through sqlite_master. That only
        # becomes usable after reopening a file, which an in-memory database
        # cannot do. Instantiate the module instead and restore its shadow rows.
        if statement.startswith("PRAGMA writable_schema="):
            continue
        if statement.startswith("INSERT INTO sqlite_master"):
            statement = next(schema_by_name) + ";"
        elif statement.startswith(virtual_insert_prefixes):
            # Shadow rows below carry the exact index. Logical inserts would
            # duplicate vec0 rows and cannot reconstruct contentless FTS text.
            continue
        elif statement.startswith("CREATE TABLE ") and not statement.startswith(
            "CREATE TABLE IF NOT EXISTS "
        ):
            # Modules create their shadow tables. IF NOT EXISTS is a no-op for
            # those tables and still creates ordinary tables on an empty target.
            statement = "CREATE TABLE IF NOT EXISTS " + statement[len("CREATE TABLE "):]
        elif statement.startswith("INSERT INTO "):
            # FTS and vec0 create default configuration rows before their saved
            # shadow rows are restored. REPLACE overwrites only those defaults;
            # the destination otherwise starts empty and triggers come last.
            statement = "INSERT OR REPLACE INTO " + statement[len("INSERT INTO "):]
        statements.append(statement)

    header = {
        "version": _SQL_DUMP_VERSION,
        "extensions": _sql_dump_extensions(virtual_schemas),
    }
    encoded_header = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _SQL_DUMP_MAGIC + encoded_header + b"\n" + "\n".join(statements).encode("utf-8")


def _serialize_sqlite_image(connection: sqlite3.Connection) -> bytes:
    """Prefer the native image, with a tagged in-memory SQL fallback."""
    if _sqlite_serialize_api_available() and _sqlite_deserialize_api_available():
        return connection.serialize()
    return _serialize_sql_dump(connection)


def _parse_sql_dump(database_image: bytes) -> tuple[list[str], str]:
    try:
        encoded_header, encoded_script = database_image[len(_SQL_DUMP_MAGIC):].split(b"\n", 1)
        header = json.loads(encoded_header.decode("utf-8"))
        script = encoded_script.decode("utf-8")
    except ValueError as exc:
        raise MemoryEnvelopeError("Invalid lite-memory SQL dump header or encoding") from exc
    if not isinstance(header, dict) or header.get("version") != _SQL_DUMP_VERSION:
        raise MemoryEnvelopeError("Unsupported lite-memory SQL dump version")
    extensions = header.get("extensions")
    if not isinstance(extensions, list) or any(not isinstance(item, str) for item in extensions):
        raise MemoryEnvelopeError("Invalid lite-memory SQL dump extension list")
    return extensions, script


def _restore_sql_dump(connection: sqlite3.Connection, database_image: bytes) -> None:
    extensions, script = _parse_sql_dump(database_image)
    _load_sql_dump_extensions(connection, extensions)
    restored = sqlite3.connect(":memory:")
    try:
        _load_sql_dump_extensions(restored, extensions)
        restored.executescript(script)
        # Backup replaces the complete destination, so reload cannot retain
        # rows or tables deleted from the newer durable image.
        restored.backup(connection)
    finally:
        restored.close()


def _is_tmpfs_mount(path: str) -> bool:
    """Verify the nearest mount of a Linux path is RAM-only tmpfs."""
    target = os.path.realpath(path)
    nearest_length = -1
    nearest_type = None
    with open("/proc/self/mounts", encoding="utf-8") as mounts:
        for line in mounts:
            fields = line.split()
            if len(fields) < 3:
                continue
            mount_point = _MOUNT_ESCAPE_PATTERN.sub(
                lambda match: chr(int(match.group(1), 8)),
                fields[1],
            )
            try:
                contained = os.path.commonpath([target, mount_point]) == mount_point
            except ValueError:
                continue
            if contained and len(mount_point) > nearest_length:
                nearest_length = len(mount_point)
                nearest_type = fields[2]
    return nearest_type == "tmpfs"


def _restore_binary_without_deserialize(connection: sqlite3.Connection, database_image: bytes) -> None:
    """Read legacy images through RAM-only Linux storage, never a disk file."""
    if not os.path.isdir("/dev/shm") or not _is_tmpfs_mount("/dev/shm"):
        raise MemoryEnvelopeError(
            "This SQLite build cannot restore a legacy binary envelope without deserialize; "
            "a verified Linux tmpfs at /dev/shm is required"
        )
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=".openjiuwen-memory-lite-",
        dir="/dev/shm",
    )
    source = None
    unlinked = False
    try:
        remaining = memoryview(database_image)
        while remaining:
            written = os.write(file_descriptor, remaining)
            remaining = remaining[written:]
        os.lseek(file_descriptor, 0, os.SEEK_SET)
        uri = f"file:{temporary_path}?mode=ro&immutable=1"
        source = sqlite3.connect(uri, uri=True)
        # mkstemp enforces owner-only access. Unlink immediately after SQLite
        # opens the RAM inode so no named plaintext copy remains available.
        os.unlink(temporary_path)
        unlinked = True
        source.execute("PRAGMA query_only=ON")
        source.backup(connection)
    finally:
        if source is not None:
            source.close()
        if not unlinked:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
        os.close(file_descriptor)


def _deserialize_sqlite_image(connection: sqlite3.Connection, database_image: bytes) -> None:
    """Dispatch by an explicit payload tag; SQL text is never treated as an image."""
    try:
        if database_image.startswith(_SQL_DUMP_MAGIC):
            _restore_sql_dump(connection, database_image)
            return
        if not database_image.startswith(_SQLITE_HEADER):
            raise MemoryEnvelopeError("Decrypted database is neither a SQLite image nor a tagged SQL dump")
        normalized = _normalize_sqlite_image_for_memory(database_image)
        if _sqlite_deserialize_api_available():
            connection.deserialize(normalized)
        else:
            _restore_binary_without_deserialize(connection, normalized)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise MemoryEnvelopeError("Could not restore the decrypted lite-memory database") from exc


class DpapiSQLiteConnection(sqlite3.Connection):
    """In-memory SQLite with an explicit durable-state recovery state machine."""

    def __init__(
        self,
        database_path: str,
        root: str,
        *,
        timeout: float = 5.0,
        check_same_thread: bool = False,
    ):
        super().__init__(":memory:", timeout=timeout, check_same_thread=check_same_thread)
        self.row_factory = sqlite3.Row
        self._database_path = os.path.abspath(database_path)
        self._root = os.path.abspath(root)
        self._encrypted_path = protected_path(self._database_path)
        self._commit_lock = protected_file_lock(self._database_path)
        self._state = "open"
        self._data_key: Optional[bytes] = None
        self._wrapped_data_key: Optional[bytes] = None
        self._protected_sha256: Optional[str] = None

        if os.path.isfile(self._encrypted_path):
            database_image, encrypted_image = self._read_current_database_image()
            try:
                _deserialize_sqlite_image(self, database_image)
            except MemoryEnvelopeError as exc:
                raise MemoryEnvelopeError(
                    f"Invalid decrypted SQLite image: {self._database_path}"
                ) from exc
            self._protected_sha256 = _sha256(encrypted_image)
        elif os.path.exists(self._database_path):
            raise MemoryNotMigratedError(
                f"Secure memory database has not been migrated: {self._database_path}"
            )

        self._configure_connection()
        self._last_verified_image = _serialize_sqlite_image(self)

    def _configure_connection(self) -> None:
        super().execute("PRAGMA busy_timeout=10000")
        super().execute("PRAGMA journal_mode=MEMORY")
        super().execute("PRAGMA foreign_keys=ON")
        super().execute("PRAGMA temp_store=MEMORY")

    def _read_current_database_image(self) -> tuple[bytes, bytes]:
        with open(self._encrypted_path, "rb") as encrypted_file:
            encrypted_image = encrypted_file.read()
        relative_path = relative_memory_path(self._database_path, self._root)
        database_image, self._data_key, self._wrapped_data_key = _decode_envelope_details(
            encrypted_image, relative_path, _DATABASE_KIND
        )
        return database_image, encrypted_image

    def _require_open(self) -> None:
        if self._state == "needs_reload":
            raise MemoryStorageConflictError(
                f"Protected memory connection requires reload before further SQL: {self._database_path}"
            )

    def execute(self, *args, **kwargs):
        self._require_open()
        return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._require_open()
        return super().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        self._require_open()
        return super().executescript(*args, **kwargs)

    def disk_changed(self) -> bool:
        """Whether this connection must reload the latest authenticated image."""
        if self._state == "needs_reload":
            return True
        with self._commit_lock:
            return _current_protected_sha256(self._database_path) != self._protected_sha256

    def reload(self) -> None:
        """Discard local state and restore the latest verified durable image."""
        with self._commit_lock:
            if not os.path.isfile(self._encrypted_path):
                self._state = "needs_reload"
                raise MemoryStorageConflictError(
                    f"Protected memory database has no durable image; reopen required: {self._database_path}"
                )
            super().rollback()
            database_image, encrypted_image = self._read_current_database_image()
            try:
                _deserialize_sqlite_image(self, database_image)
            except MemoryEnvelopeError as exc:
                self._state = "needs_reload"
                raise MemoryStorageConflictError(
                    f"Could not reload protected memory database: {self._database_path}"
                ) from exc
            self._configure_connection()
            self._protected_sha256 = _sha256(encrypted_image)
            self._last_verified_image = _serialize_sqlite_image(self)
            self._state = "open"

    def commit(self) -> None:
        self._require_open()
        with self._commit_lock:
            current_protected_sha256 = _current_protected_sha256(self._database_path)
            if current_protected_sha256 != self._protected_sha256:
                self._state = "needs_reload"
                super().rollback()
                raise MemoryStorageConflictError(
                    f"Protected memory database changed after it was opened: {self._database_path}"
                )
            try:
                super().commit()
                database_image = _serialize_sqlite_image(self)
                if database_image == self._last_verified_image:
                    return
                if self._data_key is None:
                    self._data_key = get_random_bytes(_AES_KEY_BYTES)
                    self._wrapped_data_key = _wrap_data_key(
                        self._data_key,
                        relative_memory_path(self._database_path, self._root),
                        _DATABASE_KIND,
                    )
                new_protected_sha256 = _write_envelope_atomic(
                    self._database_path,
                    self._root,
                    database_image,
                    kind=_DATABASE_KIND,
                    data_key=self._data_key,
                    wrapped_data_key=self._wrapped_data_key,
                    expected_protected_sha256=self._protected_sha256,
                )
            except MemoryStorageConflictError:
                self._state = "needs_reload"
                raise
            except Exception as exc:
                # sqlite3.commit() cannot be rolled back at this point. Block all
                # later SQL until reload replaces the possibly committed image.
                self._state = "needs_reload"
                raise MemoryStorageWriteError(
                    f"Protected memory database requires reload after commit failure: {self._database_path}"
                ) from exc

            self._protected_sha256 = new_protected_sha256
            self._last_verified_image = database_image
            self._state = "open"


def open_dpapi_database(db_path: str, root: str) -> DpapiSQLiteConnection:
    """Open a secure database without creating or reading a plaintext SQLite file."""
    parent = os.path.dirname(db_path) or "."
    os.makedirs(parent, exist_ok=True)
    return DpapiSQLiteConnection(db_path, root)


__all__ = [
    "DPAPI_ENV_VAR",
    "DPAPI_SUFFIX",
    "DpapiSQLiteConnection",
    "MemoryEnvelopeError",
    "MemoryLiteSecurityError",
    "MemoryNotMigratedError",
    "MemoryStorageConflictError",
    "MemoryStorageWriteError",
    "coding_memory_storage_root",
    "env_dpapi_enabled",
    "is_dpapi_enabled",
    "open_dpapi_database",
    "protected_file_lock",
    "protected_markdown_to_logical_path",
    "protected_path",
    "read_protected_markdown",
    "read_protected_markdown_snapshot",
    "relative_memory_path",
    "transform_protected_markdown",
    "write_protected_markdown",
]
