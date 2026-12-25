# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Test UTF-8 BOM compatibility for extension manifest and mcp.json loading."""

from __future__ import annotations

import json
from pathlib import Path

from openjiuwen.core.extension.manifest import load_manifest
from openjiuwen.core.extension.schema.mcp import load_mcp_config


def test_load_manifest_with_bom(tmp_path: Path) -> None:
    """Test that manifest.json with UTF-8 BOM loads successfully."""
    # Create the extension module file that manifest requires
    ext_file = tmp_path / "extensions" / "ext" / "extension.py"
    ext_file.parent.mkdir(parents=True, exist_ok=True)
    ext_file.write_text("def create_extension():\n    pass\n", encoding="utf-8")

    # Write manifest.json with UTF-8 BOM
    manifest_data = {
        "package_type": "extension",
        "schemaVersion": 1,
        "package": {"id": "test.pkg", "version": "1.0.0", "displayName": "Test"},
        "extensions": [{"id": "ext", "runtime": "backend", "module": "extensions/ext/extension.py"}],
    }

    # Write with utf-8-sig encoding to include BOM
    (tmp_path / "manifest.json").write_bytes(
        b'\xef\xbb\xbf' + json.dumps(manifest_data, indent=2).encode('utf-8')
    )

    # Should not raise BOM error
    manifest = load_manifest(tmp_path)

    assert manifest.package_id == "test.pkg"
    assert manifest.version == "1.0.0"
    assert len(manifest.extensions) == 1
    assert manifest.extensions[0].id == "ext"


def test_load_mcp_config_with_bom(tmp_path: Path) -> None:
    """Test that mcp.json with UTF-8 BOM loads successfully."""
    # Write mcp.json with UTF-8 BOM
    mcp_data = {
        "mcpServers": {
            "weather": {
                "client_type": "stdio",
                "params": {"command": "npx", "args": ["-y", "weather-mcp"]},
            }
        }
    }

    # Write with utf-8-sig encoding to include BOM
    (tmp_path / "mcp.json").write_bytes(
        b'\xef\xbb\xbf' + json.dumps(mcp_data, indent=2).encode('utf-8')
    )

    # Should not raise BOM error
    specs = load_mcp_config(tmp_path, "test.pkg")

    assert len(specs) == 1
    assert specs[0].name == "weather"
    assert specs[0].client_type == "stdio"
    assert specs[0].params["command"] == "npx"


def test_manifest_without_bom_still_works(tmp_path: Path) -> None:
    """Test that manifest.json without BOM still loads correctly (regression test)."""
    # Create the extension module file that manifest requires
    ext_file = tmp_path / "ext.py"
    ext_file.write_text("def create_extension():\n    pass\n", encoding="utf-8")

    manifest_data = {
        "package_type": "extension",
        "schemaVersion": 1,
        "package": {"id": "test2.pkg", "version": "2.0.0", "displayName": "Test2"},
        "extensions": [{"id": "ext2", "runtime": "backend", "module": "ext.py"}],
    }

    # Write without BOM
    (tmp_path / "manifest.json").write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

    manifest = load_manifest(tmp_path)

    assert manifest.package_id == "test2.pkg"
    assert manifest.version == "2.0.0"


def test_mcp_config_without_bom_still_works(tmp_path: Path) -> None:
    """Test that mcp.json without BOM still loads correctly (regression test)."""
    mcp_data = {
        "mcpServers": {
            "calendar": {
                "client_type": "streamable-http",
                "server_path": "https://example.test/mcp",
            }
        }
    }

    # Write without BOM
    (tmp_path / "mcp.json").write_text(json.dumps(mcp_data, indent=2), encoding="utf-8")

    specs = load_mcp_config(tmp_path, "test2.pkg")

    assert len(specs) == 1
    assert specs[0].name == "calendar"
    assert specs[0].client_type == "streamable-http"

def test_read_bundle_json_with_bom(tmp_path: Path) -> None:
    """Bundle detection must also accept a UTF-8 BOM manifest."""
    from openjiuwen.core.extension.bundle import read_bundle_json

    (tmp_path / "manifest.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"is_bundle": True}).encode("utf-8")
    )
    assert read_bundle_json(tmp_path) == {"is_bundle": True}


def test_package_manager_manifest_document_with_bom(tmp_path: Path) -> None:
    """Enable-state rewriting must read a BOM manifest consistently."""
    from openjiuwen.core.extension.package_manager import _read_manifest_document

    payload = {"package_type": "extension", "schemaVersion": 1, "package": {"id": "demo"}}
    (tmp_path / "manifest.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")
    )
    assert _read_manifest_document(tmp_path) == payload

