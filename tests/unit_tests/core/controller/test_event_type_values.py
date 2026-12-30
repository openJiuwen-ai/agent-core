# coding: utf-8
"""EventType members expose their declared string values."""

import pytest

from openjiuwen.core.controller.schema.event import EventType


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        (EventType.INPUT, "input"),
        (EventType.TASK_INTERACTION, "task_interaction"),
        (EventType.TASK_COMPLETION, "task_completion"),
        (EventType.TASK_FAILED, "task_failed"),
        (EventType.FOLLOW_UP, "follow_up"),
    ],
)
def test_event_type_values_are_plain_strings(member, expected):
    assert isinstance(member.value, str)
    assert member.value == expected
    assert EventType(expected) is member
    assert member == expected
