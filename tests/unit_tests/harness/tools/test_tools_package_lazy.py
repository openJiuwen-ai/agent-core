# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""The harness tools package resolves its exports lazily.

Importing ``openjiuwen.harness.tools`` must not prepare every tool module;
using a public name still returns the same class/function as the eager
imports did.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[4]


def _child(script: str) -> dict:
    with TemporaryDirectory() as home:
        environment = dict(os.environ)
        environment["HOME"] = home
        environment["PYTHONPATH"] = str(ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True,
            env=environment, cwd=str(ROOT), timeout=120)
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.splitlines()[-1])


class ToolsPackageLazyImportTest(unittest.TestCase):
    def test_importing_the_package_loads_no_tool_submodule(self):
        result = _child(
            "import json, sys\n"
            "import openjiuwen.harness.tools as tools\n"
            "loaded = sorted(m for m in sys.modules if m.startswith('openjiuwen.harness.tools.'))\n"
            "print(json.dumps({'loaded': loaded, 'all': tools.__all__}))\n")
        self.assertEqual(result["loaded"], [])
        self.assertEqual(len(result["all"]), 56)
        self.assertEqual(len(set(result["all"])), 54)

    def test_public_names_resolve_on_use(self):
        result = _child(
            "import json\n"
            "import openjiuwen.harness.tools as tools\n"
            "names = ('BashTool', 'ReadFileTool', 'TodoWriteTool', 'WebFetchWebpageTool', 'ToolSearchTool')\n"
            "print(json.dumps({n: [getattr(tools, n).__module__, getattr(tools, n).__qualname__] for n in names}))\n")
        self.assertEqual(result["BashTool"], ["openjiuwen.harness.tools.shell.bash._tool", "BashTool"])
        self.assertEqual(result["ReadFileTool"], ["openjiuwen.harness.tools.filesystem", "ReadFileTool"])
        self.assertEqual(result["TodoWriteTool"], ["openjiuwen.harness.tools.todo", "TodoWriteTool"])
        self.assertEqual(result["WebFetchWebpageTool"],
                         ["openjiuwen.harness.tools.web.fetch_webpage", "WebFetchWebpageTool"])
        self.assertEqual(result["ToolSearchTool"],
                         ["openjiuwen.harness.tools.tool_discovery.tool_search", "ToolSearchTool"])

    def test_web_and_multimodal_module_attributes_stay_available(self):
        result = _child(
            "import json\n"
            "import openjiuwen.harness.tools as tools\n"
            "print(json.dumps({'web': tools.web.__name__, 'multimodal': tools.multimodal.__name__}))\n")
        self.assertEqual(result, {"web": "openjiuwen.harness.tools.web",
                                  "multimodal": "openjiuwen.harness.tools.multimodal"})


if __name__ == "__main__":
    unittest.main()
