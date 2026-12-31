"""按标签删除资源失败时，结果必须如实报错。

回归用例对应 .agents/agent-docs/bugfix/resource-management/B_20261231_1453_remove-by-tag-swallows-errors.md。
"""

from unittest.mock import patch

from openjiuwen.core.foundation.prompt import PromptTemplate
from openjiuwen.core.runner.resources_manager.resource_manager import ResourceMgr
from openjiuwen.core.workflow import WorkflowCard


def _add_prompt(rm: ResourceMgr, prompt_id: str) -> None:
    assert rm.add_prompt(prompt_id, PromptTemplate(content="hi"), tag="t").is_ok()


def test_remove_by_tag_reports_error_when_delete_fails():
    """按标签删除时底层失败，调用方必须拿到 Error 与原始异常。"""
    rm = ResourceMgr()
    _add_prompt(rm, "p-by-tag")

    with patch.object(ResourceMgr, "_dispatch_remove", side_effect=RuntimeError("boom")):
        results = rm.remove_prompt(tag="t")

    assert len(results) == 1
    assert results[0].is_err()
    assert isinstance(results[0].msg(), RuntimeError)


def test_remove_by_id_reports_error_when_delete_fails():
    """按 ID 删除的既有行为不变。"""
    rm = ResourceMgr()
    _add_prompt(rm, "p-by-id")

    with patch.object(ResourceMgr, "_dispatch_remove", side_effect=RuntimeError("boom")):
        result = rm.remove_prompt("p-by-id")

    assert result.is_err()
    assert isinstance(result.msg(), RuntimeError)
    # 按 ID 删除失败后资源不再可解析（既有语义，test_remote_agent 依赖它）
    assert rm._id_to_card.get("p-by-id") is None


def test_remove_by_tag_keeps_card_when_delete_fails():
    """删除失败时保留 card 与标签，按标签重试仍能找到该资源。"""
    rm = ResourceMgr()
    assert rm.add_workflow(WorkflowCard(id="w-retry"), lambda card: None, tag="t").is_ok()

    with patch.object(ResourceMgr, "_dispatch_remove", side_effect=RuntimeError("boom")):
        results = rm.remove_workflow(tag="t")

    assert results[0].is_err()
    assert rm._id_to_card.get("w-retry") is not None

    retried = rm.remove_workflow(tag="t")
    assert len(retried) == 1
    assert retried[0].is_ok()
    assert rm._id_to_card.get("w-retry") is None
