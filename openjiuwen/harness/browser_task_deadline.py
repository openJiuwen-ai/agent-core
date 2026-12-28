# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Whole-query budgets shared by browser delegation and browser phase execution."""

from typing import Literal

from openjiuwen.core.foundation.tool.timeout import resolve_subagent_timeout

# The browser rail disables tools in this final window. A summary cannot verify an action.
BROWSER_SUMMARY_ONLY_S = 15.0

_COMPLEX_TOKENS = (
    "form", "filter", "sort", "compare", "book", "checkout", "register", "login",
    "purchase", "choose", "select", "fill", "submit", "switch", "cart", "basket",
    "buy", "order", "reserve", "pay",
    "订", "付款", "支付", "买", "下单", "表单", "筛选", "排序", "比较", "对比",
    "选择", "填写", "提交", "切换", "设置", "日期", "登录", "注册", "结账", "购物车", "加购",
)


def browser_task_type(task: str) -> Literal["simple", "complex"]:
    """Use the existing browser phase classifier for dispatch as well."""
    normalized = str(task or "").lower()
    return "complex" if any(token in normalized for token in _COMPLEX_TOKENS) else "simple"


def browser_task_budget_s(agent, task_type: str) -> float:
    """Select the tier once; an explicit whole-browser-task ceiling can only shorten it."""
    tier = "complex" if task_type == "complex" else "simple"
    default = 600.0 if tier == "complex" else 300.0
    budget = resolve_subagent_timeout(agent, "browser_agent", f"{tier}_task_timeout_s", default)
    return min(budget, resolve_subagent_timeout(agent, "browser_agent", "task_timeout_s", budget))
