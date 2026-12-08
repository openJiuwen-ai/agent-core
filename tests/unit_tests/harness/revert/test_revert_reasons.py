# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reasons an operation cannot be reverted read in the person's language; records keep the English text."""
from __future__ import annotations

from string import Formatter

import pytest

from openjiuwen.harness.revert import planning, reasons
from openjiuwen.harness.revert.effects import DeclarationTable, outward_reason
from openjiuwen.harness.revert.models import OperationRecord, OpStatus, PathBackup
from openjiuwen.harness.revert.reasons import reason_text


def _fields(template: str) -> dict[str, str]:
    return {field: f"<{field}>" for _, field, _, _ in Formatter().parse(template) if field}


@pytest.mark.parametrize("english", list(reasons._ZH))
def test_every_known_reason_reads_in_chinese_and_stays_english_otherwise(english):
    fields = _fields(english)
    given = english.format(**fields)
    assert reason_text(given, cn=True) == reasons._ZH[english].format(**fields)
    assert reason_text(given, cn=False) == given


def test_a_reason_inside_a_reason_is_translated_and_values_stay_as_they_are():
    unread = reasons.NOT_BACKED_UP.format(path="/data/big.bin", error=reasons.TOO_LARGE.format(size=1 << 30))
    assert reason_text(unread, cn=True) == "未备份 /data/big.bin（超过 1073741824 字节）"
    outward = reasons.DECLARED_NONE.format(reason=outward_reason("git push origin main"))
    assert reason_text(outward, cn=True) == "声明为无外部效果，但git push 已发布提交"
    assert reason_text("brew: jq 1.6 -> 1.7", cn=True) == "brew: jq 1.6 -> 1.7", "an unknown reason is shown as given"


def test_the_reasons_given_by_planning_and_declarations_are_the_ones_translated():
    record = OperationRecord(session_id="s", op_id=1, round=1, tool_name="bash", status=OpStatus.SUCCEEDED,
                             external_backups=[PathBackup(path="/out/b.txt", error="larger than 32 bytes")])
    [reason] = planning.blockers(record)
    assert reason_text(reason, cn=True) == "未备份 /out/b.txt（超过 32 字节）"
    declared = DeclarationTable({}, frozenset()).for_call("cron", {"action": "remove"}, None)
    assert reason_text(declared.detail, cn=True) == "已删除的定时任务无法恢复"
