# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.memory.lite import migrate_memory_lite_data_root, migrate_memory_lite_to_dpapi
from openjiuwen.core.memory.lite.coding_memory_tool_context import CodingMemoryToolContext
from openjiuwen.core.memory.lite.coding_memory_tool_ops import (
    coding_memory_edit_with_context,
    coding_memory_read_with_context,
    coding_memory_write_with_context,
)
from openjiuwen.core.memory.lite.config import MemorySettings
from openjiuwen.core.memory.lite.dpapi_storage import (
    DPAPI_ENV_VAR,
    MemoryEnvelopeError,
    MemoryNotMigratedError,
    MemoryStorageConflictError,
    is_dpapi_enabled,
    open_dpapi_database,
    protected_path,
    read_protected_markdown,
    write_protected_markdown,
)
from openjiuwen.core.memory.lite.manager import MemoryIndexManager
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import (
    edit_memory_with_context,
    read_memory_with_context,
    write_memory_with_context,
)
from openjiuwen.core.memory.lite import dpapi_storage


@pytest.fixture(autouse=True)
def deterministic_dpapi(monkeypatch):
    """Platform-independent, authenticated test double; real DPAPI has a separate test."""

    def protect(data: bytes, *, context=None, optional_entropy=None) -> bytes:
        key_material = (context or "").encode("utf-8") + (optional_entropy or b"")
        return hashlib.sha256(key_material).digest() + data[::-1]

    def unprotect(data: bytes, *, context=None, optional_entropy=None) -> bytes:
        key_material = (context or "").encode("utf-8") + (optional_entropy or b"")
        if len(data) < 32 or data[:32] != hashlib.sha256(key_material).digest():
            raise RuntimeError("DPAPI test double rejected context or ciphertext")
        return data[32:][::-1]

    monkeypatch.setattr(dpapi_storage, "protect_data", protect)
    monkeypatch.setattr(dpapi_storage, "unprotect_data", unprotect)


class FakeWorkspace:
    def __init__(self, root: Path, node_name: str = "memory"):
        self.root_path = str(root)
        self.node_name = node_name
        self.node_path = root / node_name
        self.node_path.mkdir(parents=True, exist_ok=True)

    def get_node_path(self, name: str):
        if name == self.node_name:
            return str(self.node_path)
        if name == "USER.md":
            return str(Path(self.root_path) / "USER.md")
        return None

    def get_directory(self, name: str):
        return {"daily_memory": "daily_memory", "MEMORY.md": "MEMORY.md"}.get(name)


class FakeFileSystem:
    async def read_file(self, path: str, line_range=None):
        content = Path(path).read_text(encoding="utf-8")
        if line_range is not None:
            first, last = line_range
            rows = content.split("\n")
            content = "\n".join(rows[first - 1:last if last >= 0 else None])
        return SimpleNamespace(data=SimpleNamespace(content=content))


class FakeSysOperation:
    def __init__(self):
        self._fs = FakeFileSystem()

    def fs(self):
        return self._fs


def make_settings(secure: bool) -> MemorySettings:
    return MemorySettings(
        dpapi_enabled=secure,
        sources=["memory"],
        store={"path": "memory.db", "vector": {"enabled": False}, "fts": {"enabled": True}},
        sync={
            "watch": False,
            "watchDebounceMs": 2000,
            "onSearch": False,
            "onSessionStart": False,
            "intervalMinutes": 0,
        },
    )


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def force_sql_dump_fallback(monkeypatch, *, block_native_methods: bool = False) -> None:
    """Inject the CI capability gap even on a Windows build that has both APIs."""
    monkeypatch.setattr(dpapi_storage, "_sqlite_serialize_api_available", lambda: False)
    monkeypatch.setattr(dpapi_storage, "_sqlite_deserialize_api_available", lambda: False)
    if block_native_methods:
        def unavailable_api_must_not_be_used(self, *args, **kwargs):
            raise AssertionError("an unavailable SQLite API was used by the SQL fallback")

        for method_name in ("serialize", "deserialize", "iterdump"):
            monkeypatch.setattr(
                dpapi_storage.DpapiSQLiteConnection,
                method_name,
                unavailable_api_must_not_be_used,
                raising=False,
            )

        original_connect = sqlite3.connect

        class ConnectionWithoutIterdump(sqlite3.Connection):
            def iterdump(self, *args, **kwargs):
                raise AssertionError("the SQL fallback called the unavailable iterdump API")

        def connect_without_iterdump(*args, **kwargs):
            kwargs["factory"] = ConnectionWithoutIterdump
            return original_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect_without_iterdump)


def envelope_header(path: Path) -> dict:
    encrypted = path.read_bytes()
    assert encrypted.startswith(dpapi_storage._ENVELOPE_MAGIC)
    return json.loads(encrypted[len(dpapi_storage._ENVELOPE_MAGIC):].decode("utf-8"))


