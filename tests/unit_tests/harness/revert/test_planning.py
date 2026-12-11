# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Which operations a revert takes along: same objects, paths below each other, packages in an environment."""
from __future__ import annotations

from openjiuwen.harness.revert.models import Change, ChangeKind, OperationRecord, OpStatus
from openjiuwen.harness.revert.planning import closure, listed, related


def _op(op_id: int, *changes: tuple[ChangeKind, str], reverted_by: int | None = None) -> OperationRecord:
    return OperationRecord(
        session_id="s1", op_id=op_id, round=1, tool_name="bash", status=OpStatus.SUCCEEDED, reverted_by=reverted_by,
        changes=[Change(kind=kind, key=key, before=None, after=None) for kind, key in changes],
    )


def test_a_path_is_the_same_object_as_anything_below_it():
    assert related((ChangeKind.PATH, "out"), (ChangeKind.PATH, "out/deep/f.txt"))
    assert not related((ChangeKind.PATH, "out"), (ChangeKind.PATH, "outer.txt")), "a name prefix is not a parent"
    assert related((ChangeKind.EXTERNAL, "/home/u/.config"), (ChangeKind.EXTERNAL, "/home/u/.config/app.toml"))


def test_an_environment_is_the_same_object_as_its_packages():
    assert related((ChangeKind.ENVIRONMENT, ".venv"), (ChangeKind.PACKAGE, ".venv::requests"))
    assert not related((ChangeKind.ENVIRONMENT, ".venv"), (ChangeKind.PACKAGE, "web/node_modules::react"))
    assert not related((ChangeKind.PACKAGE, ".venv::requests"), (ChangeKind.GLOBAL, "pip::requests"))


def test_a_directory_is_the_same_object_as_an_environment_or_package_inside_it():
    assert related((ChangeKind.PATH, "app"), (ChangeKind.ENVIRONMENT, "app/.venv"))
    assert related((ChangeKind.PACKAGE, "app/.venv::requests"), (ChangeKind.PATH, "app"))
    assert not related((ChangeKind.PATH, "app/main.py"), (ChangeKind.ENVIRONMENT, "app/.venv"))
    assert not related((ChangeKind.PATH, "ap"), (ChangeKind.PACKAGE, "app/.venv::requests"))


def test_closure_follows_shared_objects_through_later_operations_only():
    records = [
        _op(1, (ChangeKind.PATH, "a.txt")),
        _op(2, (ChangeKind.PATH, "a.txt"), (ChangeKind.PATH, "b.txt")),
        _op(3, (ChangeKind.PATH, "b.txt")),
        _op(4, (ChangeKind.PATH, "c.txt")),
        _op(5, (ChangeKind.PATH, "a.txt"), reverted_by=6),
    ]
    assert [r.op_id for r in closure(records, {1})] == [3, 2, 1], "through b.txt, newest first, not the reverted #5"
    assert [r.op_id for r in closure(records, {2})] == [3, 2], "never an earlier operation"
    assert [r.op_id for r in closure(records, {4})] == [4]


def test_an_operation_that_changed_nothing_is_not_listed():
    assert not listed(_op(1))
    assert listed(_op(2, (ChangeKind.PATH, "a.txt")))


def test_a_call_without_an_outcome_is_listed_though_nothing_was_recorded():
    running_or_interrupted = _op(1).model_copy(update={"status": OpStatus.INTENDED})
    assert listed(running_or_interrupted), "what it changed is unknown, not nothing"
