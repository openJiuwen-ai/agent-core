# -*- coding: utf-8 -*-
"""CitationVerifierPlugin —— 跨领域通用「引用真实性核验」插件核心实现。

设计来源：从 openJiuwen 智能体创新大赛参赛作品「规审蜂群 SpecSwarm」的
``verify_citation`` 工具抽象泛化而来，去除公路规范领域耦合，形成可独立
安装、跨领域复用的通用 Agent 插件。

典型用途：
    * 合规审查 / 标准规范核查：结论必须回引真实条文编号；
    * 医疗 / 法律 / 研报问答：回答必须可溯源到知识库条目；
    * RAG / 多智能体系统：作为输出前的「反幻觉校验门」，拦截编造引用。

零第三方依赖，仅使用 Python 标准库（Python 3.8+）。
"""

from __future__ import annotations

import csv
import difflib
import json
import os
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


DEFAULT_ID_FIELDS: Tuple[str, ...] = ("code", "article")
CITATION_KEYS: Tuple[str, ...] = ("citation", "source", "ref", "reference", "cite")
DEFAULT_LINT_PATTERNS: Tuple[str, ...] = (
    r"\[([A-Za-z0-9\u4e00-\u9fff\-\./\s]{2,60})\]",           # [JTG D60 3.1.2]
    r"《([^》]{2,40})》\s*第\s*([0-9一二三四五六七八九十\.]+)\s*条",  # 《规范》第3.1.2条
)


def _normalize(text: Any) -> str:
    """归一化引用标识：去首尾空白、统一空白，便于稳定匹配（保留原始大小写）。"""
    if text is None:
        return ""
    s = str(text).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _fold(text: Any) -> str:
    """大小写无关的比较键：用于索引与别名的稳定匹配。"""
    return _normalize(text).lower()


def _compose_id(item: Mapping[str, Any], id_fields: Sequence[str], sep: str = " ") -> str:
    """按字段序列拼接引用标识，自动跳过缺失字段。"""
    parts = [_normalize(item.get(k)) for k in id_fields]
    return sep.join(p for p in parts if p)