def write_v1_envelope(path: Path, root: Path, plaintext: bytes, kind: str) -> None:
    relative_path = dpapi_storage.relative_memory_path(path, root)
    protected = dpapi_storage.protect_data(
        plaintext,
        context=f"openjiuwen.memory-lite.v1/{kind}/{relative_path}",
    )
    header = {
        "version": 1,
        "kind": kind,
        "path": relative_path,
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "ciphertext": base64.b64encode(protected).decode("ascii"),
    }
    Path(protected_path(path)).write_bytes(
        dpapi_storage._ENVELOPE_MAGIC
        + json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def coding_content(name: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {name} description\ntype: project\n---\n{body}"


@pytest.mark.asyncio
async def test_general_markdown_secure_crud_preserves_legacy_and_never_falls_back(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    memory_dir = workspace.node_path
    legacy = memory_dir / "MEMORY.md"
    legacy.write_text("upgrade-before-secret", encoding="utf-8")
    original_hash = file_hash(legacy)

    migration = migrate_memory_lite_to_dpapi(memory_root=memory_dir)
    assert migration.complete
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True))

    read_result = await read_memory_with_context(ctx, "MEMORY.md")
    assert read_result["success"] is True
    assert read_result["content"] == "upgrade-before-secret"

    write_result = await write_memory_with_context(ctx, "MEMORY.md", "new-secure-secret")
    assert write_result["success"] is True
    assert file_hash(legacy) == original_hash
    assert b"new-secure-secret" not in Path(protected_path(legacy)).read_bytes()

    edit_result = await edit_memory_with_context(ctx, "MEMORY.md", "new-secure", "edited-secure")
    assert edit_result["success"] is True
    append_result = await write_memory_with_context(ctx, "MEMORY.md", "tail", append=True)
    assert append_result["success"] is True
    read_result = await read_memory_with_context(ctx, "MEMORY.md")
    assert read_result["content"] == "edited-secure-secret\ntail"
    assert legacy.read_text(encoding="utf-8") == "upgrade-before-secret"

    Path(protected_path(legacy)).write_bytes(b"corrupt ciphertext")
    failed_read = await read_memory_with_context(ctx, "MEMORY.md")
    assert failed_read["success"] is False
    assert failed_read["content"] == ""
    assert "upgrade-before-secret" not in failed_read.get("content", "")


@pytest.mark.asyncio
async def test_secure_read_and_write_require_migration_of_existing_plaintext(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    legacy = workspace.node_path / "MEMORY.md"
    legacy.write_text("legacy-only", encoding="utf-8")
    original_hash = file_hash(legacy)
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True))

    with pytest.raises(MemoryNotMigratedError):
        read_protected_markdown(str(legacy), str(workspace.node_path))
    read_result = await read_memory_with_context(ctx, "MEMORY.md")
    write_result = await write_memory_with_context(ctx, "MEMORY.md", "must-not-replace")

    assert read_result["success"] is False
    assert write_result["success"] is False
    assert file_hash(legacy) == original_hash
    assert not Path(protected_path(legacy)).exists()


@pytest.mark.asyncio
async def test_coding_memory_migration_create_append_edit_and_index(tmp_path):
    workspace = FakeWorkspace(tmp_path, node_name="coding_memory")
    coding_dir = workspace.node_path
    legacy = coding_dir / "old.md"
    legacy.write_text(coding_content("old", "coding-before-upgrade"), encoding="utf-8")
    (coding_dir / ".workspace").write_bytes(b"")
    original_hash = file_hash(legacy)

    migration = migrate_memory_lite_to_dpapi(coding_memory_root=coding_dir)
    assert migration.complete
    assert not (coding_dir / ".workspace.dpapi").exists()
    ctx = CodingMemoryToolContext(
        workspace=workspace,
        settings=make_settings(True),
        coding_memory_dir=str(coding_dir),
        node_name="coding_memory",
    )

    appended = await coding_memory_write_with_context(ctx, "old.md", coding_content("old", "coding-new-body"))
    assert appended["success"] is True
    assert appended["mode"] == "append"
    read_result = await coding_memory_read_with_context(ctx, "old.md")
    assert "coding-before-upgrade" in read_result["content"]
    assert "coding-new-body" in read_result["content"]
    assert file_hash(legacy) == original_hash

    edited = await coding_memory_edit_with_context(ctx, "old.md", "coding-new-body", "coding-edited-body")
    assert edited["success"] is True
    created = await coding_memory_write_with_context(ctx, "new.md", coding_content("new", "new-only-ciphertext"))
    assert created["success"] is True
    assert created["mode"] == "create"
    assert not (coding_dir / "new.md").exists()
    assert (coding_dir / "new.md.dpapi").is_file()
    assert b"new-only-ciphertext" not in (coding_dir / "new.md.dpapi").read_bytes()

    index = await coding_memory_read_with_context(ctx, "MEMORY.md")
    assert index["success"] is True
    assert "new.md" in index["content"]
    assert not (coding_dir / "MEMORY.md").exists()


def create_legacy_database(path: Path, secret: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, text TEXT, embedding BLOB, updated_at INTEGER)")
        connection.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(id UNINDEXED, text)")
        connection.execute("INSERT INTO chunks VALUES (?, ?, ?, ?)", ("chunk-1", secret, b"\x01\x02\x03\x04", 1234))
        connection.execute("INSERT INTO chunks_fts(rowid, id, text) VALUES (1, ?, ?)", ("chunk-1", secret))
        connection.commit()
    finally:
        connection.close()


