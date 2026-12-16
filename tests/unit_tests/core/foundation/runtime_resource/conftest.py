# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pytest fixtures for runtime_resource unit tests."""

from tests.unit_tests.core.foundation.runtime_resource.fake_provider import (
    isolated_runtime_resource_registry,
)

__all__ = ["isolated_runtime_resource_registry"]