class CitationVerifierPlugin:
    """通用引用核验插件。

    Args:
        sources: 语料来源，可为：
            - ``list[dict]``：已解析的结构化条目；
            - ``str``：``.json`` / ``.jsonl`` / ``.csv`` 文件路径；
            - ``None``：仅初始化空索引，随后调用 :meth:`load_corpus`。
        id_fields: 组成规范引用 ID 的字段名序列，默认 ``("code", "article")``。
            例如医疗指南可用 ``("guideline_id", "clause_num")``。
        aliases: 可选别名映射 ``{规范ID: [别名1, 别名2]}``，用于兼容简写。
        strict: 严格模式。``True`` 时「无引用 / 未命中」均判为 ``invalid``；
            ``False`` 时「未命中」判为 ``unverified``（默认 ``True``）。
        sep: 多字段拼接分隔符，默认单个空格。

    Example:
        >>> corpus = [{"code": "JTG D60", "article": "3.1.2", "clause": "..."}]
        >>> plugin = CitationVerifierPlugin(corpus)
        >>> plugin.verify({"conclusion": "洪水频率", "citation": "JTG D60 3.1.2"})["valid"]
        True
        >>> plugin.verify({"conclusion": "编造", "citation": "JTG D60 9.9.9"})["valid"]
        False
    """

    name = "citation-verifier"
    version = "1.0.0"
    description = "跨领域通用引用真实性核验插件：抑制幻觉引用，保障结论可溯源"

    def __init__(
        self,
        sources: Optional[Any] = None,
        id_fields: Sequence[str] = DEFAULT_ID_FIELDS,
        aliases: Optional[Mapping[str, Sequence[str]]] = None,
        strict: bool = True,
        sep: str = " ",
    ) -> None:
        self.id_fields: Tuple[str, ...] = tuple(id_fields) or DEFAULT_ID_FIELDS
        self.strict = strict
        self.sep = sep
        self._index: Dict[str, Dict[str, Any]] = {}
        self._alias_to_id: Dict[str, str] = {}
        self._load_count = 0

        if aliases:
            for canonical, alt_list in aliases.items():
                canon = _normalize(canonical)
                for alt in alt_list:
                    self._alias_to_id[_fold(alt)] = canon

        if sources is not None:
            self.load_corpus(sources)

    # ------------------------------------------------------------------
    # 语料加载与索引
    # ------------------------------------------------------------------

    def load_corpus(
        self,
        sources: Any,
        id_fields: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """加载语料并建立引用索引，可多次调用以增量扩充。

        Returns:
            ``{"added": 新增条数, "total": 索引总条数, "id_fields": [...]}``
        """
        if id_fields is not None:
            self.id_fields = tuple(id_fields) or DEFAULT_ID_FIELDS

        items = self._read_sources(sources)
        before = len(self._index)
        for item in items:
            if not isinstance(item, Mapping):
                continue
            cid = _compose_id(item, self.id_fields, self.sep)
            if cid:
                self._index[cid] = dict(item)
        self._load_count += 1
        return {
            "added": len(self._index) - before,
            "total": len(self._index),
            "id_fields": list(self.id_fields),
        }

    @staticmethod
    def _read_sources(sources: Any) -> List[Mapping[str, Any]]:
        if isinstance(sources, (str, os.PathLike)):
            path = os.fspath(sources)
            ext = os.path.splitext(path)[1].lower()
            with open(path, "r", encoding="utf-8") as fh:
                if ext == ".jsonl":
                    return [json.loads(line) for line in fh if line.strip()]
                if ext == ".csv":
                    return list(csv.DictReader(fh))
                data = json.load(fh)
                return data if isinstance(data, list) else data.get("corpus", [])
        if isinstance(sources, Mapping):
            return [sources] if "corpus" not in sources else list(sources["corpus"])
        if isinstance(sources, Iterable):
            return [x for x in sources if isinstance(x, Mapping)]
        raise TypeError(f"不支持的语料来源类型: {type(sources).__name__}")

    def _resolve(self, citation: Any) -> Tuple[str, Optional[str]]:
        """把原始引用解析为 (规范化ID, 命中的索引原始ID或None)。

        索引与别名均按大小写无关键匹配；命中别名时返回语料索引中的原始 ID，
        避免 canonical 大小写差异导致「别名指向存在但查不到」。
        """
        raw = _normalize(citation)
        if not raw:
            return "", None
        if raw in self._index:
            return raw, raw
        low = _fold(raw)
        for cid in self._index:
            if _fold(cid) == low:
                return raw, cid
        if low in self._alias_to_id:
            canon = self._alias_to_id[low]
            for cid in self._index:
                if _fold(cid) == _fold(canon):
                    return raw, cid
        return raw, None

    # ------------------------------------------------------------------
    # 核心核验接口
    # ------------------------------------------------------------------

    def verify(self, claim: Any) -> Dict[str, Any]:
        """核验单条结论的引用真实性。

        Args:
            claim: 支持三种形式：
                - ``dict``：从 ``citation/source/ref/reference/cite`` 中取引用字段；
                - ``(结论文本, 引用标识)`` 二元组；
                - ``str``：直接作为引用标识。

        Returns:
            ``{valid, status, citation, matched, reason, suggestion, plugin}``
            其中 ``status`` 为 ``valid`` / ``invalid`` / ``unverified``。
        """
        citation = self._extract_citation(claim)
        raw, matched = self._resolve(citation)
        if not raw:
            return self._result(False, "invalid", "", None, "结论缺少引用标识", "补充可核验的来源编号", claim)
        if matched:
            return self._result(True, "valid", raw, matched, "引用在语料库中真实存在", "", claim)

        suggestion = self._suggest(raw)
        status = "invalid" if self.strict else "unverified"
        reason = "引用编号在语料库中不存在（疑似幻觉或旧版编号）"
        return self._result(False, status, raw, None, reason, suggestion, claim)

    def verify_batch(self, claims: Iterable[Any]) -> Dict[str, Any]:
        """批量核验，返回汇总统计与逐条结果。"""
        results = [self.verify(c) for c in claims]
        total = len(results)
        valid = sum(1 for r in results if r["valid"])
        invalid = sum(1 for r in results if r["status"] == "invalid")
        unverified = sum(1 for r in results if r["status"] == "unverified")
        return {
            "plugin": self.name,
            "total": total,
            "valid": valid,
            "invalid": invalid,
            "unverified": unverified,
            "pass_rate": round(valid / total, 4) if total else 1.0,
            "results": results,
        }

    def lint(self, text: str, patterns: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """从自由文本中抽取引用标记并逐条核验。

        默认识别 ``[规范编号 条款号]`` 与 ``《规范名》第X条`` 两类常见写法。
        """
        if not text:
            return {"found": 0, "valid": 0, "invalid": 0, "items": []}
        pats = [re.compile(p) for p in (patterns or DEFAULT_LINT_PATTERNS)]
        found: List[str] = []
        for pat in pats:
            for m in pat.finditer(text):
                cand = " ".join(g for g in m.groups() if g).strip()
                if cand:
                    found.append(cand)
        # 去重保序
        seen = set()
        unique = []
        for c in found:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        items = [self.verify(c) for c in unique]
        return {
            "found": len(items),
            "valid": sum(1 for i in items if i["valid"]),
            "invalid": sum(1 for i in items if not i["valid"]),
            "items": items,
        }

    def get_stats(self) -> Dict[str, Any]:
        """返回插件与语料索引统计信息。"""
        return {
            "plugin": self.name,
            "version": self.version,
            "corpus_size": len(self._index),
            "alias_count": len(self._alias_to_id),
            "id_fields": list(self.id_fields),
            "load_calls": self._load_count,
            "strict": self.strict,
        }

    def explain(self, citation: str) -> Dict[str, Any]:
        """解释一次引用核验的判定过程，便于 Agent 输出可审计的理由。

        返回契约与 ``verify`` 对齐：始终包含 ``reason`` 与 ``suggestion``；
        空引用与 ``verify`` 一致固定判 ``invalid``，不受 ``strict`` 影响。
        """
        raw, matched = self._resolve(citation)
        step = [
            f"输入规范化: {raw!r}",
            f"索引字段: {list(self.id_fields)}",
            f"索引规模: {len(self._index)}",
        ]
        if not raw:
            reason = "结论缺少引用标识"
            suggestion = "补充可核验的来源编号"
            step.append(f"缺失引用: {reason}")
            step.append("判定: invalid")
            return {"citation": raw, "valid": False, "matched": None, "steps": step,
                    "reason": reason, "suggestion": suggestion}
        if matched:
            reason = "引用在语料库中真实存在"
            step.append(f"命中规范ID: {matched}")
            step.append(f"判定: valid（{reason}）")
            return {"citation": raw, "valid": True, "matched": matched, "steps": step,
                    "reason": reason, "suggestion": ""}
        low = _fold(raw)
        if low in self._alias_to_id:
            step.append(f"别名指向: {self._alias_to_id[low]}（未命中索引）")
        cand = self._suggest(raw)
        if cand:
            step.append(f"最接近的合法引用: {cand}")
        status = "invalid" if self.strict else "unverified"
        step.append(f"判定: {status}")
        return {"citation": raw, "valid": False, "matched": None, "steps": step,
                "reason": "引用编号在语料库中不存在（疑似幻觉或旧版编号）", "suggestion": cand}

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_citation(claim: Any) -> str:
        if isinstance(claim, Mapping):
            for key in CITATION_KEYS:
                if key in claim and claim[key] is not None:
                    return _normalize(claim[key])
            return ""
        if isinstance(claim, (tuple, list)) and len(claim) >= 2:
            return _normalize(claim[1])
        return _normalize(claim)

    def _suggest(self, raw: str) -> str:
        if not self._index:
            return ""
        matches = difflib.get_close_matches(raw, list(self._index.keys()), n=1, cutoff=0.45)
        return matches[0] if matches else ""

    def _result(
        self,
        valid: bool,
        status: str,
        citation: str,
        matched: Optional[str],
        reason: str,
        suggestion: str,
        claim: Any,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "valid": valid,
            "status": status,
            "citation": citation,
            "matched": matched,
            "reason": reason,
            "suggestion": suggestion,
            "plugin": self.name,
        }
        if isinstance(claim, Mapping):
            for k in ("item", "conclusion", "claim", "answer"):
                if k in claim:
                    out[k] = claim[k]
                    break
        return out


__all__ = ["CitationVerifierPlugin", "DEFAULT_ID_FIELDS"]
