"""索引切换脚本的判定逻辑（缺陷 #13）。

不测命令行输出，只测"哪种版本能切、写到 .env 时改哪几行"——
这两件事判断错了，回滚就会变成"改了配置但服务起不来"。
"""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("switch_index", ROOT / "scripts" / "switch_index.py")
switch_index = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(switch_index)


class CollectionNameTests(unittest.TestCase):
    def test_collection_name_follows_version(self):
        self.assertEqual(switch_index.collection_for("knowledge-v4"), "orange_diary_knowledge_v4")
        self.assertEqual(switch_index.collection_for("knowledge-v10"), "orange_diary_knowledge_v10")


class UpsertTests(unittest.TestCase):
    def test_replaces_only_target_line(self):
        lines = ["# 注释", "QDRANT_URL=http://x:6333", "RAG_INDEX_VERSION=knowledge-v3", "OTHER=1"]
        out = switch_index.upsert(lines, "RAG_INDEX_VERSION", "knowledge-v4")
        self.assertEqual(out[0], "# 注释")
        self.assertEqual(out[1], "QDRANT_URL=http://x:6333")
        self.assertEqual(out[2], "RAG_INDEX_VERSION=knowledge-v4")
        self.assertEqual(out[3], "OTHER=1")

    def test_appends_when_absent(self):
        out = switch_index.upsert(["A=1"], "RAG_COLLECTION", "orange_diary_knowledge_v4")
        self.assertEqual(out, ["A=1", "RAG_COLLECTION=orange_diary_knowledge_v4"])


class LayoutTests(unittest.TestCase):
    def test_domain_layout_wins_over_legacy_file(self):
        """v4 同时有 knowledge-v4.json 与分域文件时，必须按分域布局处理。"""
        versions, legacy = switch_index.scan_versions()
        if "knowledge-v4" not in versions:
            self.skipTest("本地没有 v4 索引产物")
        self.assertIn("nutrition", versions["knowledge-v4"])
        # 旧单文件即使存在，也不能让 v4 被判定成"不可切换"。
        self.assertNotIn("knowledge-v4", legacy)

    def test_legacy_versions_have_no_domain_files(self):
        versions, legacy = switch_index.scan_versions()
        for version in legacy:
            self.assertNotIn(version, versions)
            self.assertFalse(
                any((switch_index.BM25_DIR / f"{domain}.{version}.json").exists() for domain in ("nutrition", "cooking")),
                f"{version} 被判成旧布局，但实际有分域文件",
            )


if __name__ == "__main__":
    unittest.main()
