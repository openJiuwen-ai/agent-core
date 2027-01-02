# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Tests for Trainer class - training orchestration and edge cases."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.agent_evolving.dataset import Case, CaseLoader, EvaluatedCase
from openjiuwen.agent_evolving.evaluator import BaseEvaluator
from openjiuwen.agent_evolving.optimizer import BaseOptimizer
from openjiuwen.agent_evolving.updater import SingleDimUpdater, Updater
from openjiuwen.agent_evolving.trainer import (
    AdmissionDecision,
    Callbacks,
    Progress,
    Trainer,
    require_higher_mean_score,
)
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import SystemMessage
from openjiuwen.core.operator.llm_call import LLMCallOperator
from openjiuwen.core.operator.skill_call import SkillExperienceOperator


def create_mock_updater():
    """Create mock updater with default behaviors."""
    updater = MagicMock(spec=Updater)
    updater.bind.return_value = 1
    updater.update = AsyncMock(return_value={})
    updater.get_state.return_value = {}
    updater.load_state = MagicMock()
    return updater


def create_mock_evaluator(score: float = 0.8):
    """Create mock evaluator returning scored case."""
    evaluator = MagicMock(spec=BaseEvaluator)
    evaluated_case = MagicMock()
    evaluated_case.score = score
    evaluator.batch_evaluate.return_value = [evaluated_case]
    return evaluator


def create_mock_agent(operator_ids=None):
    """Create mock agent with operators."""
    agent = MagicMock()
    operators = {}
    for op_id in operator_ids or ["llm_op", "tool_op"]:
        op = MagicMock()
        op.operator_id = op_id
        op.get_state.return_value = {"param": "value"}
        op.set_parameter = MagicMock()
        op.get_tunables.return_value = {"system_prompt": "prompt", "enabled": True}
        operators[op_id] = op
    agent.get_operators.return_value = operators
    return agent


def create_evaluated_case(case_id: str = "test_case", score: float = 0.8):
    """Create evaluated test case."""
    case = Case(
        inputs={"query": "test question"},
        label={"answer": "expected answer"},
        case_id=case_id,
    )
    return EvaluatedCase(case=case, answer={"output": "pred"}, score=score)


def create_case_loader(case_count: int = 3):
    """Create case loader with test cases."""
    cases = [
        Case(inputs={"query": f"question {i}"}, label={"answer": "expected"}, case_id=f"case_{i}")
        for i in range(case_count)
    ]
    return CaseLoader(cases)


class TestTrainerInit:
    """Test Trainer initialization via public API behavior."""

    @staticmethod
    def test_init_with_required_args_uses_updater_and_evaluator():
        """Init with updater and evaluator - verified through train behavior."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        trainer = Trainer(updater=updater, evaluator=evaluator)
        # Verify through behavior - updater and evaluator are used in train
        agent = create_mock_agent()
        case_loader = create_case_loader()
        trainer.train(agent=agent, train_cases=case_loader, num_iterations=1)
        updater.bind.assert_called()
        evaluator.batch_evaluate.assert_called()

    @staticmethod
    def test_init_with_optional_config_affects_behavior():
        """Init with optional arguments - verified through early stopping behavior."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        # Set high early stop score to verify it's respected
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.99)]
        trainer = Trainer(
            updater=updater,
            evaluator=evaluator,
            num_parallel=4,
            early_stop_score=0.95,
            checkpoint_dir="/tmp/ckpt",
        )
        agent = create_mock_agent()
        case_loader = create_case_loader()
        # High score should trigger early stop
        result = trainer.train(agent=agent, train_cases=case_loader, num_iterations=10)
        # Verify early_stop_score was respected - train stopped early
        assert result is agent
        updater.update.assert_not_called()

    @staticmethod
    def test_init_defaults_produce_default_behavior():
        """Default parallel is 1, checkpoint disabled - verified through behavior."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        trainer = Trainer(updater=updater, evaluator=evaluator)
        agent = create_mock_agent()
        case_loader = create_case_loader()
        # With defaults, train should work normally
        trainer.train(agent=agent, train_cases=case_loader, num_iterations=1)
        # Verify train executed (checkpoint_dir not set means no checkpointing)
        updater.bind.assert_called()


class TestTrainerApplyUpdates:
    """Test apply_updates static method (public API)."""

    @staticmethod
    def test_train_with_corrupt_checkpoint_starts_fresh(tmp_path):
        """An unreadable resume checkpoint logs and trains from scratch, not crash."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        checkpoint_dir = tmp_path / "ckpt"
        checkpoint_dir.mkdir()
        (checkpoint_dir / "latest.json").write_text('{"version": "v1", "run_i', encoding="utf-8")
        trainer = Trainer(
            updater=updater,
            evaluator=evaluator,
            checkpoint_dir=str(checkpoint_dir),
            resume_from=str(checkpoint_dir / "latest.json"),
        )
        agent = create_mock_agent()
        case_loader = create_case_loader()
        result = trainer.train(agent=agent, train_cases=case_loader, num_iterations=1)
        assert result is agent
        updater.bind.assert_called()

    @staticmethod
    def test_empty_updates():
        """Empty updates does nothing."""
        op = MagicMock()
        Trainer.apply_updates({"op1": op}, {})
        op.set_parameter.assert_not_called()

    @staticmethod
    def test_single_update():
        """Single update calls set_parameter."""
        op = MagicMock()
        Trainer.apply_updates({"op1": op}, {("op1", "system_prompt"): "new prompt"})
        op.set_parameter.assert_called_once_with("system_prompt", "new prompt")

    @staticmethod
    def test_multiple_updates():
        """Multiple updates."""
        op1 = MagicMock()
        op2 = MagicMock()
        Trainer.apply_updates(
            {"op1": op1, "op2": op2},
            {("op1", "p1"): "v1", ("op2", "p2"): "v2"},
        )
        assert op1.set_parameter.call_count == 1
        assert op2.set_parameter.call_count == 1

    @staticmethod
    @pytest.mark.parametrize(
        "updates",
        [
            {("missing_op", "param"): "value"},
            {("op1", "param"): None},
        ],
    )
    def test_skips_invalid_updates(updates):
        """Skips missing operators and None values."""
        op = MagicMock()
        Trainer.apply_updates({"op1": op}, updates)
        op.set_parameter.assert_not_called()


