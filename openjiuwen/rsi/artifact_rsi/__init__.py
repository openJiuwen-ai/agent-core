"""Public contracts for program and paper artifact optimization providers."""

from importlib import import_module

from openjiuwen.rsi.artifact_rsi.provider import ArtifactProvider
from openjiuwen.rsi.artifact_rsi.request import (
    build_request,
    validate_artifact_task_request,
)

__all__ = [
    "ArtifactProvider",
    "PaperArtifactProvider",
    "ProgramArtifactProvider",
    "build_request",
    "validate_artifact_task_request",
]


def __getattr__(name: str):
    providers = {
        "PaperArtifactProvider": "paper_opt.provider",
        "ProgramArtifactProvider": "program_opt.provider",
    }
    if name in providers:
        return getattr(import_module(f"{__name__}.{providers[name]}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