def test_migration_covers_database_fts_nested_coding_and_idempotency(tmp_path):
    memory_root = tmp_path / "memory"
    coding_root = tmp_path / "coding_memory"
    daily = memory_root / "daily_memory"
    project = coding_root / "project-a"
    daily.mkdir(parents=True)
    project.mkdir(parents=True)
    (memory_root / "MEMORY.md").write_text("database-index-secret", encoding="utf-8")
    (daily / "2026-12-21.md").write_text("daily-secret", encoding="utf-8")
    (project / "note.md").write_text("nested-coding-secret", encoding="utf-8")
    (memory_root / ".workspace").write_bytes(b"")
    create_legacy_database(memory_root / "memory.db", "fts-body-secret")
    create_legacy_database(project / "memory.db", "nested-db-secret")

    legacy_paths = [
        memory_root / "MEMORY.md",
        daily / "2026-12-21.md",
        project / "note.md",
        memory_root / "memory.db",
        project / "memory.db",
    ]
    original_hashes = {path: file_hash(path) for path in legacy_paths}

    first = migrate_memory_lite_to_dpapi(memory_root=memory_root, coding_memory_root=coding_root)
    assert first.complete
    assert len(first.items) == 5
    assert {item.status for item in first.items} == {"migrated"}
    json.dumps(first.to_dict())
    for path, original_hash in original_hashes.items():
        assert file_hash(path) == original_hash
        encrypted = Path(protected_path(path)).read_bytes()
        assert b"SQLite format 3" not in encrypted
        assert b"chunks_fts" not in encrypted
        for secret in (b"database-index-secret", b"daily-secret", b"nested-coding-secret", b"fts-body-secret"):
            assert secret not in encrypted

    connection = open_dpapi_database(str(memory_root / "memory.db"), str(memory_root))
    try:
        row = connection.execute("SELECT id, text, embedding, updated_at FROM chunks").fetchone()
        assert tuple(row) == ("chunk-1", "fts-body-secret", b"\x01\x02\x03\x04", 1234)
        fts_row = connection.execute("SELECT id FROM chunks_fts WHERE chunks_fts MATCH ?", ('"fts-body-secret"',)).fetchone()
        assert fts_row["id"] == "chunk-1"
    finally:
        connection.close()

    protected_hashes = {
        item.protected_path: Path(item.protected_path).read_bytes()
        for item in first.items
    }
    second = migrate_memory_lite_to_dpapi(memory_root=memory_root, coding_memory_root=coding_root)
    assert second.complete
    assert {item.status for item in second.items} == {"already_migrated"}
    for item in second.items:
        assert Path(item.protected_path).read_bytes() == protected_hashes[item.protected_path]


