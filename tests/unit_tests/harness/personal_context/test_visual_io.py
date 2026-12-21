from __future__ import annotations

from openjiuwen.harness.personal_context import visual_io


def test_text_cleanup_does_not_register_empty_runs(tmp_path):
    for index in range(1000):
        visual_io.schedule_visual_cleanup(tmp_path, "text", f"run-{index}")
    assert not any(key[0] == str(tmp_path) for key in visual_io._RUNS)
