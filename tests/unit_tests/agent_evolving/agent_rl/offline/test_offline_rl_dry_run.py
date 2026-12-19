# -*- coding: utf-8 -*-
"""GPU-free dry run of the offline RL pipeline.

The full path needs vLLM and GPUs; this test covers everything around it so a
wiring regression still fails in an ordinary PR gate:

1. **Config composition** — the real Hydra overlay is built from an ``RLConfig``
   and must stay consistent with the platform (device) and the caller's values.
2. **Trajectory** — a real ``TrajectorySpanProcessor`` + ``RLRail`` assemble a
   trajectory from an LLM span carrying token ids.
3. **Trajectory -> rollouts -> reward** — ``trajectory_to_rollouts`` plus the
   example's real ``nl2sql_reward`` against a throwaway SQLite database.
4. **Rollouts -> verl batch** — ``VerlDataProtoConverter`` produces the batch the
   trainer consumes, and it survives the alignment step.

No network, no GPU, no model: everything is built under ``tmp_path``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("torch")
pytest.importorskip("verl")

from openjiuwen.agent_evolving.agent_rl.rl_trainer.ppo_step import (  # noqa: E402
    _run_data_alignment,
)
from openjiuwen.agent_evolving.agent_rl.rl_trainer.verl_converter import (  # noqa: E402
    VerlDataProtoConverter,
)

_EXAMPLE_DIR = Path(__file__).resolve().parents[5] / "examples" / "rl_nl2sql"
_GOLD_SQL = "SELECT count(*) FROM t"
_QUESTION = (
    "Database: database/demo\n\n"
    "Schema:\nCREATE TABLE t (a INTEGER, b TEXT);\n\n"
    "Question: how many rows are there?"
)


@pytest.fixture(scope="module")
def spider_layout(tmp_path_factory) -> Path:
    """A minimal Spider-shaped SQLite directory."""
    root = tmp_path_factory.mktemp("spider")
    db_dir = root / "database" / "demo"
    db_dir.mkdir(parents=True)
    with sqlite3.connect(db_dir / "demo.sqlite") as conn:
        conn.execute("CREATE TABLE t (a INTEGER, b TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'x'), (2, 'y')")
        conn.commit()
    return root


class _StubToken:
    def __init__(self, value: str) -> None:
        self.value = value


class _StubStatement:
    """Minimal ``sqlparse`` statement: enough for ``sql_eval.remove_distinct``."""

    def __init__(self, sql: str) -> None:
        self._tokens = [_StubToken(sql)]

    def flatten(self):
        return self._tokens


@pytest.fixture
def example_modules(spider_layout, monkeypatch):
    """Import the example's reward against the temp database.

    ``sql_eval`` imports ``sqlparse`` at module scope, but only uses it in
    ``remove_distinct`` — and the dry run never feeds it a ``DISTINCT`` query.
    Install a two-line stub instead of adding ``sqlparse`` to the test
    dependency group: this gate must not drag in an example-only dependency.
    """
    if "sqlparse" not in sys.modules:
        stub = types.ModuleType("sqlparse")
        stub.parse = lambda sql, *a, **kw: [_StubStatement(sql)]
        monkeypatch.setitem(sys.modules, "sqlparse", stub)
    monkeypatch.setenv("SPIDER_DATA_DIR", str(spider_layout))
    if str(_EXAMPLE_DIR) not in sys.path:
        sys.path.insert(0, str(_EXAMPLE_DIR))
    import reward
    import sql_eval  # noqa: F401  (imported transitively by reward)
    import tools as tools_module

    # Both modules snapshot SPIDER_DATA_DIR at import time.
    monkeypatch.setattr(tools_module, "SPIDER_DATA_DIR", str(spider_layout))
    monkeypatch.setattr(reward, "SPIDER_DATA_DIR", str(spider_layout))
    return {"reward": reward}


def _rl_config(tmp_path: Path):
    from openjiuwen.agent_evolving.agent_rl import RLConfig
    from openjiuwen.agent_evolving.agent_rl.config.offline_config import (
        AgentRuntimeConfig,
        RolloutConfig,
        TrainingConfig,
    )

    return RLConfig(
        training=TrainingConfig(
            model_path=str(tmp_path / "model"),
            train_files=str(tmp_path / "train.parquet"),
            val_files=str(tmp_path / "dev.parquet"),
            train_batch_size=32,
            total_epochs=1,
            n_gpus_per_node=4,
            visible_device="0,1,2,3",
        ),
        rollout=RolloutConfig(rollout_n=4),
        runtime=AgentRuntimeConfig(system_prompt="sql"),
    )


def test_composed_config_matches_the_platform_and_the_caller(tmp_path) -> None:
    from openjiuwen.agent_evolving.agent_rl.config.offline_config import (
        detect_trainer_device,
    )
    from openjiuwen.agent_evolving.agent_rl.optimizer.rl_optimizer import (
        OfflineRLOptimizer,
    )

    composed = OfflineRLOptimizer(_rl_config(tmp_path))._compose_hydra_config()

    # A CUDA host must not inherit the Ascend resource name.
    assert composed.trainer.device == detect_trainer_device()
    assert composed.actor_rollout_ref.rollout.n == 4
    assert composed.actor_rollout_ref.actor.ppo_mini_batch_size >= 1
    assert composed.data.train_files == str(tmp_path / "train.parquet")
    assert composed.trainer.n_gpus_per_node == 4


def test_trajectory_reward_and_batch_without_accelerator(example_modules) -> None:
    """Rebuild the post-rollout half of the pipeline with no GPU involved."""
    from openjiuwen.agent_evolving.agent_rl.schemas import (
        RolloutMessage,
        trajectory_to_rollouts,
    )

    rollouts = trajectory_to_rollouts(_trajectory())
    assert rollouts, "trajectory produced no rollout"

    # The executor injects the task's ground truth (a JSON blob, as produced by
    # the example's ``task_data_fn``) before scoring.
    rollouts[0].input_prompt["ground_truth"] = json.dumps(
        {"gold_sql": _GOLD_SQL, "db_id": "demo", "db_source": "database"}
    )
    scored = example_modules["reward"].nl2sql_reward(
        RolloutMessage(rollout_info=rollouts, rollout_id="dry-run")
    )
    assert scored["global_reward"] == pytest.approx(1.0)

    assert rollouts[0].input_prompt_ids and rollouts[0].output_response_ids
    batch = VerlDataProtoConverter(pad_token_id=0).convert_samples(
        [
            {
                "sample_id": "dry-run",
                "trajectory": {
                    "prompt_ids": rollouts[0].input_prompt_ids,
                    "response_ids": rollouts[0].output_response_ids,
                    "response_logprobs": [0.0] * len(rollouts[0].output_response_ids),
                },
                "judge": {"score": scored["global_reward"]},
            }
        ]
    )
    assert len(batch) >= 1
    assert "input_ids" in batch.batch

    aligned = _run_data_alignment(_MinimalExecutor(), batch, {}, {})
    assert len(aligned) == len(batch)


class _MinimalExecutor:
    """Just enough executor for the alignment step (alignment size 1)."""

    mini_batch_size = 1


def _trajectory():
    """Assemble a real one-turn trajectory with token ids through the RL rail."""
    import asyncio

    from openjiuwen.agent_evolving.agent_rl.rl_rail import RLRail
    from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
    from openjiuwen.agent_evolving.trajectory.schema import (
        RL_COMPLETION_TOKEN_IDS,
        RL_PROMPT_TOKEN_IDS,
    )
    from openjiuwen.agent_evolving.trajectory.spans import write_llm_exchange
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        InvokeInputs,
        ModelCallInputs,
    )
    from openjiuwen.extensions.observability import semconv

    processor = TrajectorySpanProcessor()
    rail = RLRail(
        session_id="dry-run",
        source="offline",
        case_id="dry-run",
        trajectory_span_processor=processor,
    )
    prompt = [{"role": "user", "content": _QUESTION}]
    completion = [{"role": "assistant", "content": f"### ANSWER: {_GOLD_SQL} ###"}]
    attrs = {
        semconv.GEN_AI_OPERATION_NAME: "chat",
        **write_llm_exchange(prompt, completion),
        RL_PROMPT_TOKEN_IDS: [11, 12, 13, 14],
        RL_COMPLETION_TOKEN_IDS: [21, 22, 23],
    }

    async def _build():
        ctx = AgentCallbackContext(
            agent=None, inputs=InvokeInputs(query=_QUESTION, conversation_id="dry-run")
        )
        await rail.before_invoke(ctx)
        processor.on_end(_llm_span(attrs))
        await rail.after_model_call(
            AgentCallbackContext(agent=None, inputs=ModelCallInputs(response=completion[0]))
        )
        await rail.after_invoke(ctx)
        return rail.get_trajectory(session_id="dry-run")

    trajectory = asyncio.run(_build())
    assert trajectory is not None, "rail produced no trajectory"
    return trajectory


def _llm_span(attrs: dict):
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    context = SpanContext(
        trace_id=1,
        span_id=1,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return ReadableSpan(
        name="chat agentrl",
        context=context,
        resource=Resource.create({}),
        kind=SpanKind.CLIENT,
        attributes=attrs,
        status=Status(StatusCode.OK),
        start_time=1,
        end_time=2,
    )
