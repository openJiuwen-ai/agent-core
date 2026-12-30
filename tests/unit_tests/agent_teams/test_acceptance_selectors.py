"""Check declarative rule compatibility before locking the acceptance plan."""
import json
import pytest
from openjiuwen.agent_teams.delivery.acceptance import parse_plan


@pytest.mark.parametrize("op,path,selector", [
    ("number", "data.csv", ""), ("unique", "data.CSV", "id"),
    ("sorted", "data.csv", "day"), ("present", "data.csv", "key"),
    ("columns", "data.json", "key"), ("columns", "data.csv", "a,,b"),
    ("present", "data.json", "a//b"),
])
def test_invalid_selector_rejected_before_freeze(op, path, selector):
    with pytest.raises(ValueError):
        parse_plan(json.dumps({"checks": {"x": ["criterion", op, path, selector]}}))


def test_compatible_selectors():
    checks = {"cols": ["columns", "columns", "data.csv", "a,b"],
              "nested": ["value", "present", "data.json", "a/b"],
              "ids": ["ids", "unique", "data.json", "*/ids"],
              "scalar": ["scalar", "number", "n.txt", ""]}
    assert parse_plan(json.dumps({"checks": checks})) == checks
