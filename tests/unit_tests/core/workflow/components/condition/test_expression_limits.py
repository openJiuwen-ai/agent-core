# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.workflow.components.condition.expression import evaluate_expression


class TestExpressionResourceLimits:
    @staticmethod
    def test_rejects_excessive_str_and_bytes_multiplication():
        with pytest.raises(BaseError):
            evaluate_expression("'a' * 100000", {})
        with pytest.raises(BaseError):
            evaluate_expression("100000 * 'a'", {})
        assert evaluate_expression("'ab' * 3", {}) == "ababab"

    @staticmethod
    def test_rejects_excessive_left_shift():
        with pytest.raises(BaseError):
            evaluate_expression("1 << 10000", {})
        assert evaluate_expression("1 << 8", {}) == 256