class _RecordingOperator:
    """Minimal operator double tracking parameter state transitions."""

    def __init__(self, operator_id: str, base: dict):
        self.operator_id = operator_id
        self.state = dict(base)

    def get_state(self):
        return dict(self.state)

    def load_state(self, state):
        self.state = dict(state)

    def set_parameter(self, name, value):
        self.state = {**self.state, name: value}


class TestSelectBestCandidateOnVal:
    """Candidate evaluation must leave operator state consistent on failure."""

    @staticmethod
    def test_failed_candidate_evaluation_restores_base_state():
        """A candidate whose evaluation crashes must not leave its mutations applied."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        op = _RecordingOperator("llm_op", {"system_prompt": "base"})
        operators = {"llm_op": op}
        base_state = trainer._snapshot_operators_state(operators)

        calls = {"n": 0}

        def flaky_evaluate(agent, cases):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("judge crashed")
            return 0.5, []

        trainer.evaluate = flaky_evaluate
        candidates = [
            {("llm_op", "system_prompt"): "cand-1"},
            {("llm_op", "system_prompt"): "cand-2"},
        ]

        with pytest.raises(RuntimeError, match="judge crashed"):
            trainer._select_best_candidate_on_val(
                agent=object(), operators=operators, candidates=candidates, val_cases=None,
            )

        assert op.state == base_state["llm_op"]


class TestTrainerPredict:
    """Test predict, predict_only, and evaluate methods (public API)."""

    @staticmethod
    def test_evaluate_calls_batch_evaluate():
        """evaluate calls evaluator.batch_evaluate."""
        evaluator = create_mock_evaluator()
        trainer = Trainer(updater=create_mock_updater(), evaluator=evaluator)
        agent = create_mock_agent()
        case_loader = create_case_loader()
        score, evaluated = trainer.evaluate(agent, case_loader)
        evaluator.batch_evaluate.assert_called()

    @staticmethod
    def test_predict_returns_predictions_and_sessions():
        """predict returns predictions and sessions."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        agent = create_mock_agent()
        case_loader = create_case_loader()

        with patch("openjiuwen.agent_evolving.trainer.trainer.create_agent_session") as mock_session:
            mock_session.return_value = MagicMock()
            predicts, sessions = trainer.predict(agent, case_loader)
            assert len(predicts) == 3
            assert len(sessions) == 3

    @staticmethod
    def test_predict_only_returns_only_predictions():
        """predict_only returns only predictions."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        agent = create_mock_agent()
        case_loader = create_case_loader()
        predicts = trainer.predict_only(agent, case_loader)
        assert len(predicts) == 3


class TestTrainerForward:
    """Test forward method (public API)."""

    @staticmethod
    def test_forward_returns_tuple():
        """forward returns (score, evaluated, trajectories, sessions)."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        agent = create_mock_agent()
        case_loader = create_case_loader()

        with patch("openjiuwen.agent_evolving.trainer.trainer.create_agent_session") as mock_session:
            mock_session.return_value = MagicMock()
            result = trainer.forward(agent, case_loader)
            assert len(result) == 4
            score, evaluated, trajectories, sessions = result
            assert isinstance(score, float)
            assert isinstance(evaluated, list)
            assert isinstance(trajectories, list)
            assert isinstance(sessions, list)


class TestTrainerTrain:
    """Test train method - full integration via public API."""

    @staticmethod
    def test_early_stop():
        """train returns agent when early stop score reached."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.99)]
        trainer = Trainer(updater=updater, evaluator=evaluator, early_stop_score=0.95)
        agent = create_mock_agent()
        case_loader = create_case_loader()
        result = trainer.train(agent=agent, train_cases=case_loader, num_iterations=10)
        assert result is agent
        updater.update.assert_not_called()

    @staticmethod
    def test_no_operator_match():
        """train returns agent when no Operator matches updater."""
        updater = create_mock_updater()
        updater.bind.return_value = 0
        trainer = Trainer(updater=updater, evaluator=create_mock_evaluator())
        agent = create_mock_agent()
        case_loader = create_case_loader()
        result = trainer.train(agent=agent, train_cases=case_loader)
        assert result is agent


class TestTrainerSetCallbacks:
    """Test set_callbacks method (public API) - verified through training behavior."""

    @staticmethod
    def test_callbacks_are_invoked_during_training():
        """Callbacks set via set_callbacks are invoked during training."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.5)]

        callbacks = MagicMock(spec=Callbacks)
        trainer = Trainer(updater=updater, evaluator=evaluator, num_parallel=1)
        trainer.set_callbacks(callbacks)

        agent = create_mock_agent()
        case_loader = create_case_loader()

        trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        # Verify callbacks were invoked - proving set_callbacks worked
        callbacks.on_train_begin.assert_called_once()
        callbacks.on_train_end.assert_called_once()