def test_forced_sql_fallback_migration_commit_reopen_fts_embedding_and_format(tmp_path, monkeypatch):
    force_sql_dump_fallback(monkeypatch, block_native_methods=True)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "fallback-fts-secret")
    special_text = "quote' newline\nunicode 记忆\x00tail"
    special_blob = b"\x00\xff\x10binary"
    source = sqlite3.connect(database)
    try:
        source.execute(
            "CREATE TABLE roundtrip ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, nullable, integer_value INTEGER, "
            "real_value REAL, text_value TEXT, blob_value BLOB)"
        )
        source.execute(
            "INSERT INTO roundtrip ("
            "nullable, integer_value, real_value, text_value, blob_value) VALUES (?, ?, ?, ?, ?)",
            (None, -9223372036854775808, 1.2345678901234567, special_text, special_blob),
        )
        source.execute("CREATE TABLE rowid_options (v TEXT DEFAULT 'WITHOUT ROWID')")
        source.execute("INSERT INTO rowid_options(rowid) VALUES (7)")
        source.execute("INSERT INTO rowid_options(rowid) VALUES (42)")
        source.execute(
            "CREATE TABLE without_rowid (id TEXT PRIMARY KEY, v TEXT) WITHOUT /* comment */ ROWID"
        )
        source.execute("INSERT INTO without_rowid VALUES ('key-1', 'without-rowid-value')")
        source.execute("CREATE UNIQUE INDEX roundtrip_text_idx ON roundtrip(text_value)")
        source.execute("CREATE VIEW roundtrip_view AS SELECT id, text_value FROM roundtrip")
        source.execute("CREATE TABLE audit (row_id INTEGER)")
        source.execute(
            "CREATE TRIGGER roundtrip_audit AFTER INSERT ON roundtrip BEGIN "
            "INSERT INTO audit(row_id) VALUES (NEW.id); END"
        )
        source.execute("ANALYZE")
        expected_stat = [
            tuple(row)
            for row in source.execute("SELECT tbl, idx, stat FROM sqlite_stat1 ORDER BY tbl, idx")
        ]
        assert any(row[1] == "roundtrip_text_idx" for row in expected_stat)
        source.commit()
    finally:
        source.close()
    original_database_hash = file_hash(database)

    result = migrate_memory_lite_to_dpapi(memory_root=memory_root)

    assert result.complete
    encrypted_path = Path(protected_path(database))
    plaintext_payload = dpapi_storage.read_protected_bytes(
        database, memory_root, kind=dpapi_storage._DATABASE_KIND
    )
    assert plaintext_payload.startswith(dpapi_storage._SQL_DUMP_MAGIC)
    assert not plaintext_payload.startswith(b"SQLite format 3\x00")
    dump_header = json.loads(
        plaintext_payload[len(dpapi_storage._SQL_DUMP_MAGIC):].split(b"\n", 1)[0]
    )
    assert dump_header == {"extensions": [], "version": 1}
    dump_script = plaintext_payload[len(dpapi_storage._SQL_DUMP_MAGIC):].split(b"\n", 1)[1].decode("utf-8")
    assert 'INSERT INTO "sqlite_stat1"' not in dump_script
    assert 'INSERT INTO "sqlite_stat4"' not in dump_script
    assert dump_script.rfind("ANALYZE;") > dump_script.index("roundtrip_text_idx")
    assert b"fallback-fts-secret" not in encrypted_path.read_bytes()

    connection = open_dpapi_database(str(database), str(memory_root))
    try:
        row = connection.execute("SELECT text, embedding, updated_at FROM chunks").fetchone()
        assert tuple(row) == ("fallback-fts-secret", b"\x01\x02\x03\x04", 1234)
        fts_row = connection.execute(
            "SELECT id FROM chunks_fts WHERE chunks_fts MATCH ?", ('"fallback-fts-secret"',)
        ).fetchone()
        assert fts_row["id"] == "chunk-1"
        connection.execute(
            "UPDATE chunks SET text = ?, embedding = ? WHERE id = ?",
            ("fallback-after-commit", b"\x00\xff\x00embedding", "chunk-1"),
        )
        connection.commit()
    finally:
        connection.close()

    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        row = reopened.execute("SELECT text, embedding FROM chunks WHERE id = 'chunk-1'").fetchone()
        assert tuple(row) == ("fallback-after-commit", b"\x00\xff\x00embedding")
        roundtrip = reopened.execute("SELECT * FROM roundtrip").fetchone()
        assert tuple(roundtrip) == (
            1,
            None,
            -9223372036854775808,
            1.2345678901234567,
            special_text,
            special_blob,
        )
        value_types = reopened.execute(
            "SELECT typeof(id), typeof(nullable), typeof(integer_value), "
            "typeof(real_value), typeof(text_value), typeof(blob_value) FROM roundtrip"
        ).fetchone()
        assert tuple(value_types) == ("integer", "null", "integer", "real", "text", "blob")
        preserved_rowids = reopened.execute("SELECT rowid FROM rowid_options ORDER BY rowid").fetchall()
        assert [row[0] for row in preserved_rowids] == [7, 42]
        assert reopened.execute("SELECT v FROM without_rowid WHERE id = 'key-1'").fetchone()[0] == "without-rowid-value"
        assert reopened.execute("SELECT text_value FROM roundtrip_view").fetchone()[0] == special_text
        assert reopened.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'roundtrip_text_idx'"
        ).fetchone() is not None
        restored_stat = [
            tuple(row)
            for row in reopened.execute("SELECT tbl, idx, stat FROM sqlite_stat1 ORDER BY tbl, idx")
        ]
        assert restored_stat == expected_stat
        assert reopened.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 0
        reopened.execute(
            "INSERT INTO roundtrip ("
            "nullable, integer_value, real_value, text_value, blob_value) "
            "VALUES (NULL, 2, 2.5, 'after-reopen', X'00ff')"
        )
        assert reopened.execute("SELECT MAX(id) FROM roundtrip").fetchone()[0] == 2
        assert reopened.execute("SELECT row_id FROM audit").fetchone()[0] == 2
        reopened.commit()
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reopened.close()

    final_check = open_dpapi_database(str(database), str(memory_root))
    try:
        assert final_check.execute("SELECT row_id FROM audit").fetchone()[0] == 2
        assert final_check.execute("SELECT text_value FROM roundtrip WHERE id = 1").fetchone()[0] == special_text
    finally:
        final_check.close()
    assert file_hash(database) == original_database_hash
    assert not Path(str(database) + "-wal").exists()
    assert not Path(str(database) + "-shm").exists()
    assert not Path(str(database) + "-journal").exists()


def test_sql_dump_rejects_unknown_rowid_layout():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE chunks (id TEXT)")
        with pytest.raises(MemoryEnvelopeError, match="rowid layout"):
            list(dpapi_storage._iter_table_inserts(connection.cursor(), connection.cursor(), "chunks", None))
    finally:
        connection.close()


def test_forced_sql_fallback_orphaned_empty_sqlite_sequence_reopens(tmp_path, monkeypatch):
    force_sql_dump_fallback(monkeypatch, block_native_methods=True)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    source = sqlite3.connect(database)
    try:
        source.execute("CREATE TABLE removed (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        source.execute("INSERT INTO removed DEFAULT VALUES")
        source.execute("DROP TABLE removed")
        source.execute("CREATE TABLE ordinary (value TEXT)")
        source.commit()
        assert source.execute("SELECT COUNT(*) FROM sqlite_sequence").fetchone()[0] == 0
    finally:
        source.close()

    result = migrate_memory_lite_to_dpapi(memory_root=memory_root)
    assert result.complete
    connection = open_dpapi_database(str(database), str(memory_root))
    try:
        connection.execute("INSERT INTO ordinary VALUES ('after-reopen')")
        connection.commit()
    finally:
        connection.close()

    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT value FROM ordinary").fetchone()[0] == "after-reopen"
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_forced_sql_fallback_new_manager_contentless_fts_reopen_and_no_plaintext(
    tmp_path, monkeypatch
):
    force_sql_dump_fallback(monkeypatch, block_native_methods=True)
    workspace = FakeWorkspace(tmp_path)
    memory_dir = workspace.node_path
    manager = MemoryIndexManager("fallback-new", workspace, make_settings(True))
    await manager.initialize()
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True), manager=manager)
    written = await write_memory_with_context(ctx, "new.md", "fallback-contentless-needle")
    assert written["success"] is True
    await manager.sync(reason="test")
    await manager.close()

    database = memory_dir / "memory.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        assert not Path(str(database) + suffix).exists()
    assert b"fallback-contentless-needle" not in Path(protected_path(database)).read_bytes()

    reopened = MemoryIndexManager("fallback-reopened", workspace, make_settings(True))
    await reopened.initialize()
    results = await reopened.search("fallback-contentless-needle")
    assert any("fallback-contentless-needle" in result["snippet"] for result in results)
    assert reopened.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    await reopened.close()


