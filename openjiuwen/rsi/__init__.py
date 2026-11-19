"""Recursive improvement for Harnesses and artifact providers."""

from importlib import import_module

__all__ = [
    "EXTENDED_EVOLVE_PIPELINE",
    "META_EVOLVE_PIPELINE",
    "AutoCoordinatingHarnessConfig",
    # Downstream-facing AutoHarness exports (lazy; see __getattr__).
    "AutoHarnessConfig",
    "AutoHarnessOrchestrator",
    "DataLoaderConfig",
    "EvaluationResultAnalyzerConfig",
    "EvaluatorConfig",
    "MemberOptimizerConfig",
    "ModelConfigs",
    "OrchestratorSchedulingConfig",
    "DataLoader",
    "EvaluationResultAnalysisStrategy",
    "EvaluationResultAnalyzer",
    "TeamEvaluator",
    "MemberOptimizer",
    "ActionDefinition",
    "CaseMapping",
    "DatasetArtifact",
    "EvaluationCaseTraceRef",
    "EvaluationResultAnalysisArtifact",
    "EvaluationResultAnalysisInvocation",
    "TeamIssue",
    "ExtendActivateStage",
    "ExtensionDesign",
    "ExtensionTaskPipeline",
    "IterativeSingleHarnessRequest",
    "IterativeSingleHarnessResult",
    "OptimizationTask",
    "RuntimeExtensionArtifact",
    "SingleHarnessIterativeOptimizationOrchestrator",
    "StageResult",
    "TaskContext",
    "TaskRuntime",
    "build_git_auth_env",
    "create_auto_harness_orchestrator",
    "load_auto_harness_config",
    "load_cases",
    "ArtifactProvider",
    "PaperArtifactProvider",
    "ProgramArtifactProvider",
    "build_request",
    "validate_artifact_task_request",
    "PuctProgramArtifactProvider",
]

_EXPORT_MODULES = {
    "AutoCoordinatingHarnessConfig": "openjiuwen.rsi.harness_rsi.config",
    "DataLoaderConfig": "openjiuwen.rsi.harness_rsi.config",
    "EvaluationResultAnalyzerConfig": "openjiuwen.rsi.harness_rsi.config",
    "EvaluatorConfig": "openjiuwen.rsi.harness_rsi.config",
    "MemberOptimizerConfig": "openjiuwen.rsi.harness_rsi.config",
    "ModelConfigs": "openjiuwen.rsi.harness_rsi.config",
    "OrchestratorSchedulingConfig": "openjiuwen.rsi.harness_rsi.config",
    "DataLoader": "openjiuwen.rsi.harness_rsi.data_loader",
    "EvaluationResultAnalysisStrategy": "openjiuwen.rsi.harness_rsi.evaluation_result_analyzer",
    "EvaluationResultAnalyzer": "openjiuwen.rsi.harness_rsi.evaluation_result_analyzer",
    "TeamEvaluator": "openjiuwen.rsi.harness_rsi.evaluator",
    "MemberOptimizer": "openjiuwen.rsi.harness_rsi.member_optimizer",
    "ActionDefinition": "openjiuwen.rsi.harness_rsi.schema",
    "CaseMapping": "openjiuwen.rsi.harness_rsi.schema",
    "DatasetArtifact": "openjiuwen.rsi.harness_rsi.schema",
    "EvaluationCaseTraceRef": "openjiuwen.rsi.harness_rsi.schema",
    "EvaluationResultAnalysisArtifact": "openjiuwen.rsi.harness_rsi.schema",
    "EvaluationResultAnalysisInvocation": "openjiuwen.rsi.harness_rsi.schema",
    "TeamIssue": "openjiuwen.rsi.harness_rsi.schema",
    "IterativeSingleHarnessRequest": "openjiuwen.rsi.harness_rsi.single_harness",
    "IterativeSingleHarnessResult": "openjiuwen.rsi.harness_rsi.single_harness",
    "SingleHarnessIterativeOptimizationOrchestrator": "openjiuwen.rsi.harness_rsi.single_harness",
    "load_cases": "openjiuwen.rsi.harness_rsi.single_harness",
    "PuctProgramArtifactProvider": "openjiuwen.rsi.artifact_rsi.program_opt",
    "ArtifactProvider": "openjiuwen.rsi.artifact_rsi",
    "PaperArtifactProvider": "openjiuwen.rsi.artifact_rsi",
    "ProgramArtifactProvider": "openjiuwen.rsi.artifact_rsi",
    "build_request": "openjiuwen.rsi.artifact_rsi",
    "validate_artifact_task_request": "openjiuwen.rsi.artifact_rsi",
}

# Map public AutoHarness symbols to their defining modules so
# `import openjiuwen.rsi` does not eagerly pull DeepAgent/security deps.
_AUTO_HARNESS_EXPORTS = {
    "EXTENDED_EVOLVE_PIPELINE": "openjiuwen.rsi.harness_rsi.auto_harness.pipelines",
    "META_EVOLVE_PIPELINE": "openjiuwen.rsi.harness_rsi.auto_harness.pipelines",
    "AutoHarnessConfig": "openjiuwen.rsi.harness_rsi.auto_harness",
    "AutoHarnessOrchestrator": "openjiuwen.rsi.harness_rsi.auto_harness",
    "ExtendActivateStage": "openjiuwen.rsi.harness_rsi.auto_harness.stages.activate",
    "ExtensionDesign": "openjiuwen.rsi.harness_rsi.auto_harness.schema",
    "ExtensionTaskPipeline": (
        "openjiuwen.rsi.harness_rsi.auto_harness.pipelines.extended_evolve_pipeline"
    ),
    "OptimizationTask": "openjiuwen.rsi.harness_rsi.auto_harness.schema",
    "RuntimeExtensionArtifact": "openjiuwen.rsi.harness_rsi.auto_harness.schema",
    "StageResult": "openjiuwen.rsi.harness_rsi.auto_harness.schema",
    "TaskContext": "openjiuwen.rsi.harness_rsi.auto_harness.contexts",
    "TaskRuntime": "openjiuwen.rsi.harness_rsi.auto_harness.contexts",
    "build_git_auth_env": "openjiuwen.rsi.harness_rsi.auto_harness.infra.git_auth",
    "create_auto_harness_orchestrator": "openjiuwen.rsi.harness_rsi.auto_harness",
    "load_auto_harness_config": "openjiuwen.rsi.harness_rsi.auto_harness.schema",
}


def __getattr__(name: str):
    module_name = _EXPORT_MODULES.get(name) or _AUTO_HARNESS_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_name), name)
