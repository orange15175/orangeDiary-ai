"""reranker 复用：第二次取用不能炸。

真实故障（2026-11-30 启动自检发现）：模块级变量与函数同名 `_reranker_key`，
第一次调用 `_shared_reranker` 时把全局名赋成了 tuple，于是第二次调用变成
`tuple(...)`，抛 `TypeError: 'tuple' object is not callable`。

表现很有欺骗性：进程刚启动的第一条知识问答正常，之后每条都 502
（前端只看到"AI 服务调用失败"），重启后又"好了一次"。
"""

import dataclasses
import unittest
from unittest import mock

from app.config import Settings
from app.rag import runtime

BASE = Settings.from_env()


class _FakeReranker:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class SharedRerankerCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = (runtime._reranker, runtime._reranker_cache_key)
        runtime._reranker = None
        runtime._reranker_cache_key = None

    def tearDown(self) -> None:
        runtime._reranker, runtime._reranker_cache_key = self._saved

    def _settings(self, **overrides):
        values = {"rerank_provider": "local"}
        values.update(overrides)
        return dataclasses.replace(BASE, **values)

    def test_second_call_reuses_the_same_instance(self):
        """连续两次取 reranker 必须都能返回实例——第二次就是故障现场。"""
        current = self._settings()
        fake = _FakeReranker()
        with mock.patch.object(runtime, "build_reranker", return_value=fake) as build:
            first = runtime._shared_reranker(current)
            second = runtime._shared_reranker(current)

        self.assertIs(first, fake)
        self.assertIs(second, fake)
        self.assertEqual(build.call_count, 1, "配置没变时不该重建模型")
        self.assertEqual(fake.closed, 0)

    def test_key_change_rebuilds_and_closes_old(self):
        old = _FakeReranker()
        new = _FakeReranker()
        with mock.patch.object(runtime, "build_reranker", side_effect=[old, new]):
            runtime._shared_reranker(self._settings(rerank_model_path="models/a"))
            rebuilt = runtime._shared_reranker(self._settings(rerank_model_path="models/b"))

        self.assertIs(rebuilt, new)
        self.assertEqual(old.closed, 1, "旧模型要关掉，否则换模型会越换越占内存")

    def test_disabled_provider_returns_none_without_building(self):
        with mock.patch.object(runtime, "build_reranker") as build:
            self.assertIsNone(
                runtime._shared_reranker(self._settings(rerank_provider="none"))
            )
        build.assert_not_called()

    def test_key_function_survives_cache_write(self):
        """名字被赋值污染过一次；这条锁住"写完缓存键，函数还是函数"。"""
        with mock.patch.object(
            runtime, "build_reranker", side_effect=lambda _settings: _FakeReranker()
        ):
            runtime._shared_reranker(self._settings())
            runtime._shared_reranker(self._settings(rerank_model_path="models/x"))
        self.assertTrue(callable(runtime._reranker_key))

    def test_reranker_key_still_callable(self):
        self.assertTrue(callable(runtime._reranker_key))
        self.assertIsInstance(runtime._reranker_key(self._settings()), tuple)


if __name__ == "__main__":
    unittest.main()