def test_tagged_sql_dump_reopens_with_native_support_without_calling_deserialize(
    tmp_path, monkeypatch
):
    original_serialize_available = dpapi_storage._sqlite_serialize_api_available
    original_deserialize_available = dpapi_storage._sqlite_deserialize_api_available
    force_sql_dump_fallback(monkeypatch)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    connection = open_dpapi_database(str(database), str(memory_root))
    try:
        connection.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        connection.execute("INSERT INTO chunks VALUES ('1', 'portable-sql')")
        connection.commit()
    finally:
        connection.close()

    monkeypatch.setattr(
        dpapi_storage, "_sqlite_serialize_api_available", original_serialize_available
    )
    monkeypatch.setattr(
        dpapi_storage, "_sqlite_deserialize_api_available", original_deserialize_available
    )

    def deserialize_must_not_receive_sql(self, *args, **kwargs):
        raise AssertionError("tagged SQL was passed to SQLite binary deserialize")

    monkeypatch.setattr(
        dpapi_storage.DpapiSQLiteConnection,
        "deserialize",
        deserialize_must_not_receive_sql,
        raising=False,
    )
    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT text FROM chunks").fetchone()[0] == "portable-sql"
        reopened.execute("UPDATE chunks SET text = 'native-binary-again' WHERE id = '1'")
        reopened.commit()
    finally:
        reopened.close()
    upgraded_payload = dpapi_storage.read_protected_bytes(
        database, memory_root, kind=dpapi_storage._DATABASE_KIND
    )
    if original_serialize_available() and original_deserialize_available():
        assert upgraded_payload.startswith(b"SQLite format 3\x00")


def test_forced_sql_fallback_stale_writer_conflict_and_reload(tmp_path, monkeypatch):
    force_sql_dump_fallback(monkeypatch, block_native_methods=True)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    first = open_dpapi_database(str(database), str(memory_root))
    first.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, text TEXT)")
    first.execute("INSERT INTO chunks VALUES ('1', 'initial')")
    first.commit()
    stale = open_dpapi_database(str(database), str(memory_root))
    try:
        first.execute("UPDATE chunks SET text = 'first-commit' WHERE id = '1'")
        first.commit()
        stale.execute("UPDATE chunks SET text = 'stale-write' WHERE id = '1'")
        with pytest.raises(MemoryStorageConflictError):
            stale.commit()
        assert stale._state == "needs_reload"
        stale.reload()
        assert stale.execute("SELECT text FROM chunks").fetchone()[0] == "first-commit"
    finally:
        first.close()
        stale.close()


