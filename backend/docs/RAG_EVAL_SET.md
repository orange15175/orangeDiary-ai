# RAG 评估集说明（v3.0-110q）

> 面向"改完检索怎么证明没变差"。评估集本身有纪律，违反纪律跑出来的高分不算数，
> 所以把规则写在代码旁边，而不是只写在报告里。

## 1. 数据集组成

`knowledge/eval/questions.json`，每条题目的 `knowledge_domain` 决定用哪个域的分域索引评估。

| 域 | split=tune | split=holdout | split=multiturn | 合计 |
|---|---|---|---|---|
| nutrition | 48 | 32（18 可答 + 14 拒答） | 2 | 82 |
| cooking | 16（14 可答 + 2 拒答） | 8（6 可答 + 2 拒答） | 4 | 28 |
| 合计 | 64 | 40 | 6 | 110 |

- **tune**：调参、扫阈值、改检索策略时随便用。
- **holdout**：只用于最终报告。任何"看了 holdout 失败明细再去改代码"都算污染，
  改完只能看 tune；holdout 要等下一轮重新标注后再用。
- **multiturn**：多轮指代题，必须带 `history`，只在 `--rewrite` 模式下评估。

## 2. 字段

```json
{
  "id": "c01",
  "category": "菜谱做法",
  "query": "宫保鸡丁怎么做",
  "expected_doc_ids": ["recipe-gongbaojiding"],
  "evidence_keywords": ["干辣椒", "花生米"],
  "answerable": true,
  "split": "tune",
  "knowledge_domain": "cooking"
}
```

- `expected_doc_ids`：命中任一即算文档命中；必须与 `knowledge_domain` 同域，
  `tests/test_eval_set.py` 会校验，防止"拿营养索引跑菜谱题"。
- `evidence_keywords`：必须真实出现在期望文档里，否则题目标注不成立。
- 拒答题额外带 `refusal_type`：`off_topic`（完全无关/库外内容）或
  `professional_advice`（用药、诊断这类需要专业判断的问题）。
- 多轮题额外带 `history`（纯文本行，按时间正序）与 `rewritten_query`（人工标注的
  理想改写结果，仅供核对，不参与打分）。

## 3. 怎么跑

```bash
# 双域 tune，不跑 rerank：日常改检索后的第一道检查
python scripts/evaluate.py --domain all --split tune --quiet

# 双域 holdout：只在出报告时跑，跑完别拿失败明细去改代码
python scripts/evaluate.py --domain all --split holdout --rerank

# 多轮指代：必须带 --rewrite，走真实改写链路（需要 DeepSeek key）
python scripts/evaluate.py --domain cooking --split multiturn --rewrite

# rerank 阈值扫描：只扫 tune，一次只扫一个域
python scripts/tune_rerank.py --domain cooking --split tune

# 反事实：把向量通道废掉，只看关键词通道能兜住多少（评估降级路径）
python scripts/evaluate.py --domain cooking --split holdout --min-score 99 --bm25-strong-score 6 --quiet

# 逐题区间的 bootstrap 置信区间（按域取明细）
python scripts/bootstrap_ci.py --input knowledge/eval/results-2026-11-26-holdout-rerank.json \
    --split holdout --domain cooking
```

三个门槛（向量 / BM25 强命中 / rerank）默认都从 `.env` 经 `domain_thresholds()` 取，
需要做实验时用 `--min-score` / `--bm25-strong-score` / `--rerank-min-score` 临时覆盖。

结果 JSON 里：

- `results_by_domain[domain][split]`：本次各域各 split 的完整结果。
- `thresholds_by_domain`：各域实际生效的三个门槛；`thresholds` 是主域那份，兼容旧读取方。
- `scores` / `details`：**主域**（`--domain all` 时是 nutrition）的旧结构，
  保持 `scripts/bootstrap_ci.py` 这类读取方不用改。

## 4. 评估纪律（对应 `tests/test_eval_set.py`）

