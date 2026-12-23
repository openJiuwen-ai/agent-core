# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Autonomous review-request body: seat split, truncation, missing file."""

from unittest.mock import patch

from openjiuwen.agent_teams.prompts.messages import USER_REQUEST_INLINE_CHARS
from openjiuwen.agent_teams.prompts.verifier_recipe import CONTRACT_VERIFIER_MEMBER_NAME
from openjiuwen.agent_teams.review_delivery import build_review_request_body
from openjiuwen.agent_teams.user_request import write_user_request


def test_standing_seat_omits_contract_text(tmp_path):
    write_user_request(tmp_path, "请输出面积平方米。")
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="t1",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
    )
    assert "待验证" in body
    assert "可机测条件" in body
    assert "请输出面积平方米" in body
    assert "交付路径硬规则" not in body
    assert "review_round=1" in body
    assert str(tmp_path.resolve()) in body or str(tmp_path) in body


def test_other_reviewer_includes_contract_and_scope(tmp_path):
    write_user_request(tmp_path, "请输出面积平方米。")
    body = build_review_request_body(
        member_name="check-weights",
        task_id="t2",
        author="dev-1",
        review_round=2,
        workspace_path=str(tmp_path),
        language="cn",
    )
    assert "仅 task_id=t2" in body
    assert "可机测条件" in body
    assert "不替换你的角色人设" in body
    assert "只做交付契约验收" in body
    assert "你是常驻契约验收员" not in body
    assert "contract-verifier" not in body
    assert "常驻" not in body
    assert "契约路径" not in body
    assert "site-packages" not in body
    assert "交付路径硬规则" in body
    assert "请输出面积平方米" in body
    assert body.index("不替换你的角色人设") < body.index("交付路径硬规则")


def test_review_body_omits_front_matter(tmp_path):
    write_user_request(tmp_path, "输出对杭州美食进行简单快速的调研")
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="t-food",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
    )
    assert "输出对杭州美食进行简单快速的调研" in body
    assert "source: pending_user_query" not in body
    assert "acceptance-baseline" not in body


def test_missing_user_request_when_version_control_off_does_not_fail(tmp_path):
    body = build_review_request_body(
        member_name="check-weights",
        task_id="t3b",
        author="dev-1",
        review_round=0,
        workspace_path=str(tmp_path),
        language="cn",
        version_control=False,
    )
    assert "基准未同步，不要据此 fail" in body
    assert "仍没有正文则 verify_task(decision='fail')" not in body


def test_missing_user_request_is_named(tmp_path):
    body = build_review_request_body(
        member_name="check-weights",
        task_id="t3",
        author="dev-1",
        review_round=0,
        workspace_path=str(tmp_path),
        language="cn",
    )
    assert "本轮没有读到 USER_REQUEST.md" in body
    assert "USER_REQUEST.md" in body


def test_long_user_request_is_truncated_but_path_stays(tmp_path):
    write_user_request(tmp_path, "甲" * (USER_REQUEST_INLINE_CHARS + 50))
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="t4",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
    )
    assert "已截断" in body
    assert "Follow-up" in body
    assert "read_file" in body
    assert f"{tmp_path}".replace("\\", "/") in body.replace("\\", "/") or str(tmp_path) in body


def test_long_contract_is_truncated_from_the_end(tmp_path):
    write_user_request(tmp_path, "短需求")
    long_rules = "头" + ("条" * (USER_REQUEST_INLINE_CHARS + 20))
    with patch(
        "openjiuwen.agent_teams.review_delivery.temp_verifier_prompt",
        return_value=long_rules,
    ):
        body = build_review_request_body(
            member_name="check-weights",
            task_id="t5",
            author="dev-1",
            review_round=1,
            workspace_path=str(tmp_path),
            language="cn",
        )
    assert "已截断，请按契约路径 read_file。" in body
    assert "头" in body
    assert "temp_verifier.md" in body
    assert long_rules not in body


def test_empty_spec_path_tells_standing_seat_to_fail(tmp_path):
    write_user_request(tmp_path, "请写 spec-empty.md，全文只有一行 SPEC-EMPTY。")
    empty = tmp_path / "empty-spec.md"
    empty.write_text("", encoding="utf-8")
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="write-spec-empty",
        author="file-writer",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
        task_content=f"交付一行 SPEC-EMPTY。\n\n【验收规格路径】\n{empty}\n",
    )
    assert "验收规格路径（本轮送审时读取）" in body
    assert "内容为空" in body
    assert "规格不可用" in body
    assert "decision='fail'" in body
    assert "交付路径硬规则" not in body


def test_readable_spec_path_asks_for_read_file(tmp_path):
    write_user_request(tmp_path, "按规格写一行。")
    spec = tmp_path / "rule.md"
    spec.write_text("必须包含 CITY\n", encoding="utf-8")
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="t-rule",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
        task_content="【验收规格路径】\n- rule.md\n",
    )
    assert "有正文，验收前用 read_file 精读" in body
    assert "规格不可用" not in body
    assert str(spec.resolve()) in body or "rule.md" in body


def test_missing_spec_section_adds_no_spec_block(tmp_path):
    write_user_request(tmp_path, "只写一行。")
    body = build_review_request_body(
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        task_id="t-plain",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="cn",
        task_content="全文只有一行 ONLY-LINE。",
    )
    assert "验收规格路径（本轮送审时读取）" not in body


def test_english_unreadable_spec_path(tmp_path):
    write_user_request(tmp_path, "Write one line.")
    body = build_review_request_body(
        member_name="check-weights",
        task_id="t-en",
        author="dev-1",
        review_round=1,
        workspace_path=str(tmp_path),
        language="en",
        task_content="Acceptance-spec paths\n- missing-rule.md\n",
    )
    assert "Acceptance-spec paths (read at review send time)" in body
    assert "unreadable" in body
    assert "spec unavailable" in body
    assert "do not replace your role persona" in body
    assert "You are the standing contract verifier" not in body
    assert "contract-verifier" not in body
    assert "Contract path" not in body
