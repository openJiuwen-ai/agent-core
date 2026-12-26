# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import base64
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from openjiuwen.core.common.security.windows_dpapi import protect_data
from openjiuwen.core.memory.lite import migrate_memory_lite_data_root, migrate_memory_lite_to_dpapi
from openjiuwen.core.memory.lite import dpapi_storage
from openjiuwen.core.memory.lite.dpapi_storage import (
    open_dpapi_database,
    read_protected_markdown,
    write_protected_markdown,
)


from openjiuwen.core.memory.lite.config import MemorySettings
from openjiuwen.core.memory.lite.manager import MemoryIndexManager
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import edit_memory_with_context, read_memory_with_context


def envelope_header(path: Path) -> dict:
    encrypted = path.read_bytes()
    assert encrypted.startswith(dpapi_storage._ENVELOPE_MAGIC)
    return json.loads(encrypted[len(dpapi_storage._ENVELOPE_MAGIC):].decode("utf-8"))


@pytest.mark.skipif(os.name != "nt", reason="Windows CurrentUser DPAPI integration test")
def test_real_windows_dpapi_markdown_and_sqlite_round_trip(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    markdown = memory_root / "MEMORY.md"
    markdown.write_text("real-windows-dpapi-markdown-secret", encoding="utf-8")
    database = memory_root / "memory.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE chunks (id TEXT, text TEXT)")
        connection.execute("INSERT INTO chunks VALUES (?, ?)", ("real-1", "real-windows-dpapi-database-secret"))
        connection.commit()
    finally:
        connection.close()
    original_markdown = markdown.read_bytes()
    original_database = database.read_bytes()

    result = migrate_memory_lite_to_dpapi(memory_root=memory_root)

    assert result.complete
    assert read_protected_markdown(str(markdown), str(memory_root)) == "real-windows-dpapi-markdown-secret"
    protected_database = Path(str(database) + ".dpapi")
    first_header = envelope_header(protected_database)
    assert first_header["version"] == 2
    assert first_header["cipher"] == "AES-256-GCM"
    protected_connection = open_dpapi_database(str(database), str(memory_root))
    try:
        row = protected_connection.execute("SELECT text FROM chunks WHERE id = ?", ("real-1",)).fetchone()
        assert row["text"] == "real-windows-dpapi-database-secret"
        protected_connection.execute(
            "UPDATE chunks SET text = ? WHERE id = ?",
            ("real-windows-dpapi-v2-updated", "real-1"),
        )
        protected_connection.commit()
    finally:
        protected_connection.close()
    second_header = envelope_header(protected_database)
    assert second_header["nonce"] != first_header["nonce"]
    assert second_header["wrapped_key"] == first_header["wrapped_key"]
    reopened = open_dpapi_database(str(database), str(memory_root))
    try:
        assert reopened.execute("SELECT text FROM chunks WHERE id = 'real-1'").fetchone()["text"] == "real-windows-dpapi-v2-updated"
    finally:
        reopened.close()
    assert markdown.read_bytes() == original_markdown
    assert database.read_bytes() == original_database
    assert b"real-windows-dpapi" not in Path(str(markdown) + ".dpapi").read_bytes()
    assert b"real-windows-dpapi" not in Path(str(database) + ".dpapi").read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="Windows CurrentUser DPAPI v1 compatibility test")
def test_real_windows_v1_direct_dpapi_markdown_is_read_and_written_as_v2(tmp_path):
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    markdown = memory_root / "MEMORY.md"
    plaintext = b"real-windows-v1-direct-dpapi"
    markdown.write_bytes(plaintext)
    relative_path = dpapi_storage.relative_memory_path(markdown, memory_root)
    protected = protect_data(
        plaintext,
        context=f"openjiuwen.memory-lite.v1/markdown/{relative_path}",
    )
    header = {
        "version": 1,
        "kind": "markdown",
        "path": relative_path,
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "ciphertext": base64.b64encode(protected).decode("ascii"),
    }
    encrypted_path = Path(str(markdown) + ".dpapi")
    encrypted_path.write_bytes(
        dpapi_storage._ENVELOPE_MAGIC + json.dumps(header).encode("utf-8")
    )

    assert read_protected_markdown(str(markdown), str(memory_root)) == plaintext.decode("utf-8")
    write_protected_markdown(str(markdown), str(memory_root), "real-windows-v2-from-v1")

    assert envelope_header(encrypted_path)["version"] == 2
    assert read_protected_markdown(str(markdown), str(memory_root)) == "real-windows-v2-from-v1"
    assert markdown.read_bytes() == plaintext


class RealWorkspace:
    def __init__(self, root: Path):
        self.root_path = str(root)
        self.memory_path = root / "memory"

    def get_node_path(self, name: str):
        if name == "memory":
            return str(self.memory_path)
        if name == "USER.md":
            return str(Path(self.root_path) / "USER.md")
        return None

    def get_directory(self, name: str):
        return {"daily_memory": "daily_memory", "MEMORY.md": "MEMORY.md"}.get(name)


def real_settings() -> MemorySettings:
    return MemorySettings(
        sources=["memory"],
        store={"path": "memory.db", "vector": {"enabled": False}, "fts": {"enabled": True}},
        sync={"watch": False, "onSearch": False, "intervalMinutes": 0},
        dpapi_enabled=True,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows CurrentUser DPAPI USER.md lifecycle")
@pytest.mark.asyncio
async def test_real_windows_user_md_edit_reopen_and_lineage_status(tmp_path):
    workspace_root = tmp_path / "agent" / "workspace"
    memory_root = workspace_root / "memory"
    memory_root.mkdir(parents=True)
    user_md = workspace_root / "USER.md"
    user_md.write_text("real-user-before", encoding="utf-8")
    (memory_root / "MEMORY.md").write_text("real-memory-before", encoding="utf-8")
    original = user_md.read_bytes()

    first = migrate_memory_lite_data_root(data_root=tmp_path)
    assert first["migrated"] == 2
    assert first["issues"] == []
    (tmp_path / "agent" / ".secure-data-migration-v1.json").write_text(
        json.dumps({"memory_lite": first["memory_lite"]}), encoding="utf-8"
    )
    user_envelope = next(
        item for item in first["memory_lite"]["items"] if item["source_path"] == str(user_md)
    )
    assert user_envelope["kind"] == "markdown"
    assert "plaintext_sha256" not in envelope_header(Path(user_envelope["protected_path"]))

    workspace = RealWorkspace(workspace_root)
    manager = MemoryIndexManager("real-user", workspace, real_settings())
    await manager.initialize()
    ctx = MemoryToolContext(workspace=workspace, settings=real_settings(), manager=manager)
    edited = await edit_memory_with_context(ctx, "USER.md", "real-user-before", "real-user-after")
    assert edited["success"] is True
    await manager.sync(reason="test")
    await manager.close()

    status = migrate_memory_lite_data_root(data_root=tmp_path, status_only=True)
    assert status["issues"] == []
    reopened = MemoryIndexManager("real-user-reopened", workspace, real_settings())
    await reopened.initialize()
    reopened_ctx = MemoryToolContext(workspace=workspace, settings=real_settings(), manager=reopened)
    reread = await read_memory_with_context(reopened_ctx, "USER.md")
    assert reread["content"] == "real-user-after"
    await reopened.close()
    assert user_md.read_bytes() == original