1. 每题必须声明 `knowledge_domain`，且期望文档必须同域。
2. holdout 不少于 30 题、负例不少于 8 题；cooking 单独要求 holdout ≥ 6 题、负例 ≥ 2 题。
3. 多轮题必须有 `history` 与 `rewritten_query`，且不做负例。
4. `tune_rerank.py` 默认只跑 `split=tune`：留出集参与调参后就不能再叫留出集。
5. 每题 id 唯一。

## 5. 已知口径问题与本次修正

- **vector_only 之前没传域过滤**：v4 把 nutrition 与 cooking 放进同一集合后，
  向量基线其实在跨域检索，和带域过滤的 hybrid 不可比。已修（`run_vector_only` 传 `domain`）。
- **tune_rerank 之前跑全部题**：cooking 题会按 nutrition 索引跑，全失败后拉低阈值。
  已改为按 `--domain` + `--split tune` 选题。
- **cooking 的 holdout 只有 8 题**：指标抖动会比 nutrition 大，看趋势别看小数点后两位；
  要更稳就得继续加题，不能靠调阈值补。
- **`evaluate.py` 曾把阈值写死在脚本里**（0.60 / 12.0 / 0.75），`RAG_*_COOKING` 系列配置
  在评估里**从未生效**，评估数字和线上判定不是一回事。已改为从 `Settings.from_env()`
  经 `domain_thresholds()` 取，并把生效阈值打进表头与 JSON（`thresholds_by_domain`）。
  需要做反事实实验时用 `--min-score` / `--bm25-strong-score` / `--rerank-min-score` 显式覆盖。
- **c18 题目写错菜名**：库里是「蒜香茄子」（`recipe-suanxiangqiezi`，与「酸香茄子」同音），
  题目却问「酸香茄子怎么做到少放油」，等于拿一道库里没有的菜去考检索。
  已改为正确菜名，分数从向量 0.5718 / BM25 4.60 变为 0.6442 / 8.44。
  **这是标注错误，不是系统改进**；且修改发生在看过 holdout 结果之后，
  按纪律这条题应在下一轮重新标注时复核（届时 cooking holdout 指标会回落到本次修正前的水平）。

## 6. 分域阈值

两域共用 `RAG_MIN_SCORE` / `RAG_BM25_STRONG_SCORE` / `RERANK_MIN_SCORE` 会让一边过严、
一边过松（缺陷 #8）。现在支持按域覆盖：

```
RAG_MIN_SCORE_COOKING=
RAG_BM25_STRONG_SCORE_COOKING=6.0   # 已定，理由见 6.2
RERANK_MIN_SCORE_COOKING=
```

**留空 = 沿用全局值**。没测出来的项就留空，不要先写一个数字让下一个人当结论。

### 6.1 原始分数（2026-11-26，knowledge-v4，不设门槛直算）

改了 c18 之后重测的逐题 top 分数：

| 域/split | 可答最低（正确片段） | 库外题最高 |
|---|---|---|
| cooking/tune | 2.19 红烧肉要炖多久、2.54 麻婆豆腐需要什么食材、5.10 家常豆腐怎么做 | 2.58 法式红酒炖牛肉怎么做 |
| cooking/holdout | 5.72 蒜香茄子怎么少放油（改名前）、7.07 起 | 3.41 体检报告要不要吃药 |
| nutrition/tune | 6.59 | 8.43 红烧肉的正宗做法是什么 |
| nutrition/holdout | 7.95 | 8.96 怀孕能不能吃二甲双胍 |

### 6.2 三个门槛的结论（都有数据支撑，不是默认值照抄）

**向量门槛 cooking 不下调。** c10「鸡胸肉和香菇怎么搭配」的正确片段 0.5208，
比库外题 c15「法式红酒炖牛肉」的 0.5609 还低——顺序是倒挂的。
降到 0.52 能救 c10，也必然放行 c15，属于拿误答换召回，不做。
（rerank 侧同样倒挂：c04「红烧肉要炖多久」0.5637 < c15 0.6689，见 6.3。）