class TestTrainerPredictException:
    """Test predict method exception handling (public API)."""

    @staticmethod
    def test_handles_invoke_exception():
        """predict handles agent.invoke exception."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        agent = create_mock_agent()
        case_loader = create_case_loader()

        with patch("openjiuwen.agent_evolving.trainer.trainer.create_agent_session") as mock_session:
            mock_session.return_value = MagicMock()
            agent.invoke = MagicMock(side_effect=Exception("test error"))
            predicts, sessions = trainer.predict(agent, case_loader)
            assert len(predicts) == 3
            assert all("error" in str(p) for p in predicts)


class TestProgressEdgeCases:
    """Edge case tests for Progress."""

    @staticmethod
    def test_defaults():
        """Progress with default values."""
        progress = Progress()
        assert progress.start_epoch == 0
        assert progress.current_epoch == 0
        assert progress.max_epoch == 3
        assert progress.best_score == 0.0
        assert progress.current_epoch_score == 0.0

    @staticmethod
    @pytest.mark.parametrize(
        "max_epoch,expected",
        [
            (1, [1]),
            (5, [1, 2, 3, 4, 5]),
            (3, [1, 2, 3]),
        ],
    )
    def test_run_epoch_count(max_epoch, expected):
        """run_epoch returns correct number of epochs."""
        progress = Progress(max_epoch=max_epoch)
        epochs = list(progress.run_epoch())
        assert len(epochs) == len(expected)
        assert epochs == expected

    @staticmethod
    def test_run_epoch_with_start_epoch():
        """run_epoch with non-zero start_epoch."""
        progress = Progress(start_epoch=3, max_epoch=5)
        epochs = list(progress.run_epoch())
        assert len(epochs) == 2
        assert epochs == [4, 5]

    @staticmethod
    def test_run_epoch_updates_current():
        """run_epoch updates current_epoch."""
        progress = Progress(max_epoch=3)
        for _ in progress.run_epoch():
            pass
        assert progress.current_epoch == 3

    @staticmethod
    def test_partial_iteration():
        """run_epoch when iteration is interrupted."""
        progress = Progress(max_epoch=5)
        generator = progress.run_epoch()
        next(generator)
        assert progress.current_epoch == 1
        next(generator)
        assert progress.current_epoch == 2

    @staticmethod
    def test_run_batch():
        """run_batch iteration."""
        progress = Progress(max_batch_iter=3)
        batches = list(progress.run_batch())
        assert len(batches) == 3
        assert progress.best_batch_score == 0.0

    @staticmethod
    def test_run_batch_resets_best():
        """run_batch resets best_batch_score."""
        progress = Progress()
        progress.best_batch_score = 0.99
        list(progress.run_batch())
        assert progress.best_batch_score == 0.0

    @staticmethod
    @pytest.mark.parametrize("score", [0.0, 1.0])
    def test_score_boundary(score):
        """Progress score at boundary."""
        progress = Progress()
        progress.best_score = score
        progress.current_epoch_score = score
        assert progress.best_score >= 0.0
        assert progress.best_score <= 1.0


class TestCallbacksEdgeCases:
    """Edge case tests for Callbacks."""

    @staticmethod
    def test_default_implementations():
        """Callbacks default implementations do nothing."""
        callbacks = Callbacks()
        agent = MagicMock()
        progress = Progress()
        eval_results = [create_evaluated_case()]
        callbacks.on_train_begin(agent, progress, eval_results)
        callbacks.on_train_end(agent, progress, eval_results)
        callbacks.on_train_epoch_begin(agent, progress)
        callbacks.on_train_epoch_end(agent, progress, eval_results)

    @staticmethod
    def test_custom_callback():
        """Custom callback can override default behavior."""
        call_tracker = {"begin": False, "end": False}

        class TrackingCallbacks(Callbacks):
            def on_train_begin(self, agent, progress, eval_info):
                call_tracker["begin"] = True

            def on_train_end(self, agent, progress, eval_info):
                call_tracker["end"] = True

        callbacks = TrackingCallbacks()
        callbacks.on_train_begin(MagicMock(), Progress(), [])
        callbacks.on_train_end(MagicMock(), Progress(), [])
        assert call_tracker["begin"] is True
        assert call_tracker["end"] is True


class TestCaseLoaderEdgeCases:
    """Edge case tests for CaseLoader."""

    @staticmethod
    @pytest.mark.parametrize(
        "cases,expected_len",
        [
            ([], 0),
            ([Case(inputs={"q": "test"}, label={"ans": "expected"}, case_id="single")], 1),
        ],
    )
    def test_case_loader(cases, expected_len):
        """CaseLoader with various case counts."""
        loader = CaseLoader(cases)
        assert len(loader.get_cases()) == expected_len
        if expected_len == 1:
            assert loader.get_cases()[0].case_id == "single"

    @staticmethod
    def test_split_empty():
        """split on empty loader returns two empty loaders."""
        loader = CaseLoader([])
        train, val = loader.split(ratio=0.8)
        assert len(train.get_cases()) == 0
        assert len(val.get_cases()) == 0


class TestEvaluatedCaseEdgeCases:
    """Edge case tests for EvaluatedCase."""

    @staticmethod
    @pytest.mark.parametrize(
        "input_score,expected",
        [
            (-0.5, 0.0),
            (1.5, 1.0),
            (0.0, 0.0),
            (1.0, 1.0),
        ],
    )
    def test_score_clamped(input_score, expected):
        """EvaluatedCase clamps score to [0, 1]."""
        case = Case(inputs={"q": "test"}, label={"ans": "expected"})
        evaluated = EvaluatedCase(case=case, answer={"output": "pred"}, score=input_score)
        assert evaluated.score == expected

    @staticmethod
    def test_default_score_and_reason():
        """EvaluatedCase default score is 0.0, reason is empty."""
        case = Case(inputs={"q": "test"}, label={"ans": "expected"})
        evaluated = EvaluatedCase(case=case, answer={"output": "pred"})
        assert evaluated.score == 0.0
        assert evaluated.reason == ""

    @staticmethod
    def test_properties():
        """EvaluatedCase convenience properties."""
        case = Case(inputs={"q": "test"}, label={"ans": "expected"})
        evaluated = EvaluatedCase(
            case=case,
            answer={"output": "pred"},
            score=0.8,
            reason="Good answer",
        )
        assert evaluated.inputs == case.inputs
        assert evaluated.label == case.label
        assert evaluated.case_id == case.case_id


class TestTrainerTrainMultipleIterations:
    """Test train method with multiple iterations (public API)."""

    @staticmethod
    def test_multiple_iterations():
        """Train runs through multiple iterations."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.5)]

        trainer = Trainer(
            updater=updater,
            evaluator=evaluator,
            early_stop_score=0.95,
            num_parallel=1,
        )
        agent = create_mock_agent()
        case_loader = create_case_loader()

        result = trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=3,
        )

        assert result is agent
        assert updater.update.call_count == 3

    @staticmethod
    def test_early_stop_on_score():
        """Train stops early when score reaches threshold."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.95)]

        trainer = Trainer(
            updater=updater,
            evaluator=evaluator,
            early_stop_score=0.95,
            num_parallel=1,
        )
        agent = create_mock_agent()
        case_loader = create_case_loader()

        result = trainer.train(
            agent=agent,
            train_cases=case_loader,
            num_iterations=10,
        )

        assert result is agent
        updater.update.assert_not_called()

    @staticmethod
    def test_black_box_optimizer_skips_forward():
        """Black-box optimizer skips forward execution."""
        updater = create_mock_updater()
        updater.requires_forward_data.return_value = False
        updater.update.return_value = [{("op1", "param"): "v1"}]

        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.6)]

        trainer = Trainer(updater=updater, evaluator=evaluator, num_parallel=1)
        agent = create_mock_agent()

        operators = {"op1": MagicMock()}
        operators["op1"].get_state.return_value = {}
        operators["op1"].load_state = MagicMock()
        agent.get_operators.return_value = operators

        case_loader = create_case_loader()

        result = trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        assert result is agent
        assert updater.update.call_count == 2

    @staticmethod
    def test_checkpoint_dir_enables_checkpointing():
        """Checkpoint directory enables checkpoint behavior."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.5)]

        trainer = Trainer(
            updater=updater,
            evaluator=evaluator,
            early_stop_score=1.0,
            num_parallel=1,
            checkpoint_dir="/tmp",
        )
        agent = create_mock_agent()
        case_loader = create_case_loader()

        # With checkpoint_dir set, train should execute normally
        result = trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        assert result is agent
        # Verify training executed (checkpointing was enabled)
        updater.bind.assert_called()


