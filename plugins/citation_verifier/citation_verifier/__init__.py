# -*- coding: utf-8 -*-
"""CitationVerifierPlugin —— 通用引用真实性核验插件。

将「结论必须回引真实来源」的校验能力从具体业务语料中解耦，
可嵌入合规审查、RAG 问答、研报生成、多智能体协作等任意需要
反幻觉与可溯源保障的场景。
"""

from .core import CitationVerifierPlugin, DEFAULT_ID_FIELDS

__version__ = "1.0.0"
__all__ = ["CitationVerifierPlugin", "DEFAULT_ID_FIELDS", "__version__"]