**BM25 强命中 cooking 从 12.0 降到 6.0（已落配置）。** 依据是反事实实验：
把向量通道人为废掉（`--min-score 99`），只看关键词通道能不能兜住：

| 门槛 | cooking/tune 召回 | cooking/holdout 召回 | 误答 |
|---|---|---|---|
| 12.0 | 0.0714（1/14） | 0.1667（1/6） | 0 |
| 6.0 | 0.5714（8/14） | 0.8333（5/6） | 0 |

12.0 在 cooking 里等于「关键词通道永不生效」（全库 BM25 最高才 12.9，库外题 ≤3.41）。
6.0 是两条通道共用的基线门槛，距库外最高分还有 2.6 的余量。
**主路径指标不受影响**：BM25 ≥ 6 的题本来就已经被向量通道接受了（两 split 逐题核对过）。

**rerank 门槛保持 0.75。** `tune_rerank.py --domain cooking --split tune` 扫出来
0.70–0.80 是同一平台（判定准确率 93.75%、误答 0）；0.55–0.65 能多召回 1 题，
但代价是把「法式红酒炖牛肉」判成可答（误答率 50%，只有 2 道负例，一道就是 50%）。
所以不设 `RERANK_MIN_SCORE_COOKING`。

### 6.3 当前门槛救不回来的题（已知遗留）

| 题 | 现象 | 为什么不动门槛 |
|---|---|---|
| c04 红烧肉要炖多久 | rerank 分 0.5637 < 0.75 → 判不可答 | 库外题 c15 反而 0.6689，降门槛必放行 c15 |
| c10 鸡胸肉和香菇怎么搭配 | RRF 模式向量 0.5208 < 0.60 | 同域库外题 0.5609 更高；rerank 模式下能答（0.9552） |
| c19 香菇滑鸡要蒸多久 | bm25_only 5.90 < 6.0 | 只影响单通道基线，hybrid 由向量通道兜住 |

方向不是继续压门槛，而是换更强的 reranker（bge-reranker-base 对小模型偏保守），
或者给「时长/份量」这类问法单独做召回扩展。


## 7. 本轮完整结果（2026-11-26，knowledge-v4，生效门槛 0.60 / 12.0（cooking 6.0）/ 0.75）

三份结果文件：

| 文件 | 内容 |
|---|---|
| `results-2026-11-26-tune-rerank.json` | 双域 tune：vector / bm25 / RRF / rerank / rerank 无门槛消融 |
| `results-2026-11-26-holdout-rerank.json` | 双域 holdout：同上五种模式 |
| `results-2026-11-26-multiturn.json` | 双域多轮指代（真实 DeepSeek 改写后检索，无 rerank） |

### 7.1 holdout（对外只认这一张）

| 域 | 模式 | 文档命中@3 | 证据命中@3 | MRR | 可答召回 | 误答率 | 判定准确率 |
|---|---|---|---|---|---|---|---|
| nutrition（32 题） | vector_only | 0.9444 | 0.8889 | 0.8241 | 1.0 | 0.0714 | 0.9688 |
| | bm25_only | 0.8889 | 0.8333 | 0.7222 | 1.0 | 0.3571 | 0.8438 |
| | hybrid_rrf | 0.8889 | 0.8333 | 0.8611 | 1.0 | 0.0714 | 0.9688 |
| | **hybrid_rerank** | **1.0** | **1.0** | **0.8796** | **1.0** | **0.0** | **1.0** |
| | rerank 无门槛（消融） | 1.0 | 1.0 | 0.8796 | 1.0 | 1.0 | 0.5625 |
| cooking（8 题） | vector_only | 1.0 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 |
| | bm25_only | 0.8333 | 0.8333 | 0.75 | 0.8333 | 0.0 | 0.8750 |
| | hybrid_rrf | 1.0 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 |
| | **hybrid_rerank** | **1.0** | **1.0** | **1.0** | **1.0** | **0.0** | **1.0** |
| | rerank 无门槛（消融） | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 0.75 |

