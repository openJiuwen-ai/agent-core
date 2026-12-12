"""Unit tests for the training harness helpers that do not need a GPU.

`real_training_harness` orchestrates real processes, but its scoring helpers are
pure functions. A malformed reply used to abort the whole run; these cases pin
the current contract: an unparseable reply is a wrong answer (reward 0), not a
broken test.
"""

from __future__ import annotations

import pytest

from .real_training_harness import _hard_reward, _reply_matches


@pytest.mark.parametrize(
    ("output", "expected_passed"),
    [
        ("D09", True),
        ("3337 in hexadecimal is D09.", True),
        ("0xD09", True),
        # No hex token at all: the shape check fails, but it is still scoreable.
        ("2A1H", False),
        ("I cannot convert that", False),
        ("", False),
    ],
)
def test_reply_shape_check(output: str, expected_passed: bool) -> None:
    assert _reply_matches(output, "3337=D09") is expected_passed


@pytest.mark.parametrize(
    ("output", "expected_reward"),
    [
        ("D09", 1.0),
        ("3337 in hexadecimal is D09.", 1.0),
        ("0xD09", 1.0),
        # Wrong but well-formed.
        ("3A3D", 0.0),
        # Wrong and unparseable: scored 0 rather than raising, so one bad sample
        # does not abort the run.
        ("2A1H", 0.0),
        ("I cannot convert that", 0.0),
        ("", 0.0),
    ],
)
def test_malformed_reply_is_scored_zero_not_raised(output: str, expected_reward: float) -> None:
    assert _hard_reward("3337=D09", output) == expected_reward
