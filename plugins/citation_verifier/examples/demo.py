# -*- coding: utf-8 -*-
"""引用核验插件示例：同一插件在两个完全不同领域的使用。

运行：
    python examples/demo.py
"""

import os
import sys


import logging

logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
logger = logging.getLogger(__name__)


def _log(*args):
    """通过 logging 输出与 CLI 等价的文本，保持脚本输出契约不变。"""
    logger.info(" ".join(str(arg) for arg in args))
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from citation_verifier import CitationVerifierPlugin


def scenario_spec():
    """场景一：工程标准合规审查（默认 id_fields = code + article）。"""
    corpus = [
        {"code": "JTG D60", "article": "3.1.2", "clause": "特大桥设计洪水频率 1/300"},
        {"code": "JTG B01", "article": "4.0.1", "clause": "公路等级划分"},
        {"code": "JTG H10", "article": "2.3.1", "clause": "检查频率要求"},
    ]
    plugin = CitationVerifierPlugin(corpus, aliases={"JTG D60 3.1.2": ["D60-3.1.2"]})
    claims = [
        {"item": "设计洪水频率", "citation": "JTG D60 3.1.2"},
        {"item": "别名简写", "citation": "D60-3.1.2"},
        {"item": "反向注入的假编号", "citation": "JTG D60 9.9.9"},
        {"item": "缺少引用", "citation": ""},
    ]
    report = plugin.verify_batch(claims)
    _log("=== 场景一：工程标准合规审查 ===")
    _log("统计:", {k: v for k, v in report.items() if k != "results"})
    for r in report["results"]:
        _log(" ", r.get("item"), "->", r["status"], "|", r["reason"], "| 建议:", r["suggestion"])
    _log("文本抽取核验:", plugin.lint("依据 [JTG D60 3.1.2] 及 [JTG D60 8.8.8] 判定")["found"])
    _log("判定解释:", plugin.explain("JTG D60 9.9.9")["steps"])
    if report["valid"] != 2 or report["invalid"] != 2:
        raise RuntimeError("场景一核验结果不符合预期")


def scenario_medical():
    """场景二：医疗指南问答（自定义 id_fields，零代码改动迁移）。"""
    corpus = [
        {"guideline_id": "CDS-2024", "clause_num": "5.2", "content": "空腹血糖控制目标"},
        {"guideline_id": "CHN-2024", "clause_num": "3.1", "content": "血压分级标准"},
    ]
    plugin = CitationVerifierPlugin(corpus, id_fields=("guideline_id", "clause_num"))
    report = plugin.verify_batch([
        {"conclusion": "空腹血糖目标", "citation": "CDS-2024 5.2"},
        {"conclusion": "虚构指南", "citation": "CDS-2024 99.9"},
    ])
    _log("\n=== 场景二：医疗指南问答（自定义索引字段）===")
    _log("统计:", plugin.get_stats())
    _log("通过率:", report["pass_rate"])
    for r in report["results"]:
        _log(" ", r.get("conclusion"), "->", r["status"], "| 建议:", r["suggestion"])
    if report["valid"] != 1 or report["invalid"] != 1:
        raise RuntimeError("场景二核验结果不符合预期")


if __name__ == "__main__":
    scenario_spec()
    scenario_medical()
    _log("\n两个领域示例均通过。")
