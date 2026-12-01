"""评估集自检测试：防止题目与索引漂移后仍被当成"通过"。"""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS = ROOT / "knowledge" / "eval" / "questions.json"
MANIFEST = ROOT / "knowledge" / "manifest.json"
CHUNKS_DIR = ROOT / "knowledge" / "index" / "chunks"


class EvalSetTests(unittest.TestCase):
    def setUp(self):
        self.questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]
        self.documents = json.loads(MANIFEST.read_text(encoding="utf-8"))["documents"]
        self.doc_ids = {item["document_id"] for item in self.documents}
        self.doc_domains = {item["document_id"]: item.get("domain") for item in self.documents}

    def test_question_ids_are_unique(self):
        ids = [item["id"] for item in self.questions]
        self.assertEqual(len(ids), len(set(ids)))

    def test_split_is_declared_and_holdout_is_large_enough(self):
        """留出集必须有独立标注，否则"没参与调参"这句话无法验证。"""
        for item in self.questions:
            self.assertIn(
                item.get("split"), {"tune", "holdout", "multiturn"}, f"{item['id']} 缺少合法 split"
            )
        holdout = [item for item in self.questions if item["split"] == "holdout"]
        self.assertGreaterEqual(len(holdout), 30, "留出集不足 30 题，泛化结论不可信")
        self.assertGreaterEqual(
            sum(1 for item in holdout if not item["answerable"]), 8, "留出集缺少足够的负例"
        )

    def test_every_question_declares_known_domain(self):
        """域写错会让评估脚本拿另一个域的索引去跑，指标看着正常但毫无意义。"""
        for item in self.questions:
            self.assertIn(
                item.get("knowledge_domain"),
                {"nutrition", "cooking"},
                f"{item['id']} 缺少合法 knowledge_domain",
            )

    def test_expected_documents_belong_to_same_domain(self):
        for item in self.questions:
            for doc_id in item["expected_doc_ids"]:
                self.assertEqual(
                    self.doc_domains.get(doc_id),
                    item["knowledge_domain"],
                    f"{item['id']} 引用了其他域的文档 {doc_id}",
                )

    def test_cooking_set_has_own_holdout(self):
        """cooking 必须有独立留出集，否则"菜谱检索没退步"只能靠感觉。"""
        cooking_holdout = [
            item
            for item in self.questions
            if item["knowledge_domain"] == "cooking" and item["split"] == "holdout"
        ]
        self.assertGreaterEqual(len(cooking_holdout), 6, "cooking 留出集太小")
        self.assertGreaterEqual(
            sum(1 for item in cooking_holdout if not item["answerable"]),
            2,
            "cooking 留出集缺少负例：只测可答题会掩盖乱答",
        )

    def test_multiturn_questions_carry_history(self):
        """多轮题没有 history 就退化成单句题，评估不到指代消解。"""
        multiturn = [item for item in self.questions if item["split"] == "multiturn"]
        self.assertGreaterEqual(len(multiturn), 4, "多轮指代题太少")
        for item in multiturn:
            self.assertTrue(item.get("history"), f"{item['id']} 缺少 history")
            self.assertTrue(item.get("rewritten_query"), f"{item['id']} 缺少 rewritten_query")
            self.assertTrue(item["answerable"], f"{item['id']} 多轮题不适合做负例")

    def test_has_answerable_and_refusal_questions(self):
        answerable = [item for item in self.questions if item["answerable"]]
        refusal = [item for item in self.questions if not item["answerable"]]
        self.assertGreaterEqual(len(answerable), 20)
        self.assertGreaterEqual(len(refusal), 3)

    def test_answerable_questions_point_to_known_documents(self):
        for item in self.questions:
            if not item["answerable"]:
                continue
            self.assertTrue(item["expected_doc_ids"], f"{item['id']} 缺少期望文档")
            unknown = set(item["expected_doc_ids"]) - self.doc_ids
            self.assertFalse(unknown, f"{item['id']} 引用了不存在的文档: {unknown}")
            self.assertTrue(item["evidence_keywords"], f"{item['id']} 缺少证据词")

    def test_refusal_questions_have_no_expectation(self):
        for item in self.questions:
            if item["answerable"]:
                continue
            self.assertEqual([], item["expected_doc_ids"])
            self.assertEqual([], item["evidence_keywords"])
            self.assertIn(
                item.get("refusal_type"),
                {"off_topic", "professional_advice"},
                f"{item['id']} 缺少合法的 refusal_type",
            )

    def test_evidence_keywords_exist_in_built_index(self):
        """索引存在时才校验（索引产物不入库），避免新克隆环境误报。"""
        if not CHUNKS_DIR.is_dir():
            self.skipTest("索引未构建，跳过证据词校验")
        texts: dict[str, list[str]] = {}
        for path in CHUNKS_DIR.glob("*.json"):
            body = json.loads(path.read_text(encoding="utf-8"))
            texts.setdefault(body["document_id"], []).extend(c["text"] for c in body["chunks"])
        for item in self.questions:
            if not item["answerable"]:
                continue
            corpus = " ".join(
                text
                for doc_id in item["expected_doc_ids"]
                for text in texts.get(doc_id, [])
            )
            found = any(keyword in corpus for keyword in item["evidence_keywords"])
            self.assertTrue(found, f"{item['id']} 的证据词在期望文档中均未出现")


if __name__ == "__main__":
    unittest.main()