class TestTrainerBoundaryCases:
    """Test boundary cases in forward/evaluate/predict methods (public API)."""

    @staticmethod
    @pytest.mark.parametrize(
        "method_name,args,expected",
        [
            ("forward", [CaseLoader([])], (0.0, [], [], [])),
            ("forward", [None], (0.0, [], [], [])),
            ("evaluate", [CaseLoader([])], (0.0, [])),
            ("evaluate", [None], (0.0, [])),
            ("predict_only", [None], []),
            ("predict", [CaseLoader([])], ([], [])),
        ],
    )
    def test_boundary_returns(method_name, args, expected):
        """Methods return correct zeros for empty/None cases."""
        trainer = Trainer(updater=create_mock_updater(), evaluator=create_mock_evaluator())
        agent = create_mock_agent()

        method = getattr(trainer, method_name)
        result = method(agent, *args)
        assert result == expected


class TestTrainerCandidatesWithList:
    """Test train with updater returning list of candidates (public API)."""

    @staticmethod
    def test_with_candidates_list():
        """Train evaluates and selects from list of candidates."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.6)]
        updater.update.return_value = [{("op1", "param"): "candidate1"}]

        trainer = Trainer(updater=updater, evaluator=evaluator, num_parallel=1)
        agent = create_mock_agent()

        operators = {"op1": MagicMock()}
        operators["op1"].get_state.return_value = {}
        operators["op1"].load_state = MagicMock()
        agent.get_operators.return_value = operators

        case_loader = create_case_loader()

        result = trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        assert result is agent
        assert updater.update.call_count == 2


class TestTrainerCallbacksInvocation:
    """Test callback invocation during training (public API)."""

    @staticmethod
    def test_all_callbacks_invoked():
        """All callbacks are invoked during training."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.5)]

        callbacks = MagicMock(spec=Callbacks)
        trainer = Trainer(updater=updater, evaluator=evaluator, num_parallel=1)
        trainer.set_callbacks(callbacks)

        agent = create_mock_agent()
        case_loader = create_case_loader()

        trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        callbacks.on_train_begin.assert_called_once()
        callbacks.on_train_epoch_begin.assert_called()
        callbacks.on_train_epoch_end.assert_called()
        callbacks.on_train_end.assert_called_once()

    @staticmethod
    def test_epoch_callback_receives_progress():
        """Epoch callback receives correct progress."""
        updater = create_mock_updater()
        evaluator = create_mock_evaluator()
        evaluator.batch_evaluate.return_value = [create_evaluated_case(score=0.5)]

        callbacks = MagicMock(spec=Callbacks)
        trainer = Trainer(updater=updater, evaluator=evaluator, num_parallel=1)
        trainer.set_callbacks(callbacks)

        agent = create_mock_agent()
        case_loader = create_case_loader()

        trainer.train(
            agent=agent,
            train_cases=case_loader,
            val_cases=case_loader,
            num_iterations=2,
        )

        epoch_end_call = callbacks.on_train_epoch_end.call_args_list[-1]
        progress = epoch_end_call[0][1]
        assert hasattr(progress, "current_epoch_score")
        assert hasattr(progress, "best_score")


