# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import MagicMock, Mock

import pytest

from openjiuwen.core.common.constants.constant import MAX_COLLECTION_SIZE
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session import BaseSession, CommitState
from openjiuwen.core.workflow.components.condition.expression import ExpressionCondition

_MAX_SHIFT_COUNT = 1000
_SAMPLE_SHIFT = 8
_SAMPLE_SHIFT_RESULT = 1 << _SAMPLE_SHIFT


def _make_session(values: dict) -> MagicMock:
    """Build a mock BaseSession whose global state resolves keys from values."""
    mock_session = MagicMock(spec=BaseSession)
    mock_state = Mock(spec=CommitState)
    mock_state.get_global.side_effect = values.get
    mock_session.state.return_value = mock_state
    return mock_session


class TestExpressionResourceLimits:
    """Unit tests for resource limits in ExpressionCondition binary operations."""

    @staticmethod
    def test_rejects_excessive_str_and_bytes_multiplication():
        """Reject str, bytes, and bytearray repetitions above MAX_COLLECTION_SIZE."""
        over_limit = MAX_COLLECTION_SIZE + 1
        empty_session = _make_session({})

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"'a' * {over_limit}").invoke({}, empty_session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"{over_limit} * 'a'").invoke({}, empty_session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"b'a' * {over_limit}").invoke({}, empty_session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        session = _make_session({"buf": bytearray(b"a")})
        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"${{buf}} * {over_limit}").invoke({}, session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        assert len(ExpressionCondition(f"'a' * {MAX_COLLECTION_SIZE}").invoke({}, empty_session)) == MAX_COLLECTION_SIZE
        assert ExpressionCondition("'ab' * 3").invoke({}, empty_session) == "ababab"
        assert ExpressionCondition("b'ab' * 2").invoke({}, empty_session) == b"abab"
        assert ExpressionCondition("${buf} * 3").invoke({}, session) == bytearray(b"aaa")

    @staticmethod
    def test_rejects_excessive_left_shift():
        """Reject left-shift counts exceeding _MAX_SHIFT_COUNT while allowing valid shifts."""
        empty_session = _make_session({})
        over_shift = _MAX_SHIFT_COUNT + 1

        with pytest.raises(BaseError) as exc_info:
            ExpressionCondition(f"1 << {over_shift}").invoke({}, empty_session)
        assert exc_info.value.code == StatusCode.EXPRESSION_EVAL_ERROR.code

        assert ExpressionCondition(f"1 << {_MAX_SHIFT_COUNT}").invoke({}, empty_session) == (1 << _MAX_SHIFT_COUNT)
        assert ExpressionCondition(f"1 << {_SAMPLE_SHIFT}").invoke({}, empty_session) == _SAMPLE_SHIFT_RESULT
