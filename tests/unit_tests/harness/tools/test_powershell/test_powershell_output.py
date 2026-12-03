# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from pathlib import Path

from openjiuwen.harness.tools.shell.powershell._output import (
    CommandOutput,
    render_tool_content,
)


class TestPowerShellRenderToolContentErrorPath:
    def test_error_output_over_limit_is_persisted(self) -> None:
        """失败命令同样受 max_output_chars 约束（与 bash 同形）。"""
        output = CommandOutput(
            stdout="",
            stderr="e" * 50_000,
            exit_code=1,
            max_output_chars=1_000,
        )
        content, is_error = render_tool_content(output, True)
        assert is_error is True
        assert content.startswith("Exit code 1")
        assert "<persisted-output>" in content
        assert "Output too large" in content
        assert len(content) < 5_000

    def test_error_output_within_limit_is_unchanged(self) -> None:
        output = CommandOutput(
            stdout="",
            stderr="boom",
            exit_code=1,
            max_output_chars=1_000,
        )
        content, is_error = render_tool_content(output, True)
        assert is_error is True
        assert content == "Exit code 1\nboom"


def test_error_persisted_file_matches_preview_order() -> None:
    output = CommandOutput(
        stdout="STDOUT-END",
        stderr="STDERR-START",
        exit_code=1,
        max_output_chars=10,
    )
    content, _ = render_tool_content(output, True)
    path = content.split("Full output saved to: ", 1)[1].split("\n", 1)[0].strip()
    saved = Path(path)
    try:
        text = saved.read_text(encoding="utf-8")
        assert text.startswith("STDERR-START")
        assert "STDOUT-END" in text
    finally:
        saved.unlink(missing_ok=True)
