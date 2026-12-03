# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load a PPT model config. Values may use ``${ENV}``."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig

_ENV_VAR_RE = re.compile(r"\$\{(\w+)}")


def load_ppt_model(model_config_ref: str) -> Model:
    """Load a plain model from YAML or JSON."""
    if not model_config_ref.strip():
        raise FileNotFoundError("model_config_ref is required")
    path = Path(model_config_ref).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"model config not found: {path}")
    raw = _read_config(path)
    client_data = raw.get("model_client_config")
    if not isinstance(client_data, dict):
        raise ValueError("model_client_config must be a mapping")
    request_data = raw.get("model_request_config")
    if request_data is not None and not isinstance(request_data, dict):
        raise ValueError("model_request_config must be a mapping")
    client = ModelClientConfig.model_validate(_expand_env(client_data))
    request = ModelRequestConfig.model_validate(_expand_env(request_data)) if request_data else None
    return Model(model_client_config=client, model_config=request)


def _read_config(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"model config must be a mapping: {path}")
    return data


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(lambda match: os.environ.get(match.group(1), ""), value)
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    return value


__all__ = ["load_ppt_model"]