def test_migration_detects_new_secure_writes_as_conflicts_without_overwriting(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    legacy = memory_root / "MEMORY.md"
    legacy.write_text("old-version", encoding="utf-8")
    create_legacy_database(memory_root / "memory.db", "old-database")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete

    write_protected_markdown(str(legacy), str(memory_root), "new-secure-version")
    original_database_ciphertext = Path(protected_path(memory_root / "memory.db")).read_bytes()
    connection = open_dpapi_database(str(memory_root / "memory.db"), str(memory_root))
    try:
        connection.execute("UPDATE chunks SET text = ? WHERE id = ?", ("new-secure-database", "chunk-1"))
        connection.commit()
    finally:
        connection.close()
    markdown_ciphertext = Path(protected_path(legacy)).read_bytes()
    database_ciphertext = Path(protected_path(memory_root / "memory.db")).read_bytes()
    assert database_ciphertext != original_database_ciphertext
    verification = open_dpapi_database(str(memory_root / "memory.db"), str(memory_root))
    try:
        assert verification.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "new-secure-database"
    finally:
        verification.close()

    conflict = migrate_memory_lite_to_dpapi(memory_root=memory_root)
    assert not conflict.complete
    statuses = {Path(item.source_path).name: item.status for item in conflict.items}
    assert statuses == {"MEMORY.md": "conflict", "memory.db": "conflict"}, conflict.to_dict()
    assert Path(protected_path(legacy)).read_bytes() == markdown_ciphertext
    assert Path(protected_path(memory_root / "memory.db")).read_bytes() == database_ciphertext
    assert legacy.read_text(encoding="utf-8") == "old-version"


def test_interrupted_migration_cleans_temporary_files_and_preserves_sources(tmp_path, monkeypatch):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    legacy = memory_root / "MEMORY.md"
    legacy.write_text("interruption-secret", encoding="utf-8")
    original_hash = file_hash(legacy)

    def fail_replace(source, destination):
        raise OSError("simulated interruption before atomic replacement")

    monkeypatch.setattr(dpapi_storage.os, "replace", fail_replace)
    result = migrate_memory_lite_to_dpapi(memory_root=memory_root)

    assert not result.complete
    assert result.items[0].status == "failed"
    assert file_hash(legacy) == original_hash
    assert not Path(protected_path(legacy)).exists()
    assert list(memory_root.glob("*.tmp")) == []
    assert list(memory_root.glob(".*.tmp")) == []


@pytest.mark.asyncio
async def test_database_reopen_search_embeddings_and_legacy_read_compatibility(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    memory_dir = workspace.node_path
    legacy_markdown = memory_dir / "MEMORY.md"
    legacy_markdown.write_text("migrationneedle in upgraded memory", encoding="utf-8")
    legacy_settings = make_settings(False)
    old_manager = MemoryIndexManager("old", workspace, legacy_settings)
    old_manager.sys_operation = FakeSysOperation()
    await old_manager.initialize()
    embedding = struct.pack("<f", 1.0)
    old_manager.db.execute(
        "UPDATE chunks SET embedding = ?, updated_at = ? WHERE path = ?",
        (embedding, 987654, "MEMORY.md"),
    )
    old_manager.db.commit()
    chunk_id = old_manager.db.execute("SELECT id FROM chunks WHERE path = ?", ("MEMORY.md",)).fetchone()["id"]
    await old_manager.close()

    legacy_database = memory_dir / "memory.db"
    original_hashes = {legacy_markdown: file_hash(legacy_markdown), legacy_database: file_hash(legacy_database)}
    migration = migrate_memory_lite_to_dpapi(memory_root=memory_dir)
    assert migration.complete

    secure_manager = MemoryIndexManager("secure", workspace, make_settings(True))
    await secure_manager.initialize()
    preserved = secure_manager.db.execute("SELECT id, embedding, updated_at FROM chunks WHERE path = ?", ("MEMORY.md",)).fetchone()
    assert preserved["id"] == chunk_id
    assert preserved["embedding"] == embedding
    assert preserved["updated_at"] == 987654
    vector_results = await secure_manager._search_vector_fallback([1.0], 10)
    assert any(result["id"] == chunk_id for result in vector_results)
    results = await secure_manager.search("migrationneedle")
    assert any("migrationneedle" in result["snippet"] for result in results)

    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True))
    written = await write_memory_with_context(ctx, "new.md", "reopenneedle only in secure memory")
    assert written["success"] is True
    secure_manager.dirty = True
    await secure_manager.sync(reason="test")
    await secure_manager.close()

    for path, original_hash in original_hashes.items():
        assert file_hash(path) == original_hash
    protected_database = Path(protected_path(legacy_database)).read_bytes()
    assert b"reopenneedle" not in protected_database
    assert b"migrationneedle" not in protected_database
    assert b"chunks_fts" not in protected_database
    assert not (memory_dir / "new.md").exists()
    assert not list(memory_dir.glob("*.tmp"))
    assert not list(memory_dir.glob(".*.tmp"))

    reopened = MemoryIndexManager("secure-reopened", workspace, make_settings(True))
    await reopened.initialize()
    reopened_results = await reopened.search("reopenneedle")
    assert any("reopenneedle" in result["snippet"] for result in reopened_results)
    await reopened.close()

    legacy_reopened = MemoryIndexManager("legacy-reopened", workspace, make_settings(False))
    legacy_reopened.sys_operation = FakeSysOperation()
    await legacy_reopened.initialize()
    legacy_results = await legacy_reopened.search("migrationneedle")
    assert any("migrationneedle" in result["snippet"] for result in legacy_results)
    assert await legacy_reopened.search("reopenneedle") == []
    await legacy_reopened.close()