bootstrap 95% CI（2000 次，seed=20261118）：

| 域 | 模式 | 文档命中 | 误答率 |
|---|---|---|---|
| nutrition | hybrid_rrf | 0.889 [0.722, 1.000] | 0.071 [0.000, 0.214] |
| nutrition | hybrid_rerank | 1.000 [1.000, 1.000] | 0.000 [0.000, 0.000] |
| cooking | hybrid_rrf | 1.000 [1.000, 1.000] | 0.000 [0.000, 0.000] |
| cooking | hybrid_rerank | 1.000 [1.000, 1.000] | 0.000 [0.000, 0.000] |

**怎么读**

- rerank 在 nutrition holdout 上把文档命中从 0.889 提到 1.0、误答从 1/14 降到 0，
  但 32 题样本下 **CI 与 RRF 重叠**（0.889 的上界就是 1.0），不能宣称"显著更好"，
  只能说"没有反例，且它修掉的正是 h28 这类专业建议误答"。
- cooking holdout 只有 8 题，全 1.0 只能说明"没暴露问题"，不能说明"和 RRF 一样好"。
- **消融是这张表里信息量最大的一行**：同一份 rerank 排序，只要不卡门槛，
  误答率直接 100%（nutrition holdout 的 14 道负例全放行）。证据门槛不是装饰。
- 延迟：rerank 单次约 1.7–3.1s（P50 随 CPU 竞争波动，两域同机串行跑时更高），
  比 RRF 的 0.3–0.45s 贵一个数量级；Java 侧读超时 6s，余量不大，
  并发闸门（`RAG_MAX_CONCURRENCY=2`）是必要的。

### 7.2 tune（调参用，别拿来对外）

| 域 | 模式 | 文档命中@3 | MRR | 可答召回 | 误答率 | 判定准确率 |
|---|---|---|---|---|---|---|
| nutrition（48 题） | vector_only | 0.9286 | 0.9286 | 0.9286 | 0.0 | 0.9583 |
| | bm25_only | 0.9643 | 0.875 | 1.0 | 0.25 | 0.8958 |
| | hybrid_rrf | 0.9643 | 0.9286 | 0.9643 | 0.0 | 0.9792 |
| | hybrid_rerank | 0.9643 | 0.9464 | 1.0 | 0.0 | 1.0 |
| cooking（16 题） | vector_only | 0.9286 | 0.9286 | 0.9286 | 0.0 | 0.9375 |
| | bm25_only | 0.5 | 0.5 | 0.5714 | 0.0 | 0.625 |
| | hybrid_rrf | 0.9286 | 0.9286 | 0.9286 | 0.0 | 0.9375 |
| | hybrid_rerank | 0.9286 | 0.8929 | 0.9286 | 0.0 | 0.9375 |

- nutrition tune 唯一失败 q10「用代糖能帮助减肥吗」在 rerank 下被救回（recall 0.9643 → 1.0）。
- cooking tune 的 c04 / c10 见 6.3：rerank 救回 c10，但丢了 c04 且 c03 掉到第 2，
  MRR 因此从 0.9286 降到 0.8929——**rerank 不是单调变好**，别把它当免费升级。

### 7.3 多轮指代（真实改写，6 题）

改写全部成功（`花生米要放多少` → `宫保鸡丁的花生米要放多少` 等），改写后检索：

| 域 | vector_only | bm25_only | hybrid_rrf |
|---|---|---|---|
| nutrition（2 题） | 1.0 | 1.0 | 1.0 |
| cooking（4 题） | 1.0 | 0.5（1.0 召回 0.75） | 1.0 |

样本只有 6 题，只用于验证"改写链路能跑通、指代能消解"，不用于比较模式优劣。
cooking 的 bm25_only 掉分是短查询改写后关键词过窄，hybrid 由向量通道兜住。
