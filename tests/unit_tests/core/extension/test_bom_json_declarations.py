# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Package manifests written by Windows editors may carry a UTF-8 BOM."""

from __future__ import annotations

import json
from pathlib import Path

from openjiuwen.core.extension.manifest import load_manifest
from openjiuwen.core.extension.schema.mcp import load_mcp_config

_BOM = b"\xef\xbb\xbf"


def test_manifest_with_utf8_bom_loads(tmp_path: Path) -> None:
    payload = {
        "package_type": "extension",
        "schemaVersion": 1,
        "package": {"id": "bom-package", "version": "1.0.0", "displayName": "BOM Package"},
        "extensions": [{"id": "ext", "runtime": "backend", "module": "extensions/ext/extension.py"}],
    }
    module = tmp_path / "extensions" / "ext" / "extension.py"
    module.parent.mkdir(parents=True)
    module.write_text("VALUE = 1" + chr(10), encoding="utf-8")
    (tmp_path / "manifest.json").write_bytes(_BOM + json.dumps(payload).encode("utf-8"))

    manifest = load_manifest(tmp_path)

    assert manifest.package_id == "bom-package"
    assert manifest.version == "1.0.0"


def test_mcp_json_with_utf8_bom_loads(tmp_path: Path) -> None:
    payload = {
        "mcpServers": {
            "weather": {
                "client_type": "stdio",
                "params": {"command": "python", "args": ["server.py"]},
            }
        }
    }
    (tmp_path / "mcp.json").write_bytes(_BOM + json.dumps(payload).encode("utf-8"))

    specs = load_mcp_config(tmp_path, "bom.package")

    assert len(specs) == 1
    assert specs[0].name == "weather"
    assert specs[0].params["command"] == "python"
