"""Unit tests for public extension hooks on ManagerAgent and ExperimentExecutionAgent."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.modules.code_implementation.schemas import (
    ImplementedVariant,
)
from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.modules.experiment_execution.agent import (
    ExperimentExecutionAgent,
)
from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.modules.manager.agent import ManagerAgent


def test_manager_agent_prompt_suffix_and_hook(tmp_path: Path) -> None:
    agent = ManagerAgent(
        {"manager": {"system_prompt_suffix": "\n[CUSTOM_SUFFIX]"}},
        prompt_hook=lambda prompt: prompt + "\n[HOOK_APPLIED]",
        project_root_path=tmp_path,
    )
    rendered = agent._build_system_prompt()
    assert "[CUSTOM_SUFFIX]" in rendered
    assert rendered.endswith("[HOOK_APPLIED]")


def test_experiment_execution_before_variant_and_env_hooks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENJIUWEN_WORK_DIR", str(tmp_path / "work"))
    code_dir = tmp_path / "code"
    code_dir.mkdir(parents=True)
    script = code_dir / "run.py"
    script.write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--method', required=True)\n"
        "p.add_argument('--output', required=True)\n"
        "a = p.parse_args()\n"
        "with open(a.output, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'method': a.method, 'metrics': {'acc': 0.9}, "
        "'cfg_env': os.getenv('CFG_VAR'), 'hook_env': os.getenv('HOOK_VAR')}, f)\n",
        encoding="utf-8",
    )

    seen_variants: list[str] = []

    def before_variant(v: ImplementedVariant) -> None:
        seen_variants.append(v.name)

    def env_hook(env: dict[str, str]) -> dict[str, str]:
        return {**env, "HOOK_VAR": "from_hook"}

    plan = SimpleNamespace(run_id="run-hooks-01")
    implementation = SimpleNamespace(
        status="ready",
        workspace_dir=str(code_dir),
        code_commit="abc123",
        notes="",
        variants=[
            ImplementedVariant(
                name="baseline",
                invocation=[sys.executable, "run.py", "--method", "baseline"],
            )
        ],
    )
    inputs = SimpleNamespace(
        plan=plan,
        implementation=implementation,
        artifact_path=None,
        target_variants=None,
    )

    executor = ExperimentExecutionAgent(
        {"experiment_execution": {"variant_env": {"CFG_VAR": "from_cfg"}}},
        before_variant=before_variant,
        variant_env_hook=env_hook,
    )
    out = executor.run(inputs)  # type: ignore[arg-type]
    assert out.result.status == "completed"
    assert seen_variants == ["baseline"]
    payload = out.result.variants[0].metrics
    assert payload["cfg_env"] == "from_cfg"
    assert payload["hook_env"] == "from_hook"


def test_experiment_execution_before_variant_abort_propagates(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENJIUWEN_WORK_DIR", str(tmp_path / "work"))
    code_dir = tmp_path / "code"
    code_dir.mkdir(parents=True)

    def abort_before(v: ImplementedVariant) -> None:
        raise RuntimeError(f"budget exceeded before {v.name}")

    plan = SimpleNamespace(run_id="run-hooks-abort")
    implementation = SimpleNamespace(
        status="ready",
        workspace_dir=str(code_dir),
        code_commit="abc123",
        notes="",
        variants=[ImplementedVariant(name="baseline", invocation=[sys.executable, "run.py"])],
    )
    inputs = SimpleNamespace(
        plan=plan,
        implementation=implementation,
        artifact_path=None,
        target_variants=None,
    )
    executor = ExperimentExecutionAgent({}, before_variant=abort_before)
    with pytest.raises(RuntimeError, match="budget exceeded before baseline"):
        executor.run(inputs)  # type: ignore[arg-type]
