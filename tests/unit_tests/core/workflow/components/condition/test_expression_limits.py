# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import MagicMock, Mock

import pytest

from openjiuwen.core.common.constants.constant import MAX_COLLECTION_SIZE
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session import BaseSession, CommitState
from openjiuwen.core.workflow.components.condition.expression import ExpressionCondition


def _make_session(values: dict) -> MagicMock:
    mock_session = MagicMock(spec=BaseSession)
    mock_state = Mock(spec=CommitState)
    mock_state.get_global.side_effect = values.get
    mock_session.state.return_value = mock_state
    return mock_session


class TestExpressionResourceLimits:
    @staticmethod
    def test_rejects_excessive_str_and_bytes_multiplication():
        over_limit = MAX_COLLECTION_SIZE + 1

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"'a' * {over_limit}").invoke({}, None)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"{over_limit} * 'a'").invoke({}, None)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"b'a' * {over_limit}").invoke({}, None)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        session = _make_session({"buf": bytearray(b"a")})
        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"${{buf}} * {over_limit}").invoke({}, session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        assert len(ExpressionCondition(f"'a' * {MAX_COLLECTION_SIZE}").invoke({}, None)) == MAX_COLLECTION_SIZE
        assert ExpressionCondition("'ab' * 3").invoke({}, None) == "ababab"
        assert ExpressionCondition("b'ab' * 2").invoke({}, None) == b"abab"
        assert ExpressionCondition("${buf} * 3").invoke({}, session) == bytearray(b"aaa")

    @staticmethod
    def test_rejects_excessive_left_shift():
        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition("1 << 1001").invoke({}, None)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        assert ExpressionCondition("1 << 1000").invoke({}, None) == (1 << 1000)
        assert ExpressionCondition("1 << 8").invoke({}, None) == 256
