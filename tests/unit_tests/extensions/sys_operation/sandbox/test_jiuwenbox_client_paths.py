# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""_JiuwenBoxClient 沙箱内执行路径的纯单测（无需真实 jiuwenbox 服务）。

CR-001 回归：经 ``client.exec`` 在沙箱 daemon 内执行的命令必须用绝对路径
（``/bin/bash``）——daemon 继承 jiuwenbox-server 的 PATH（sudo env 启动可能
不含 /bin），裸 ``bash`` 会 'command not found'，append / 分块上传链路在
真实部署环境下全量失败。execute_cmd / execute_cmd_stream 的沙箱 exec 路径
已改造为 /bin/bash，append_bytes 是同一修复场景下的同构调用链，不得回退。
"""

from __future__ import annotations

from openjiuwen.extensions.sys_operation.sandbox.providers.jiuwenbox import _JiuwenBoxClient


def test_append_bytes_uses_absolute_bash_path(monkeypatch) -> None:
    """append_bytes 的沙箱 exec 命令必须以 /bin/bash 开头（修复前为裸 'bash'）。"""
    captured: dict = {}

    def _fake_exec(self, sandbox_id: str, command, **kwargs):
        captured["sandbox_id"] = sandbox_id
        captured["command"] = list(command)
        captured["kwargs"] = kwargs
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(_JiuwenBoxClient, "exec", _fake_exec)
    client = object.__new__(_JiuwenBoxClient)

    client.append_bytes("sbx-1", "/workspace/blob/part-001", b"chunk-bytes")

    assert captured["sandbox_id"] == "sbx-1"
    # 修复前为裸 "bash"：daemon PATH 受限时 append 管道整体失败（CR-001）。
    assert captured["command"][0] == "/bin/bash"
    assert captured["command"][1] == "-lc"
    assert captured["command"][2].startswith("set -euo pipefail")
    # 目标路径经位置参数传入，不经命令行拼接。
    assert captured["command"][3:] == ["jiuwenbox-append", "/workspace/blob/part-001"]
    # 内容经 stdin 的 base64 管道写入，不出现在命令行里。
    assert captured["kwargs"]["stdin"]