def test_on_train_end_receives_final_validation_evaluation():
    """on_train_end reports the returned agent's evaluation, not the initial baseline."""
    baseline = [create_evaluated_case(score=0.2)]
    final = [create_evaluated_case(score=0.6)]
    evaluator = create_mock_evaluator()
    # baseline on val, forward on train, validation after the update
    evaluator.batch_evaluate.side_effect = [baseline, baseline, final]
    callbacks = MagicMock(spec=Callbacks)
    trainer = Trainer(updater=create_mock_updater(), evaluator=evaluator, callbacks=callbacks)

    trainer.train(agent=create_mock_agent(), train_cases=create_case_loader(1), num_iterations=1)

    assert callbacks.on_train_end.call_args.args[2] is final


def _prompt_agent(initial="start"):
    """Agent with one real, restorable prompt operator."""
    agent = MagicMock()
    op = LLMCallOperator(initial, "{{query}}", freeze_user_prompt=False, operator_id="llm_op")
    agent.get_operators.return_value = {"llm_op": op}

    async def invoke(inputs, session=None):
        state = op.get_state()
        prompt = state["system_prompt"]
        return {"prompt": prompt if isinstance(prompt, str) else prompt[0].content, "user": state["user_prompt"]}

    agent.invoke = invoke
    return agent, op


def _prompt_evaluator(scores):
    """Score each case by the prompt that produced its answer."""
    evaluator = MagicMock(spec=BaseEvaluator)

    def batch_evaluate(cases, predicts, num_parallel=1):
        return [
            EvaluatedCase(case=case, answer=predict, score=scores[predict["prompt"]])
            for case, predict in zip(cases, predicts)
        ]

    evaluator.batch_evaluate.side_effect = batch_evaluate
    return evaluator


def _prompts(*values):
    proposals = [{("llm_op", "system_prompt"): value} for value in values]
    return proposals if len(proposals) > 1 else proposals[0]


def _writes(value, returned=None):
    """Update step that writes the system prompt itself before returning."""

    def step(op):
        op.set_parameter("system_prompt", value)
        return returned

    return step


class _DirectWritebackOptimizer(BaseOptimizer):
    """Writes to its operators in _step() and returns no updates."""

    def __init__(self, value):
        super().__init__()
        self._value = value

    @staticmethod
    def default_targets():
        return ["system_prompt"]

    async def _backward(self, signals):
        return None

    def _step(self):
        for op in self._operators.values():
            op.set_parameter("system_prompt", self._value)
        return {}


class _InPlaceOperator:
    """Hands out its own state, keeps the state it is given, and edits it in place."""

    def __init__(self):
        self.state = {"system_prompt": ["start"], "user_prompt": ["{{query}}"]}

    def get_tunables(self):
        return dict.fromkeys(self.state)

    def get_state(self):
        return self.state

    def load_state(self, state):
        self.state = state

    def set_parameter(self, target, value):
        self.state[target][0] = value


