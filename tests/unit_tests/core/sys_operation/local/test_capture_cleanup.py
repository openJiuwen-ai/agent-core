# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from pathlib import Path

from openjiuwen.core.sys_operation.local.shell_operation import _cleanup_capture


def test_cleanup_capture_keeps_caller_path_in_mixed_case(tmp_path: Path) -> None:
    temp_dir = tmp_path / "tmp-capture"
    temp_dir.mkdir()
    owned = temp_dir / "cmd.stdout.log"
    owned.write_text("owned", encoding="utf-8")
    caller = tmp_path / "caller.stderr.log"
    caller.write_text("caller", encoding="utf-8")

    _cleanup_capture(str(caller), str(owned), temp_dir)

    assert caller.exists()
    assert not owned.exists()
    assert not temp_dir.exists()


def test_cleanup_capture_without_temp_dir_keeps_both_files(tmp_path: Path) -> None:
    stdout_path = tmp_path / "out.log"
    stderr_path = tmp_path / "err.log"
    stdout_path.write_text("out", encoding="utf-8")
    stderr_path.write_text("err", encoding="utf-8")

    _cleanup_capture(str(stdout_path), str(stderr_path), None)

    assert stdout_path.exists()
    assert stderr_path.exists()
