# -*- coding: utf-8 -*-
"""CitationVerifierPlugin 单元测试（标准库 unittest，零第三方依赖）。

运行：
    python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from citation_verifier import CitationVerifierPlugin


CORPUS = [
    {"code": "JTG D60", "article": "3.1.2", "clause": "洪水频率"},
    {"code": "JTG B01", "article": "4.0.1", "clause": "公路等级"},
]


class TestCitationVerifierPlugin(unittest.TestCase):
    def setUp(self):
        self.p = CitationVerifierPlugin(CORPUS)

    def test_valid_citation(self):
        r = self.p.verify({"conclusion": "洪水频率", "citation": "JTG D60 3.1.2"})
        self.assertTrue(r["valid"])
        self.assertEqual(r["status"], "valid")
        self.assertEqual(r["matched"], "JTG D60 3.1.2")

    def test_fabricated_citation_rejected(self):
        r = self.p.verify({"citation": "JTG D60 9.9.9"})
        self.assertFalse(r["valid"])
        self.assertEqual(r["status"], "invalid")
        self.assertTrue(r["suggestion"])

    def test_missing_citation_rejected(self):
        r = self.p.verify({"conclusion": "无来源结论"})
        self.assertFalse(r["valid"])
        self.assertEqual(r["status"], "invalid")

    def test_non_strict_mode(self):
        p = CitationVerifierPlugin(CORPUS, strict=False)
        self.assertEqual(p.verify("JTG D60 9.9.9")["status"], "unverified")

    def test_alias_and_case_insensitive(self):
        p = CitationVerifierPlugin(CORPUS, aliases={"JTG D60 3.1.2": ["D60-3.1.2"]})
        self.assertTrue(p.verify("D60-3.1.2")["valid"])
        self.assertTrue(p.verify("jtg d60 3.1.2")["valid"])
        # 别名键大小写无关，canonical 大小写不一致时仍返回索引原始 ID
        q = CitationVerifierPlugin(CORPUS, aliases={"jtg d60 3.1.2": ["d60-3.1.2"]})
        r = q.verify("D60-3.1.2")
        self.assertTrue(r["valid"])
        self.assertEqual(r["matched"], "JTG D60 3.1.2")

    def test_batch_stats(self):
        r = self.p.verify_batch([
            {"citation": "JTG D60 3.1.2"},
            {"citation": "JTG B01 4.0.1"},
            {"citation": "JTG D60 9.9.9"},
        ])
        self.assertEqual(r["total"], 3)
        self.assertEqual(r["valid"], 2)
        self.assertEqual(r["invalid"], 1)
        self.assertAlmostEqual(r["pass_rate"], 0.6667, places=3)

    def test_tuple_and_plain_string_claim(self):
        self.assertTrue(self.p.verify(("结论", "JTG D60 3.1.2"))["valid"])
        self.assertFalse(self.p.verify("JTG D60 9.9.9")["valid"])

    def test_lint_from_text(self):
        r = self.p.lint("依据 [JTG D60 3.1.2] 判定，另见 [JTG D60 9.9.9]。")
        self.assertEqual(r["found"], 2)
        self.assertEqual(r["valid"], 1)
        self.assertEqual(r["invalid"], 1)

    def test_custom_id_fields(self):
        p = CitationVerifierPlugin(
            [{"guideline": "CDS-2024", "clause": "5.2"}],
            id_fields=("guideline", "clause"),
        )
        self.assertTrue(p.verify("CDS-2024 5.2")["valid"])
        self.assertFalse(p.verify("JTG D60 3.1.2")["valid"])

    def test_load_from_json_and_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            jp = os.path.join(d, "c.json")
            jl = os.path.join(d, "c.jsonl")
            with open(jp, "w", encoding="utf-8") as f:
                json.dump(CORPUS, f)
            with open(jl, "w", encoding="utf-8") as f:
                for item in CORPUS:
                    f.write(json.dumps(item) + "\n")
            self.assertTrue(CitationVerifierPlugin(jp).verify("JTG D60 3.1.2")["valid"])
            self.assertTrue(CitationVerifierPlugin(jl).verify("JTG B01 4.0.1")["valid"])

    def test_stats_and_explain(self):
        s = self.p.get_stats()
        self.assertEqual(s["corpus_size"], 2)
        self.assertEqual(s["plugin"], "citation-verifier")
        e = self.p.explain("JTG D60 9.9.9")
        self.assertFalse(e["valid"])
        self.assertIn("判定: invalid", e["steps"])
        # 命中分支补齐 suggestion 与 reason，契约与 verify 一致
        ok = self.p.explain("JTG D60 3.1.2")
        self.assertTrue(ok["valid"])
        self.assertEqual(ok["suggestion"], "")
        self.assertEqual(ok["reason"], "引用在语料库中真实存在")
        # 空引用固定 invalid，与 strict 无关
        loose = CitationVerifierPlugin(CORPUS, strict=False)
        empty = loose.explain("")
        self.assertFalse(empty["valid"])
        self.assertEqual(empty["reason"], "结论缺少引用标识")
        self.assertEqual(empty["suggestion"], "补充可核验的来源编号")


if __name__ == "__main__":
    unittest.main()
