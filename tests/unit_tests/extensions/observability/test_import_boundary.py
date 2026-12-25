# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Import boundary contracts for shared observability primitives."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_trajectory_processor_import_without_otlp_exporter() -> None:
    """Base installations use trajectory attributes even when no spans are exported."""
    project_root = Path(__file__).resolve().parents[4]
    script = """
import sys
sys.modules["opentelemetry.exporter"] = None
from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.extensions.observability.otlp_codec import ADDRESSED_ATTRIBUTE_KEYS
assert "gen_ai.input.messages" in ADDRESSED_ATTRIBUTE_KEYS
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


def test_harness_factory_import_without_otlp_exporter() -> None:
    """The documented ``pip install openjiuwen`` entry point needs no OTLP exporter."""
    project_root = Path(__file__).resolve().parents[4]
    script = """
import sys
sys.modules["opentelemetry.exporter"] = None
from openjiuwen.harness.factory import create_deep_agent

assert callable(create_deep_agent)
assert not [name for name in sys.modules if name.startswith("opentelemetry.exporter.")]
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


def test_observability_package_imports_without_otlp_exporter() -> None:
    """No observability module needs the exporter until a span or record is exported."""
    project_root = Path(__file__).resolve().parents[4]
    script = """
import importlib
import pkgutil
import sys

sys.modules["opentelemetry.exporter"] = None
package = importlib.import_module("openjiuwen.extensions.observability")
names = [name for _, name, _ in pkgutil.walk_packages(package.__path__, package.__name__ + ".")]
assert "openjiuwen.extensions.observability.otlp_codec" in names
assert "openjiuwen.extensions.observability.exporters.langfuse" in names
for name in names:
    importlib.import_module(name)
assert not [name for name in sys.modules if name.startswith("opentelemetry.exporter.")]
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


def test_telemetry_logs_import_without_deprecated_log_export_result() -> None:
    """opentelemetry-sdk 1.46 removed the deprecated ``LogExportResult`` alias."""
    project_root = Path(__file__).resolve().parents[4]
    script = """
import sys
import opentelemetry.sdk._logs.export

sys.modules["opentelemetry.sdk._logs.export"].__dict__.pop("LogExportResult", None)
from openjiuwen.extensions.observability.setup import init_observability
from openjiuwen.extensions.observability.telemetry_logs import TelemetryLogFileExporter

assert callable(init_observability)
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


def test_semconv_import_does_not_load_agent_teams() -> None:
    project_root = Path(__file__).resolve().parents[4]
    script = """
import sys
from openjiuwen.extensions.observability import semconv
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.setup import init_observability, shutdown_observability
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

assert semconv.GEN_AI_OPERATION_NAME == "gen_ai.operation.name"
init_observability(ObservabilityConfig(enabled=True, sample_rate=1.0), span_exporter_override=InMemorySpanExporter())
assert not [name for name in sys.modules if name.startswith("openjiuwen.agent_teams")]
shutdown_observability()
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