class _VersionLog(Callbacks):
    """Notes per hook which prompt the agent holds, which one was evaluated, and best_score."""

    def __init__(self):
        self.entries = []

    def _note(self, hook, agent, progress, eval_info):
        held = agent.get_operators()["llm_op"].get_state()["system_prompt"]
        self.entries.append((hook, held, eval_info[0].answer["prompt"], progress.best_score))

    def on_train_begin(self, agent, progress, eval_info):
        self._note("begin", agent, progress, eval_info)

    def on_update_rejected(self, agent, progress, eval_info, reason):
        self._note("rejected", agent, progress, eval_info)

    def on_train_epoch_end(self, agent, progress, eval_info):
        self._note("epoch_end", agent, progress, eval_info)

    def on_train_end(self, agent, progress, eval_info):
        self._note("end", agent, progress, eval_info)


def _veto_better(current, proposed):
    return AdmissionDecision(proposed[0].answer["prompt"] != "better", "vetoed")


SCORES = {"start": 0.5, "good": 0.8, "better": 0.9, "bad": 0.2, "worse": 0.1}


class TestTrainerAdmission:
    """Trainer(admission=...) keeps a version only when the gate accepts it."""

    @staticmethod
    def _train(script, *, admission=require_higher_mean_score, scores=None, callbacks=None, **trainer_kwargs):
        """Run one epoch per script entry: the updates to return, or a step that also writes to the operator."""
        agent, op = _prompt_agent()
        steps = iter(script)

        def update(trajectories, evaluated, config):
            step = next(steps)
            return step(op) if callable(step) else step

        updater = create_mock_updater()
        updater.update = AsyncMock(side_effect=update)
        callbacks = callbacks or MagicMock(spec=Callbacks)
        trainer = Trainer(
            updater=updater,
            evaluator=_prompt_evaluator(scores or SCORES),
            callbacks=callbacks,
            admission=admission,
            **trainer_kwargs,
        )
        trainer.train(agent=agent, train_cases=create_case_loader(2), num_iterations=len(script))
        return op.get_state()["system_prompt"], callbacks

    def test_worse_single_update_is_rolled_back(self):
        prompt, callbacks = self._train([_prompts("bad")])

        assert prompt == "start"
        _, progress, rejected, reason = callbacks.on_update_rejected.call_args.args
        assert [case.score for case in rejected] == [0.2, 0.2]
        assert reason == "mean validation score 0.5000 -> 0.2000"
        assert progress.best_score == 0.5
        assert [case.score for case in callbacks.on_train_end.call_args.args[2]] == [0.5, 0.5]

    def test_candidates_all_worse_keep_current_version(self):
        prompt, callbacks = self._train([_prompts("worse", "bad")])

        assert prompt == "start"
        assert [case.score for case in callbacks.on_update_rejected.call_args.args[2]] == [0.2, 0.2]

    def test_later_worse_epoch_does_not_replace_best(self):
        prompt, callbacks = self._train([_prompts("good"), _prompts("bad")])

        assert prompt == "good"
        assert callbacks.on_update_rejected.call_count == 1
        assert [case.score for case in callbacks.on_train_end.call_args.args[2]] == [0.8, 0.8]

    @pytest.mark.parametrize(
        "step",
        [_prompts("bad"), _prompts("worse", "bad"), _writes("bad", {})],
        ids=["single_update", "candidates", "direct_writeback"],
    )
    def test_epoch_end_after_a_rejection_gets_the_kept_version_and_its_evaluation(self, step):
        log = _VersionLog()

        self._train([step], callbacks=log)

        assert log.entries == [
            ("begin", "start", "start", 0.5),
            ("rejected", "start", "bad", 0.5),
            ("epoch_end", "start", "start", 0.5),
            ("end", "start", "start", 0.5),
        ]

    def test_only_the_rejection_hook_sees_a_version_the_agent_does_not_hold(self):
        log = _VersionLog()

        self._train([_prompts("good"), _prompts("worse", "bad"), {}, _prompts("better")], callbacks=log)

        assert log.entries == [
            ("begin", "start", "start", 0.5),
            ("epoch_end", "good", "good", 0.8),
            ("rejected", "good", "bad", 0.8),
            ("epoch_end", "good", "good", 0.8),
            ("epoch_end", "good", "good", 0.8),
            ("epoch_end", "better", "better", 0.9),
            ("end", "better", "better", 0.9),
        ]

    def test_early_stop_follows_the_kept_version(self):
        log = _VersionLog()
        script = [_prompts("better"), _prompts("good"), _prompts("bad")]

        self._train(script, admission=_veto_better, callbacks=log, early_stop_score=0.8)

        assert log.entries[1:] == [
            ("rejected", "start", "better", 0.5),
            ("epoch_end", "start", "start", 0.5),
            ("epoch_end", "good", "good", 0.8),
            ("end", "good", "good", 0.8),
        ]

    def test_sorting_results_in_place_does_not_change_later_comparisons(self):
        def sort_in_place(results):
            results.sort(key=lambda case: case.case_id, reverse=True)

        def gate(current, proposed):
            seen.append([case.case_id for case in current])
            sort_in_place(current)
            sort_in_place(proposed)
            return require_higher_mean_score(current, proposed)

        seen = []
        callbacks = MagicMock(spec=Callbacks)
        callbacks.on_train_begin.side_effect = lambda agent, progress, eval_info: sort_in_place(eval_info)
        callbacks.on_train_epoch_end.side_effect = lambda agent, progress, eval_info: sort_in_place(eval_info)

        self._train([_prompts("good"), _prompts("bad"), _prompts("better")], admission=gate, callbacks=callbacks)

        assert seen == [["case_0", "case_1"]] * 3

    def test_custom_gate_chooses_among_accepted_candidates(self):
        prompt, callbacks = self._train([_prompts("good", "better")], admission=_veto_better)

        assert prompt == "good"
        callbacks.on_update_rejected.assert_not_called()

    def test_custom_gate_accepting_lower_score_defines_best_score(self):
        def accept_all(current, proposed):
            return AdmissionDecision(True)

        prompt, callbacks = self._train([_prompts("bad")], admission=accept_all)

        assert prompt == "bad"
        assert callbacks.on_train_end.call_args.args[1].best_score == 0.2

    def test_no_proposal_is_not_a_rejection(self):
        prompt, callbacks = self._train([{}])

        assert prompt == "start"
        callbacks.on_update_rejected.assert_not_called()

    @pytest.mark.parametrize("returned", [{}, None, []], ids=["empty_dict", "none", "no_candidates"])
    def test_accepted_direct_writeback_is_kept(self, returned):
        prompt, callbacks = self._train([_writes("good", returned)])

        assert prompt == "good"
        callbacks.on_update_rejected.assert_not_called()
        _, progress, evaluated = callbacks.on_train_end.call_args.args
        assert progress.best_score == 0.8
        assert [case.score for case in evaluated] == [0.8, 0.8]

    @pytest.mark.parametrize("returned", [{}, None, []], ids=["empty_dict", "none", "no_candidates"])
    def test_rejected_direct_writeback_is_rolled_back(self, returned):
        prompt, callbacks = self._train([_writes("bad", returned)])

        assert prompt == "start"
        assert callbacks.on_update_rejected.call_count == 1
        assert [case.score for case in callbacks.on_update_rejected.call_args.args[2]] == [0.2, 0.2]

    @pytest.mark.parametrize(("written", "kept", "rejections"), [("good", "good", 0), ("bad", "start", 1)])
    def test_direct_writeback_optimizer_goes_through_the_gate(self, written, kept, rejections):
        agent, op = _prompt_agent()
        callbacks = MagicMock(spec=Callbacks)
        trainer = Trainer(
            updater=SingleDimUpdater(_DirectWritebackOptimizer(written)),
            evaluator=_prompt_evaluator(SCORES),
            callbacks=callbacks,
            admission=require_higher_mean_score,
        )

        trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert op.get_state()["system_prompt"] == kept
        assert callbacks.on_update_rejected.call_count == rejections

    def test_direct_and_returned_changes_are_accepted_together(self):
        prompt, callbacks = self._train([_writes("good", {("llm_op", "user_prompt"): "{{query}} briefly"})])

        assert prompt == "good"
        agent, _, evaluated = callbacks.on_train_end.call_args.args
        assert evaluated[0].answer == {"prompt": "good", "user": "{{query}} briefly"}
        assert agent.get_operators()["llm_op"].get_state()["user_prompt"] == "{{query}} briefly"

    def test_direct_and_returned_changes_are_rejected_together(self):
        prompt, callbacks = self._train([_writes("bad", {("llm_op", "user_prompt"): "{{query}} briefly"})])

        assert prompt == "start"
        agent, _, rejected, _ = callbacks.on_update_rejected.call_args.args
        assert rejected[0].answer == {"prompt": "bad", "user": "{{query}} briefly"}
        assert agent.get_operators()["llm_op"].get_state()["user_prompt"] == "{{query}}"

    def test_candidates_start_from_the_directly_written_version(self):
        prompt, callbacks = self._train([_writes("good", [{}, *_prompts("bad", "worse")])])

        assert prompt == "good"
        callbacks.on_update_rejected.assert_not_called()

    @pytest.mark.parametrize(
        "step",
        [{}, [], _prompts("start"), _writes("start", {})],
        ids=["empty_dict", "no_candidates", "returned_same_value", "wrote_same_value"],
    )
    def test_unchanged_version_is_not_judged(self, step):
        gate = MagicMock(side_effect=require_higher_mean_score)

        prompt, callbacks = self._train([step], admission=gate)

        assert prompt == "start"
        gate.assert_not_called()
        callbacks.on_update_rejected.assert_not_called()

    def test_failed_update_undoes_its_direct_writeback(self):
        def write_then_fail(trajectories, evaluated, config):
            op.set_parameter("system_prompt", "bad")
            raise KeyError("update failed")

        agent, op = _prompt_agent()
        updater = create_mock_updater()
        updater.update = AsyncMock(side_effect=write_then_fail)
        trainer = Trainer(updater=updater, evaluator=_prompt_evaluator(SCORES), admission=require_higher_mean_score)

        with pytest.raises(KeyError):
            trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert op.get_state()["system_prompt"] == "start"

    def test_message_list_edited_in_place_is_rolled_back(self):
        def edit_in_place(trajectories, evaluated, config):
            messages = op.get_state()["system_prompt"]
            messages[0].content = "bad"
            return {("llm_op", "system_prompt"): messages}

        agent, op = _prompt_agent([SystemMessage(content="start")])
        updater = create_mock_updater()
        updater.update = AsyncMock(side_effect=edit_in_place)
        trainer = Trainer(updater=updater, evaluator=_prompt_evaluator(SCORES), admission=require_higher_mean_score)

        trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert op.get_state()["system_prompt"][0].content == "start"

    @pytest.mark.parametrize(
        ("proposals", "kept", "judged"),
        [
            (_prompts("better", "good"), "better", ["better", "good"]),
            (_prompts("worse", "bad"), "start", ["worse", "bad"]),
            ([_prompts("bad"), {("llm_op", "user_prompt"): "briefly"}], "start", ["bad", "start"]),
        ],
        ids=["accepted_then_weaker", "all_rejected", "next_edits_another_target"],
    )
    def test_proposals_do_not_share_state_edited_in_place(self, proposals, kept, judged):
        op = _InPlaceOperator()
        agent = MagicMock()
        agent.get_operators.return_value = {"llm_op": op}
        agent.invoke = AsyncMock(side_effect=lambda inputs, session=None: {"prompt": op.state["system_prompt"][0]})
        updater = create_mock_updater()
        updater.update = AsyncMock(return_value=proposals)
        seen = []

        def gate(current, proposed):
            seen.append(proposed[0].answer["prompt"])
            return require_higher_mean_score(current, proposed)

        trainer = Trainer(updater=updater, evaluator=_prompt_evaluator(SCORES), admission=gate)

        trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert seen == judged
        assert op.state == {"system_prompt": [kept], "user_prompt": ["{{query}}"]}

    def test_failing_gate_restores_kept_version(self):
        def broken(current, proposed):
            raise KeyError("gate failed")

        agent, op = _prompt_agent()
        updater = create_mock_updater()
        updater.update = AsyncMock(return_value=_prompts("good"))
        trainer = Trainer(updater=updater, evaluator=_prompt_evaluator(SCORES), admission=broken)

        with pytest.raises(KeyError):
            trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert op.get_state()["system_prompt"] == "start"

    def test_checkpoint_and_resume_hold_the_kept_version(self, tmp_path):
        latest = tmp_path / "latest.json"
        self._train([_prompts("good"), _prompts("bad")], checkpoint_dir=str(tmp_path))
        saved = json.loads(latest.read_text(encoding="utf-8"))
        assert saved["operators_state"]["llm_op"]["system_prompt"] == "good"
        assert saved["best"]["best_score"] == 0.8

        prompt, callbacks = self._train([_prompts("bad")] * 3, checkpoint_dir=str(tmp_path), resume_from=str(latest))

        assert prompt == "good"
        assert callbacks.on_update_rejected.call_count == 1

    def test_black_box_updater_gets_a_baseline(self):
        agent, op = _prompt_agent()
        updater = create_mock_updater()
        updater.requires_forward_data = MagicMock(return_value=False)
        updater.update = AsyncMock(return_value=_prompts("bad"))
        trainer = Trainer(updater=updater, evaluator=_prompt_evaluator(SCORES), admission=require_higher_mean_score)

        trainer.train(agent=agent, val_cases=create_case_loader(1), num_iterations=1)

        assert op.get_state()["system_prompt"] == "start"

    def test_admission_without_cases_is_refused(self):
        updater = create_mock_updater()
        trainer = Trainer(updater=updater, evaluator=create_mock_evaluator(), admission=require_higher_mean_score)

        with pytest.raises(BaseError):
            trainer.train(agent=create_mock_agent(), num_iterations=1)

        updater.update.assert_not_called()

    def test_operator_without_state_is_refused_before_writing(self):
        agent = create_mock_agent(["llm_op"])
        op = agent.get_operators()["llm_op"]
        op.get_state.return_value = {}
        updater = create_mock_updater()
        updater.update = AsyncMock(return_value=_prompts("good"))
        trainer = Trainer(updater=updater, evaluator=create_mock_evaluator(), admission=require_higher_mean_score)

        with pytest.raises(BaseError):
            trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        op.set_parameter.assert_not_called()

    def test_direct_writeback_to_operator_without_state_is_refused_before_writing(self):
        written = []
        op = SkillExperienceOperator("demo", on_parameter_updated=lambda target, value: written.append(value))
        agent = MagicMock()
        agent.get_operators.return_value = {op.operator_id: op}
        updater = create_mock_updater()
        updater.update = AsyncMock(side_effect=lambda *args, **kwargs: op.set_parameter("experiences", "note"))
        trainer = Trainer(updater=updater, evaluator=create_mock_evaluator(), admission=require_higher_mean_score)

        with pytest.raises(BaseError, match=op.operator_id):
            trainer.train(agent=agent, train_cases=create_case_loader(1), num_iterations=1)

        assert written == []

    def test_without_admission_every_update_is_applied(self):
        log = _VersionLog()

        prompt, _ = self._train([_prompts("bad")], admission=None, callbacks=log)

        assert prompt == "bad"
        assert log.entries == [
            ("begin", "start", "start", 0.5),
            ("epoch_end", "bad", "bad", 0.5),
            ("end", "bad", "bad", 0.5),
        ]
