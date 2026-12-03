# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from pathlib import Path

from openjiuwen.harness.tools.shell.bash._output import (
    CommandOutput,
    render_tool_content,
    truncate_output,
)


class TestTruncateOutput:

    def test_short_text_unchanged(self) -> None:
        text = "hello world"
        assert truncate_output(text, 1000) == text

    def test_exact_limit_unchanged(self) -> None:
        text = "x" * 100
        assert truncate_output(text, 100) == text

    def test_long_text_has_gap_marker(self) -> None:
        text = "x" * 500
        result = truncate_output(text, 250)
        assert "lines omitted" in result

    def test_head_and_tail_preserved(self) -> None:
        lines = [f"line-{i}" for i in range(100)]
        text = "\n".join(lines)
        result = truncate_output(text, 200)
        assert result.startswith("line-0")
        assert "line-99" in result
        assert "lines omitted" in result

    def test_total_length_reasonable(self) -> None:
        text = "x" * 500
        result = truncate_output(text, 250)
        # head(200) + gap marker + tail(50) + newlines — should be in reasonable range
        assert len(result) < 300

    def test_empty_text(self) -> None:
        assert truncate_output("", 100) == ""

    def test_custom_head_ratio(self) -> None:
        text = "A" * 300 + "B" * 300
        result = truncate_output(text, 200, head_ratio=0.5)
        assert result.startswith("A")
        assert result.endswith("B" * 100)

    def test_multiline_omitted_count(self) -> None:
        lines = [f"L{i}" for i in range(50)]
        text = "\n".join(lines)
        result = truncate_output(text, 60)
        # the gap marker should report how many newlines were in the omitted region
        assert "lines omitted" in result


class TestRenderToolContentErrorPath:
    def test_error_output_over_limit_is_persisted(self) -> None:
        """失败命令同样受 max_output_chars 约束。

        回归：``render_tool_content`` 的 is_error 分支曾直接返回全文，
        失败命令因此绕过 20000 字符默认上限（8.36M 字符的 dir 报错把
        tool_result 撑到 16.7MB）。
        """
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
