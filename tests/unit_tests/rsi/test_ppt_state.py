"""State transitions reject invalid control flow."""

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, load_task, transition


def test_persistent_transitions(tmp_path):
    task = {"status": "INIT"}
    transition(tmp_path, task, "BRIEF_ALIGN")
    transition(tmp_path, task, "WAIT_USER", "needs confirmation")
    assert load_task(tmp_path)["history"][-1]["to"] == "WAIT_USER"
    with pytest.raises(ValueError, match="Illegal"):
        transition(tmp_path, task, "EXECUTE")
    transition(tmp_path, task, "STOPPED", "cancelled")
    with pytest.raises(ValueError, match="Illegal"):
        transition(tmp_path, task, "GENERATE")


def test_config_rejects_invalid_limits():
    with pytest.raises(ValueError):
        FlowConfig(max_tokens=0)
