"""分域阈值（缺陷 #8）：两域共用一套门槛，必然一边过严一边过松。

这里只测"能力"与"回落"，不测具体数字——数字要由两域评估集跑出来，
写死在测试里等于把没验证过的值当成事实。
"""

import dataclasses
import unittest

from app.config import Settings
from app.rag import runtime

BASE = Settings.from_env()


def settings(**overrides) -> Settings:
    return dataclasses.replace(BASE, **overrides)


class DomainThresholdTests(unittest.TestCase):
    def test_cooking_falls_back_to_global_when_unset(self):
        """没配 cooking 覆盖时行为必须和改造前完全一致。"""
        current = settings(
            rag_min_score=0.60,
            rag_bm25_strong_score=12.0,
            rerank_min_score=0.75,
            rag_min_score_cooking=None,
            rag_bm25_strong_score_cooking=None,
            rerank_min_score_cooking=None,
        )
        self.assertEqual(
            runtime.domain_thresholds(current, "cooking"),
            (0.60, 12.0, 0.75),
        )

    def test_cooking_override_does_not_leak_into_nutrition(self):
        current = settings(
            rag_min_score=0.60,
            rag_bm25_strong_score=12.0,
            rerank_min_score=0.75,
            rag_min_score_cooking=0.45,
            rag_bm25_strong_score_cooking=9.0,
            rerank_min_score_cooking=0.70,
        )
        self.assertEqual(runtime.domain_thresholds(current, "cooking"), (0.45, 9.0, 0.70))
        self.assertEqual(runtime.domain_thresholds(current, "nutrition"), (0.60, 12.0, 0.75))
        # 不限域（旧调用方传 None）仍走全局值。
        self.assertEqual(runtime.domain_thresholds(current, None), (0.60, 12.0, 0.75))

    def test_partial_override_only_replaces_that_field(self):
        """只配一个字段时，另外两个仍回落全局，不能整体变成 0。"""
        current = settings(
            rag_min_score=0.60,
            rag_bm25_strong_score=12.0,
            rerank_min_score=0.75,
            rag_min_score_cooking=0.42,
            rag_bm25_strong_score_cooking=None,
            rerank_min_score_cooking=None,
        )
        self.assertEqual(runtime.domain_thresholds(current, "cooking"), (0.42, 12.0, 0.75))


class RerankerKeyTests(unittest.TestCase):
    def test_threshold_change_does_not_rebuild_reranker(self):
        """阈值由 service 在过滤阶段使用；改它不该卸载重载几百 MB 的模型。"""
        before = settings(rerank_min_score=0.75, rerank_min_score_cooking=None)
        after = settings(rerank_min_score=0.68, rerank_min_score_cooking=0.55)
        self.assertEqual(runtime._reranker_key(before), runtime._reranker_key(after))

    def test_model_change_does_rebuild_reranker(self):
        before = settings(rerank_model_path="/models/a")
        after = settings(rerank_model_path="/models/b")
        self.assertNotEqual(runtime._reranker_key(before), runtime._reranker_key(after))


class EnvParsingTests(unittest.TestCase):
    def test_empty_cooking_env_means_no_override(self):
        """留空是"不覆盖"，不是 0：写 0 会让所有候选都过门槛。"""
        import os

        os.environ.pop("RAG_MIN_SCORE_COOKING", None)
        self.assertIsNone(Settings.from_env().rag_min_score_cooking)

    def test_cooking_env_is_parsed(self):
        import os

        os.environ["RAG_MIN_SCORE_COOKING"] = "0.48"
        try:
            self.assertEqual(Settings.from_env().rag_min_score_cooking, 0.48)
        finally:
            os.environ.pop("RAG_MIN_SCORE_COOKING", None)


if __name__ == "__main__":
    unittest.main()
