"""数据查询路由：只能"多进一个分支"，不能"抢走原有意图"。

负例比正例重要——每一条负例都对应一个已经工作良好的旧链路（汇总、明细、做菜、知识），
被这里抢走就是回归。
"""

import unittest

from app.text_to_sql.routing import looks_like_data_query


class PositiveTests(unittest.TestCase):
    def test_statistics_over_time_windows(self):
        for message in (
            "过去三个月哪一周的日均热量最高",
            "上个月我哪天的热量最高",
            "我最近一周吃了多少热量",
            "最近一个月我的平均每天摄入是多少",
        ):
            self.assertTrue(looks_like_data_query(message), message)

    def test_comparison_without_pronoun_but_with_intake(self):
        # "摄入"本身指向个人数据，不需要再出现"我"。
        self.assertTrue(looks_like_data_query("工作日和周末蛋白质摄入有什么区别"))


class NegativeTests(unittest.TestCase):
    def test_existing_paths_are_not_hijacked(self):
        for message in (
            "鸡蛋热量多少",              # 知识检索
            "我今天吃了多少热量",        # 今日汇总快捷路径
            "我昨天吃了什么",            # 饮食明细
            "帮我记一下早饭两个鸡蛋",    # 记录
            "宫保鸡丁怎么做",            # 做菜
            "鸡胸肉和香菇怎么搭配",      # 做菜/搭配
            "减脂期蛋白质吃多少合适",    # 通用建议
            "鸡蛋和牛奶蛋白质有什么区别",  # 知识对比，没有个人指向
            # "够不够"要拿目标和摄入比较，而目标表还没进目录；先进来只会得到一次注定失败的生成。
            "这周蛋白质摄入够不够",
        ):
            self.assertFalse(looks_like_data_query(message), message)

    def test_empty_and_overlong_are_ignored(self):
        self.assertFalse(looks_like_data_query(""))
        self.assertFalse(looks_like_data_query("我最近一周热量最高" * 40))


if __name__ == "__main__":
    unittest.main()
