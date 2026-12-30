# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public Symphony fingerprint, evaluation, graph, and orchestration APIs."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

from openjiuwen.symphony.config import SymphonyConfig, OrchestrationConfig
from openjiuwen.symphony.evaluation import EvaluationContext, EvaluationSuite, EvaluationWindow, Evaluator
from openjiuwen.symphony.flow import LLMPackageReviewAgent
from openjiuwen.symphony.flow.models import CombinationCandidate
from openjiuwen.symphony.graph_engine import SymphonyGraphEngine
from openjiuwen.symphony.interfaces import (
    AtomicCapabilityProvider,
    CapabilityProvider,
    CapabilityGraphUpdater,
    SymphonyLLM,
)
from openjiuwen.symphony.models import (
    CapabilityCall,
    CapabilityDescriptor,
    CapabilityFingerprint,
    CapabilityIO,
    EvaluationCase,
    EvidenceRef,
    FailureReason,
    FailureSeverity,
    FingerprintArtifact,
    ImprovementSuggestion,
    MetricResult,
    MetricStatus,
    QualityConfidence,
    QualityResult,
    SemanticProfile,
    SourceSnapshot,
    SuggestionPriority,
)
from openjiuwen.symphony.observation import (
    GRAPH_EVOLUTION_INPUT_SCHEMA,
    EvidenceStrength,
    EvolutionEdgeMetadata,
    EvolutionGraph,
    EvolutionGraphEdge,
    EvolutionGraphNode,
    FailureDomain,
    GraphEvolutionInput,
    GraphSnapshot,
    GraphSnapshotRef,
    ObservationReceipt,
    TaskEvidence,
    TaskOutcome,
    TaskOutcomeLabel,
    TraceEvidence,
)
from openjiuwen.symphony.orchestration import (
    CapabilityGraph,
    GraphArtifactStatus,
    GraphBuildResult,
    GraphMutationDelta,
    GraphMutationResult,
    OrchestrationPlan,
    OrchestrationProgress,
    OrchestrationService,
    PlanningContext,
    PlanningInput,
    PrepareArtifactHook,
    PreparedRoute,
    RoutingCapability,
    RoutingExperience,
)
from openjiuwen.symphony.orchestration.artifacts import GraphArtifactStore
from openjiuwen.symphony.runtime import EvolutionSubmitResult, SymphonyRuntime
from openjiuwen.symphony.shared import ArtifactSpec, Fingerprint, ParameterSpec, normalize_name_key
from openjiuwen.symphony.shared.fingerprint import (
    FINGERPRINT_ARTIFACT_FILENAME,
    FINGERPRINT_SCHEMA_VERSION,
    FingerprintArtifactStore,
    FingerprintService,
    IONameVocabulary,
    ScanDiagnostic,
    ScanResult,
    SkillFolderScanner,
    SkillManifestParser,
    capability_content_hash,
)

if TYPE_CHECKING:
    from openjiuwen.symphony import agent as agent
    from openjiuwen.symphony import discovery as discovery
    from openjiuwen.symphony import flow as flow
    from openjiuwen.symphony import retrieval as retrieval
    from openjiuwen.symphony import shared as shared

CapabilityInput = ParameterSpec
CapabilityOutput = ArtifactSpec
_LAZY_MODULES = frozenset({"agent", "discovery", "flow", "retrieval", "shared"})

__all__ = [
    "PlanningContext",
    "PreparedRoute",
    "RoutingCapability",
    "RoutingExperience",
    "FINGERPRINT_ARTIFACT_FILENAME",
    "FINGERPRINT_SCHEMA_VERSION",
    "GRAPH_EVOLUTION_INPUT_SCHEMA",
    "ArtifactSpec",
    "AtomicCapabilityProvider",
    "CapabilityCall",
    "CombinationCandidate",
    "CapabilityDescriptor",
    "CapabilityFingerprint",
    "CapabilityGraph",
    "CapabilityIO",
    "CapabilityInput",
    "CapabilityOutput",
    "CapabilityProvider",
    "EvidenceStrength",
    "EvaluationCase",
    "EvaluationContext",
    "EvaluationSuite",
    "EvaluationWindow",
    "EvolutionGraph",
    "EvolutionGraphEdge",
    "EvolutionGraphNode",
    "EvolutionSubmitResult",
    "EvolutionEdgeMetadata",
    "Evaluator",
    "EvidenceRef",
    "FailureReason",
    "FailureSeverity",
    "FailureDomain",
    "Fingerprint",
    "FingerprintArtifact",
    "FingerprintArtifactStore",
    "FingerprintService",
    "GraphArtifactStatus",
    "GraphArtifactStore",
    "GraphBuildResult",
    "GraphEvolutionInput",
    "GraphMutationDelta",
    "GraphMutationResult",
    "GraphSnapshot",
    "GraphSnapshotRef",
    "LLMPackageReviewAgent",
    "IONameVocabulary",
    "ImprovementSuggestion",
    "MetricResult",
    "MetricStatus",
    "OrchestrationConfig",
    "OrchestrationPlan",
    "OrchestrationProgress",
    "OrchestrationService",
    "ObservationReceipt",
    "ParameterSpec",
    "PlanningInput",
    "PrepareArtifactHook",
    "QualityConfidence",
    "QualityResult",
    "ScanDiagnostic",
    "ScanResult",
    "SemanticProfile",
    "SkillFolderScanner",
    "CapabilityGraphUpdater",
    "SkillManifestParser",
    "SourceSnapshot",
    "SuggestionPriority",
    "SymphonyLLM",
    "SymphonyGraphEngine",
    "SymphonyRuntime",
    "SymphonyConfig",
    "TaskEvidence",
    "TaskOutcome",
    "TaskOutcomeLabel",
    "TraceEvidence",
    "capability_content_hash",
    "agent",
    "discovery",
    "flow",
    "normalize_name_key",
    "retrieval",
    "shared",
]


def __getattr__(name: str) -> ModuleType:
    if name in _LAZY_MODULES:
        module = import_module(f"{__name__}.{name}")
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
