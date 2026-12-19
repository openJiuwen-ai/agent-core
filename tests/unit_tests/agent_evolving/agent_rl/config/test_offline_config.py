# -*- coding: utf-8 -*-
"""Unit tests for the trainer-device default in the RL config overlay.

The detector exists so a CUDA host does not inherit the Ascend default: verl
0.7 turns ``trainer.device`` straight into a Ray resource name, so ``"npu"`` on
a CUDA cluster leaves the placement group pending forever.
"""

import sys
import types

import pytest

from openjiuwen.agent_evolving.agent_rl.config.offline_config import (
    _detect_accelerator,
    detect_trainer_device,
)


@pytest.fixture(autouse=True)
def clear_accelerator_cache():
    """The probe is lru_cached; a warm entry would leak across tests."""
    _detect_accelerator.cache_clear()
    yield
    _detect_accelerator.cache_clear()


@pytest.fixture
def fake_torch(monkeypatch):
    """Install a torch stub with a controllable ``npu.is_available()``."""

    def _install(npu_available: bool | None):
        module = types.ModuleType("torch")
        if npu_available is not None:
            module.npu = types.SimpleNamespace(is_available=lambda: npu_available)
        monkeypatch.setitem(sys.modules, "torch", module)
        return module

    return _install


def test_trainer_device_env_override_wins(monkeypatch, fake_torch) -> None:
    fake_torch(npu_available=True)
    monkeypatch.setenv("VERL_DEVICE", "cuda")

    assert detect_trainer_device() == "cuda"


def test_trainer_device_keeps_npu_on_ascend(monkeypatch, fake_torch) -> None:
    monkeypatch.delenv("VERL_DEVICE", raising=False)
    fake_torch(npu_available=True)

    assert detect_trainer_device() == "npu"


def test_trainer_device_falls_back_to_cuda_without_torch_npu(monkeypatch, fake_torch) -> None:
    """CUDA-only torch builds have no ``torch.npu`` attribute at all."""
    monkeypatch.delenv("VERL_DEVICE", raising=False)
    fake_torch(npu_available=None)

    assert detect_trainer_device() == "cuda"


def test_trainer_device_imports_torch_npu_before_probing(
    monkeypatch, tmp_path, fake_torch
) -> None:
    """Importing ``torch_npu`` is what installs ``torch.npu`` on Ascend."""
    monkeypatch.delenv("VERL_DEVICE", raising=False)
    fake_torch(npu_available=None)
    (tmp_path / "torch_npu.py").write_text(
        "import torch\n"
        "class _Npu:\n"
        "    @staticmethod\n"
        "    def is_available():\n"
        "        return True\n"
        "torch.npu = _Npu()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "torch_npu", raising=False)
    try:
        assert detect_trainer_device() == "npu"
    finally:
        sys.modules.pop("torch_npu", None)