def test_migration_reads_committed_wal_without_changing_legacy_files(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    source = sqlite3.connect(database)
    try:
        assert source.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        source.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        source.execute("INSERT INTO chunks VALUES (?, ?)", ("wal-1", "committed-only-in-wal"))
        source.commit()
        wal = Path(str(database) + "-wal")
        assert wal.is_file()
        original_database_hash = file_hash(database)
        original_wal_hash = file_hash(wal)

        result = migrate_memory_lite_to_dpapi(memory_root=memory_root)

        assert result.complete
        assert file_hash(database) == original_database_hash
        assert file_hash(wal) == original_wal_hash
        protected = open_dpapi_database(str(database), str(memory_root))
        try:
            assert protected.execute("SELECT text FROM chunks WHERE id = 'wal-1'").fetchone()["text"] == "committed-only-in-wal"
        finally:
            protected.close()
    finally:
        source.close()


def test_corrupt_database_ciphertext_never_falls_back_to_legacy_database(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "legacy-must-not-be-read")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    original_hash = file_hash(database)
    Path(protected_path(database)).write_bytes(b"corrupt database envelope")

    with pytest.raises(MemoryEnvelopeError):
        open_dpapi_database(str(database), str(memory_root))
    assert file_hash(database) == original_hash


def test_stale_database_writer_conflicts_instead_of_overwriting_newer_commit(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "initial")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    first = open_dpapi_database(str(database), str(memory_root))
    stale = open_dpapi_database(str(database), str(memory_root))
    try:
        first.execute("UPDATE chunks SET text = 'first-commit' WHERE id = 'chunk-1'")
        first.commit()
        stale.execute("UPDATE chunks SET text = 'stale-overwrite' WHERE id = 'chunk-1'")
        with pytest.raises(MemoryStorageConflictError):
            stale.commit()
    finally:
        first.close()
        stale.close()

    verification = open_dpapi_database(str(database), str(memory_root))
    try:
        assert verification.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "first-commit"
    finally:
        verification.close()


@pytest.mark.asyncio
async def test_new_secure_database_has_no_plaintext_database_or_sidecars(tmp_path):
    workspace = FakeWorkspace(tmp_path)
    memory_dir = workspace.node_path
    ctx = MemoryToolContext(workspace=workspace, settings=make_settings(True))
    manager = MemoryIndexManager("new-secure", workspace, make_settings(True))
    await manager.initialize()
    written = await write_memory_with_context(ctx, "new.md", "new-database-only-secret")
    assert written["success"] is True
    manager.dirty = True
    await manager.sync(reason="test")
    await manager.close()

    for suffix in ("", "-wal", "-shm", "-journal"):
        assert not Path(str(memory_dir / "memory.db") + suffix).exists()
    encrypted = Path(protected_path(memory_dir / "memory.db")).read_bytes()
    assert b"new-database-only-secret" not in encrypted
    assert b"chunks_fts" not in encrypted
    assert b"SQLite format 3" not in encrypted
    assert not list(memory_dir.glob("*.tmp"))
    assert not list(memory_dir.glob(".*.tmp"))

    reopened = MemoryIndexManager("new-secure-reopened", workspace, make_settings(True))
    await reopened.initialize()
    results = await reopened.search("new-database-only-secret")
    assert any("new-database-only-secret" in result["snippet"] for result in results)
    await reopened.close()


def test_binary_restore_rejects_unverified_ram_storage_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(dpapi_storage, "_is_tmpfs_mount", lambda path: False)

    def mkstemp_must_not_be_called(*args, **kwargs):
        raise AssertionError("plaintext temporary storage was created before tmpfs verification")

    monkeypatch.setattr(dpapi_storage.tempfile, "mkstemp", mkstemp_must_not_be_called)
    with pytest.raises(MemoryEnvelopeError, match="verified Linux tmpfs"):
        dpapi_storage._restore_binary_without_deserialize(object(), b"SQLite format 3\x00")


def test_v1_database_and_markdown_are_read_but_rewritten_as_v2(tmp_path, monkeypatch):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    markdown = memory_root / "MEMORY.md"
    create_legacy_database(database, "v1-database-secret")
    markdown.write_text("v1-markdown-secret", encoding="utf-8")
    write_v1_envelope(database, memory_root, database.read_bytes(), "sqlite")
    write_v1_envelope(markdown, memory_root, markdown.read_bytes(), "markdown")
    original_database_hash = file_hash(database)
    original_markdown_hash = file_hash(markdown)
    ram_paths = []
    original_connect = dpapi_storage.sqlite3.connect

    class RamConnection(dpapi_storage.sqlite3.Connection):
        def backup(self, *args, **kwargs):
            assert ram_paths
            assert all(not path.exists() for path in ram_paths)
            return super().backup(*args, **kwargs)

    def track_ram_connection(*args, **kwargs):
        filename = args[0] if args else kwargs.get("database", "")
        is_ram = str(filename).startswith("file:/dev/shm/.openjiuwen-memory-lite-")
        ram_path = None
        if is_ram:
            ram_path = Path(str(filename)[len("file:"):].split("?", 1)[0])
            ram_paths.append(ram_path)
            kwargs["factory"] = RamConnection
        connection = original_connect(*args, **kwargs)
        if ram_path is not None:
            assert ram_path.exists()
            assert ram_path.stat().st_mode & 0o777 == 0o600
        return connection

    monkeypatch.setattr(dpapi_storage.sqlite3, "connect", track_ram_connection)
    connection = open_dpapi_database(str(database), str(memory_root))
    if not dpapi_storage._sqlite_deserialize_api_available():
        assert ram_paths
        assert all(not path.exists() for path in ram_paths)
    try:
        assert connection.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "v1-database-secret"
        connection.execute("UPDATE chunks SET text = 'upgraded-v2-database' WHERE id = 'chunk-1'")
        connection.commit()
    finally:
        connection.close()
    assert read_protected_markdown(str(markdown), str(memory_root)) == "v1-markdown-secret"
    write_protected_markdown(str(markdown), str(memory_root), "upgraded-v2-markdown")

    assert envelope_header(Path(protected_path(database)))["version"] == 2
    assert envelope_header(Path(protected_path(markdown)))["version"] == 2
    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT text FROM chunks WHERE id = 'chunk-1'").fetchone()["text"] == "upgraded-v2-database"
    finally:
        reopened.close()
    assert read_protected_markdown(str(markdown), str(memory_root)) == "upgraded-v2-markdown"
    assert file_hash(database) == original_database_hash
    assert file_hash(markdown) == original_markdown_hash


def test_v2_reuses_data_key_changes_nonce_and_limits_dpapi_to_key_wrapping(tmp_path, monkeypatch):
    protect_calls = []
    unprotect_calls = []
    original_protect = dpapi_storage.protect_data
    original_unprotect = dpapi_storage.unprotect_data

    def tracking_protect(data: bytes, **kwargs):
        protect_calls.append(len(data))
        return original_protect(data, **kwargs)

    def tracking_unprotect(data: bytes, **kwargs):
        unprotect_calls.append(len(data))
        return original_unprotect(data, **kwargs)

    monkeypatch.setattr(dpapi_storage, "protect_data", tracking_protect)
    monkeypatch.setattr(dpapi_storage, "unprotect_data", tracking_unprotect)
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    connection = open_dpapi_database(str(database), str(memory_root))
    try:
        connection.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        connection.execute("INSERT INTO chunks VALUES ('1', 'first')")
        connection.commit()
        first_path = Path(protected_path(database))
        first_header = envelope_header(first_path)
        first_envelope = first_path.read_bytes()
        first_key = connection._data_key
        assert first_header["cipher"] == "AES-256-GCM"
        assert first_header["key_wrap"] == "DPAPI-CurrentUser"
        assert len(first_key) == 32
        assert first_key not in first_envelope
        assert len(base64.b64decode(first_header["nonce"])) == 12
        assert protect_calls == [32]
        assert unprotect_calls == []

        connection.execute("UPDATE chunks SET text = 'second' WHERE id = '1'")
        connection.commit()
        second_header = envelope_header(first_path)
        assert second_header["nonce"] != first_header["nonce"]
        assert second_header["wrapped_key"] == first_header["wrapped_key"]
        assert connection._data_key == first_key
        assert protect_calls == [32]
        assert unprotect_calls == []
    finally:
        connection.close()

    other_root = tmp_path / "other"
    other_root.mkdir()
    other = open_dpapi_database(str(other_root / "memory.db"), str(other_root))
    try:
        other.execute("CREATE TABLE chunks (id TEXT)")
        other.commit()
        assert other._data_key != first_key
        assert protect_calls == [32, 32]
    finally:
        other.close()


def test_v2_ciphertext_tampering_and_wrong_unwrapped_key_fail_closed(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    database = memory_root / "memory.db"
    create_legacy_database(database, "authenticated-v2-content")
    assert migrate_memory_lite_to_dpapi(memory_root=memory_root).complete
    original_hash = file_hash(database)
    encrypted_path = Path(protected_path(database))
    original_envelope = encrypted_path.read_bytes()

    tampered_header = envelope_header(encrypted_path)
    ciphertext = bytearray(base64.b64decode(tampered_header["ciphertext"]))
    ciphertext[len(ciphertext) // 2] ^= 1
    tampered_header["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
    encrypted_path.write_bytes(
        dpapi_storage._ENVELOPE_MAGIC + json.dumps(tampered_header).encode("utf-8")
    )
    with pytest.raises(MemoryEnvelopeError):
        open_dpapi_database(str(database), str(memory_root))

    encrypted_path.write_bytes(original_envelope)
    wrong_key_header = envelope_header(encrypted_path)
    wrong_wrapped_key = dpapi_storage.protect_data(
        b"\x07" * 32,
        context="openjiuwen.memory-lite.v2.data-key/sqlite/memory.db",
    )
    wrong_key_header["wrapped_key"] = base64.b64encode(wrong_wrapped_key).decode("ascii")
    encrypted_path.write_bytes(
        dpapi_storage._ENVELOPE_MAGIC + json.dumps(wrong_key_header).encode("utf-8")
    )
    with pytest.raises(MemoryEnvelopeError):
        open_dpapi_database(str(database), str(memory_root))
    assert file_hash(database) == original_hash


def test_data_root_adapter_matches_jiuwenswarm_contract_and_real_layout(tmp_path):
    workspace = tmp_path / "agent" / "workspace"
    memory_root = workspace / "memory"
    coding_root = workspace / "coding_memory" / "project-a"
    memory_root.mkdir(parents=True)
    coding_root.mkdir(parents=True)
    markdown = memory_root / "MEMORY.md"
    coding_markdown = coding_root / "note.md"
    markdown.write_text("adapter-memory", encoding="utf-8")
    coding_markdown.write_text("adapter-coding", encoding="utf-8")
    progress = []

    pending = migrate_memory_lite_data_root(
        data_root=tmp_path,
        status_only=True,
        protocol_version=1,
        progress=lambda phase, completed, total: progress.append((phase, completed, total)),
    )
    assert pending["migrated"] == 0
    assert pending["skipped"] == 0
    assert {issue["code"] for issue in pending["issues"]} == {"migration_pending"}
    assert not Path(protected_path(markdown)).exists()
    assert not Path(protected_path(coding_markdown)).exists()

    first = migrate_memory_lite_data_root(data_root=tmp_path, protocol_version=1)
    assert first["migrated"] == 2
    assert first["skipped"] == 0
    assert first["issues"] == []
    assert first["memory_lite"]["complete"] is True
    json.dumps(first)
    second = migrate_memory_lite_data_root(data_root=tmp_path)
    assert second["migrated"] == 0
    assert second["skipped"] == 2
    assert second["issues"] == []
    status = migrate_memory_lite_data_root(data_root=tmp_path, status_only=True)
    assert status == second
    assert progress[-1] == ("memory-lite", 2, 2)

    with pytest.raises(ValueError):
        migrate_memory_lite_data_root(data_root=tmp_path, protocol_version=2)


def test_opt_in_environment_and_explicit_setting(monkeypatch):
    monkeypatch.delenv(DPAPI_ENV_VAR, raising=False)
    assert not is_dpapi_enabled()
    monkeypatch.setenv(DPAPI_ENV_VAR, "true")
    assert is_dpapi_enabled()
    assert not is_dpapi_enabled(MemorySettings(dpapi_enabled=False))
    monkeypatch.delenv(DPAPI_ENV_VAR)
    assert is_dpapi_enabled(MemorySettings(dpapi_enabled=True))
