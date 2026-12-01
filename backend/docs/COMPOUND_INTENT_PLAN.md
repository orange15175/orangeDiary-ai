# 复合意图方案（缺陷 #1）

> 状态：**P0 已实施并复验（2026-11-26）**；L4 按用户拍板走"串行告知"。
> 结论先说：这不是"再调一次模型"能解决的单点问题。复合句在**分类层、语义解析层、编排层、任务层**各断一次，
> 四处的修法不同、风险不同。建议先做分类 + 编排（收益最大、可回滚），任务层的"双卡"单独决策。

---

## 1. 现状：四处断点

### 1.1 实测（规则层，`normalize_intents`，2026-11-26）

10 条复合句，整句识别 vs 按标点分句后识别：

| 用户原话 | 整句结果 | 分句结果 | 问题 |
|---|---|---|---|
| 今天跑步30分钟，晚饭吃了200克米饭 | food_record + exercise_record | 同 | 分类对，编排只处理一条 |
| 跑步30分钟，另外米饭的热量是多少 | 只有 food_nutrition，菜名=**「另外米饭」** | exercise_record + food_nutrition(米饭) | 丢运动；菜名被连接词污染 |
| 我吃了200克米饭，再帮我看看鸡蛋的热量 | 只有 food_nutrition，菜名=**「再帮我看看鸡蛋」** | food_record + food_nutrition(鸡蛋) | 丢记录；菜名污染 |
| 晚上鸡腿怎么做，我吃了200克米饭 | food_record + cooking | 同 | 分类对，任务链路吞掉做菜 |
| 减脂期间晚饭吃什么好，我今天跑了30分钟 | 只有 exercise_record | 分句 1 无意图 | 丢"吃什么好" |
| 今天还能吃多少热量，顺便推荐个减脂菜 | 只有 daily_summary | 分句 2 无意图 | 丢"推荐菜" |
| 我今天跑步30分钟，还能吃多少热量 | 只有 daily_summary | exercise_record + daily_summary | 丢运动 |
| 吃了200克米饭，然后跑了30分钟 | 两个都有 | 同 | 编排只处理一条 |
| 午饭吃了宫保鸡丁，这个菜热量高吗 | 只有 food_nutrition，菜名=**「这个菜」** | food_record + food_nutrition(这个菜) | 丢记录；指代没继承 |
| 帮我记一下早饭两个鸡蛋，再查下牛奶的热量 | 只有 food_nutrition，菜名=**「再查下牛奶」** | 第 1 句无意图 | 丢记录；菜名污染 |

**6/10 丢意图，4/10 菜名被连接词污染。** 污染比丢意图更危险：拿「另外米饭」去查食物库，必然零命中或错命中。

### 1.2 语义路径同样只取一个（更糟）

`app/prompts/intent_prompt.py` 第 11 行明确要求：

> 一句话里既有记录又有做菜时，输出两个 intent。

但 `intent_validator.normalize_semantic_result()` 只读 `body["intent"]`（单数）。模型若真按提示词返回
`{"intents": [...]}`，解析层拿到 `intent=None` → 不在白名单 → **判成 `clarification`**，用户收到的回复是
"请再具体描述一下你想记录或查询的内容"。已用真实函数验证：

```
normalize_semantic_result({"intents":[food_record, cooking]})
→ {'intent': 'clarification', 'confidence': 0.0, ...}
```

即：提示词承诺了多意图，解析层没实现，失败形态是"退化成追问"，不是"只答一半"。

### 1.3 编排层：出卡即收尾

`ai_service.chat_stream` 第 560 行：`_diet_task_turn` 返回任务响应就 `return`。
所以只要有一个 action 意图，同句里的 query / cooking 全部丢失。

现有"记录 + 做菜"的保护（`pending_record_question`、`is_cooking` 继续生成）**只在旧链路生效**；
工作流开关（`AI_DIET_WORKFLOW_ENABLED`）打开后走的是任务链路，早退在保护之前。
默认 `false` 掩盖了这个差异，测试没覆盖开启态。

### 1.4 任务层：两类任务能并存，UI 只恢复一张

- `_active_row()` 按 `task_type` 查询，饮食与运动各自最多一个 active → 可以并存。
- `GET /api/ai/tasks/active` 只按 id 倒序取**最近一条**。
- 前端 `api.js` 的 `actionResult = result`：第二个 `action` 事件**覆盖**第一个。
- `applyAction()` 只处理一个 result。

结论：即使后端建了两张卡，前端也只显示/恢复一张。这是"双卡"方案的真实成本所在。

### 1.5 观测盲区

`ai_chat_trace.intent` 存 `intents[0]`，复合请求在运维表里看不出来，无法估算线上占比。
字段是 `String(64)`，逗号拼接 2–3 个意图够用，不需要迁移。

---

## 2. 根因归纳

| 层 | 根因 | 性质 |
|---|---|---|
| 分类 | 规则对整句做正则，`^` 锚点与否定前瞻被跨分句污染；连接词混进槽位 | 设计缺陷 |
| 语义 | 提示词与解析协议不一致（复数 vs 单数） | 契约 bug |
| 编排 | "一个 action 即终局"，只对 cooking 做了特例 | 设计缺陷 |
| 任务 | 单响应只携带一个 task；active 只取一条 | 协议限制 |

---

## 3. 方案

### L1 分句规则（确定性，零模型成本）

`intent_router.normalize_intents(message)` 内部改为：

```
clauses = split_clauses(normalize_message(message))
results = [detect_intents(c) for c in clauses]
merged  = merge_clause_results(results)   # 保持句序
```

- `split_clauses`：先按 `，。；;！!？?\n` 切，再把 `然后/接着/另外/顺便` 这类**无歧义连接词**当分隔符。
  **不切** `再`、`还有`（"再吃一点""还有多少热量"会被切坏）。
- 单分句消息 → `clauses` 长度为 1 → 调用链与现在完全一致，**613 条回归的行为不应变化**。
- 合并规则：
  1. 同 `conflict_group` 保留优先级高者（复用 `_merge_intents`）；
  2. 不同意图按句序排列，不做优先级重排；
  3. 同一意图在多个分句出现（"吃了米饭，还喝了牛奶"）**只保留第一条**，并记 `collapsed` 计数，
     供 L3 决定是否提示用户分两次发；
  4. 后出现的分句只允许补前一条**缺失的槽位**，不覆盖已有值。
- 指代继承：分句 2 命中 `food_nutrition` 但菜名是「这个菜/那个/它/这道」时，用分句 1 的
  `food_name` 替换；分句 1 没有食物名则不继承（宁可追问，不猜）。
- 前缀清理：`_FOOD_PREFIXES` 增加 `另外`、`顺便`、`再帮我看看`、`再帮我查一下`、`再查下`、`帮我记一下`。

### L2 语义补充（有闸门，不是每句都调）

**两段式**：`classify_message` 只把"未识别的分句"记进 `pending_supplement`，真正调模型放在
`supplement_intents`，由编排层在**卡片已经给用户看过之后**调用。

这样做的原因（实测踩到过）：一开始做成识别阶段直接补，超时设 2 秒，真实环境里 DeepSeek 经常
2 秒返回不了 → 每次都走超时降级，"补充"等于没做。放后半段后可以把预算放宽到 6 秒，
而复合请求的出卡时间不受影响。

**触发条件（三者同时满足）**

1. 分句数 ≥ 2；
2. 存在"未识别分句"（规则一条都没命中）；
3. 该分句含请求标记词：`吗/呢/多少/怎么/如何/推荐/应该/能不能/帮我/查/记/吃/喝/跑/练/重/热量/做法/减` 之一。

**调用方式**

- 只把未识别分句（+ 最近历史）拼起来送模型，输入短、成本低；
- `asyncio.wait_for(..., timeout=6.0)`，超时/失败 → 只用规则结果，日志记 `补充跳过`，
  **不外抛、不影响主链路**；
- 合并过滤（重要）：
  - 丢弃 `clarification` / `out_of_scope`（否则一句闲聊分句会把整轮回答变成"请再具体描述"）；
  - 丢弃**身份槽位**（`food_name`/`exercise_name`/`dish_name`）缺失的补充意图——主体都是猜的，问也问错；
  - 允许只有克数/时长缺失的补充意图进来（"帮我记一下早饭两个鸡蛋"就是这类，交给任务卡追问）；
  - 同名意图 → 保留规则槽位，用补充结果补空缺；
  - 合并后总数上限 4，超出按序截断；
  - 合并后用 `build_clarification` **重算 reply**（旧 reply 里没有补充那一条的追问）。

**配额口径（明确）**

- 用户可见配额**不变**：`AiQuota.acquire` 仍是每次 chat 请求一次，不因多调一次分类模型再扣。
- 平台成本：仅复合且含未识别分句的消息多一次小模型调用（约 300–600 token），其余不受影响。
- 不可用时 fail-open（沿用现有 `_classify` 的降级语义）。

### L3 编排：出卡之后继续说

把"记录卡 + 做菜"的特例，改成"记录卡 + 任何只读意图"的通用规则：

```python
ANSWERABLE = {"cooking", "daily_summary", "diet_detail", "food_nutrition",
              "weight_progress", "user_goal", "health_advice"}

if task_response is not None:
    yield 卡片事件
    if not (intents & ANSWERABLE):
        return            # 纯记录：维持现状
    # 否则继续往下走 _build_context + 生成
```

安全性：`ai_tools.tool_schemas()` 只有 3 个只读工具（今日汇总 / 今日饮食 / 用户档案），
继续生成**不可能**再产出一张记录卡；做菜场景本身不带 tools。这条已核实，是方案能成立的前提。

上下文要加一句硬约束，避免模型说"已经帮你记好了"：

> 【本轮已生成待确认的记录卡，尚未写入】只回答另一个问题，不要声称已记录、不要重复报一遍数值。

旧链路 `_build_response` 处的 `if not is_cooking: return` 同步改成同一判定，两条路径口径一致。

### L4 双 action（单独决策，不混进本次）

一句话里同时有饮食记录和运动记录（"吃了200克米饭，跑了30分钟"）时，当前必然丢一条。三个选项：

| 选项 | 做法 | 改动面 | 主要风险 |
|---|---|---|---|
| A 串行告知 | 只出第一条卡，回复明确说"另一条请下一条发"，并回显原文 | 后端 1 处文案 | 体验差，但零新增状态 |
| B 双卡 | 响应带 `tasks[]`，SSE 连发两个 action；`/active` 返回数组；前端收集数组 | 后端 service + api + 前端 api.js/AiChatView 共 5 处 | 两张卡同时挂起；刷新恢复顺序；用户只确认一张时另一张长期悬挂 |
| C 排队 | 第二条建任务不推卡，第一条收尾后再推 | 需"待推送"状态 + 触达时机 | 复杂度最高，跨会话时序难保证 |

倾向 **A 先上，B 作为下一迭代**。理由：A 不改协议、可当天回滚；B 的价值取决于这类句子的真实占比，
而目前 trace 看不出占比（见 1.5），应先补观测再决定要不要付双卡的复杂度。

**已定（用户 2026-11-26 拍板）：走 A。** 实现见 `_annotate_pending_action`：
按本次真正出卡的 `taskType` 判断，文案点名**另一条**（卡里是运动就说"还有一条米饭200克"），
不会出现"卡是运动、却让你重发运动"的自相矛盾。

---

## 4. 接口与数据结构影响

| 对象 | 变化 | 兼容性 |
|---|---|---|
| `normalize_intents()` | 内部改分句，签名不变 | 向后兼容 |
| `classify_message()` | 返回值不变；`source` 新增 `mixed`（规则+补充合并） | 需确认没有消费方穷举 source |
| `normalize_semantic_result()` | 兼容 `intents` 数组；单对象继续可用 | 向后兼容 |
| `ai_chat_trace.intent` | 改存逗号拼接（≤64 字符） | 无需迁移 |
| 聊天响应 | P0 阶段不变；若选 B 才加 `tasks[]` | — |

`source` 目前只有测试与日志在读（已 grep 确认无前端依赖），加 `mixed` 安全。

---

## 5. 风险表

| # | 风险 | 触发条件 | 影响 | 缓解 |
|---|---|---|---|---|
| R1 | 分句让单意图行为变化 | 连接词误切 | 回归面扩大 | 单分句走原路径；"再/还有"不切；613 条回归必须全绿 |
| R2 | 指代丢失 | "这个菜热量高吗" | 拿"这个菜"去查库，零命中 | 同句指代继承；继承不到就追问，不猜 |
| R3 | 补充把闲聊变成追问 | 未识别分句被判 clarification | 整轮回答被截断 | 合并时丢弃 clarification/out_of_scope |
| R4 | 补充意图带缺参劫持追问 | 模型给了空槽位的 intent | 用户被问一个没问的问题 | 身份槽位（食物/运动/菜名）缺失的一律丢弃；仅允许缺克数/时长 |
| R5 | 延迟增加 | 复合句触发补充 | 若在识别阶段调用，出卡前多等 0–6s | 改两段式：卡先出，补充放在回答前；6s 超时；失败静默降级 |
| R6 | 预取放大 | 合并出 3+ 个需要数据的意图 | 连续 await 多个数据源，延迟叠加 | 合并上限 4；`_collect_user_data` 暂不并发（`knowledge` 对象被多处写，并发会互相覆盖） |
| R7 | 出卡后继续生成，模型声称"已记录" | 提示词未约束 | 用户误以为已保存 | 上下文追加"尚未写入、不得声称已记录"；加断言测试 |
| R8 | 同意图多实例被静默合并 | "吃了米饭，还喝了牛奶" | 第二条丢失 | P0 至少在回复里显式提示；真正支持多实例另立需求 |
| R9 | 内部接口行为变化 | `/internal/ai/v2/classify` 也开始调用补充 | 运维脚本以为"命中规则就不调模型" | 文档标注；响应加 `supplement` 字段说明 |

**回滚**：L1/L2 都收敛在 `intent_router` + `intent_classifier`，L3 收敛在 `chat_stream` 的两处判定，
均可用开关（`ai_intent_clause_split` / `ai_intent_semantic_supplement`）一键关掉，不需要回滚数据。

---

## 6. 验收标准

**分类层（新增 `tests/test_intent_compound.py`，约 12 条）**

1. 上述 10 条实测句：每条都断言"至少包含哪两个意图"与"菜名不含连接词"。
2. 单分句回归：`我吃了200克米饭` / `鸡蛋的热量` / `跑步30分钟` 结果逐字段不变。
3. 未来时："明天准备跑步30分钟，今天吃了200克米饭" → 只有 food_record。
4. 同意图多实例："吃了200克米饭，还喝了250毫升牛奶" → 只保留米饭，且 `collapsed=1`。
5. 指代："午饭吃了宫保鸡丁，这个菜热量高吗" → 营养查询菜名继承为「宫保鸡丁」。
6. 闲聊不劫持："今天心情不错，吃了200克米饭" → 不出现 clarification 意图。
7. 语义 plural：模型返回 `{"intents":[...]}` → 解析出 2 条，不再退化成 clarification。

**编排层（`tests/test_ai_service.py` 补 4 条）**

8. 工作流开启 + "中午吃了200克米饭，晚上鸡腿怎么做" → 同时有 action 事件和做菜正文（现在会丢做菜）。
9. 工作流开启 + "今天跑步30分钟，还能吃多少热量" → 同时有卡和剩余热量回答。
10. 纯记录句仍只回卡、不调生成模型（不能为了通用化多烧一次调用）。
11. 出卡后的正文不得包含"已记录/已保存"。

**真实链路复验**

- 开关开启，按 8/9 两条实跑，看 SSE 帧顺序：`message(卡片提示)` → `action` → `message(正文)` → `done`。
- 停 Ollama：复合句仍应出卡 + 出正文（知识检索降级 BM25），不能 502。

**回归**：`613 passed / 7 skipped` 不变；前端 `node --test`、`npm run build` 通过（P0 不改前端）。

---

## 7. 明确不做（避免被当成已完成）

- 不支持"一句话记两条同类记录"（两个 food_record / 两个 exercise_record）。P0 只保证不静默丢，
  真正支持需要任务层支持同类型多活跃任务。
- 不支持"一句话两个不同菜名的营养对比"（`_first_slot_value` 只取第一个）。
- 不改 `_collect_user_data` 为并发预取。
- 不做双卡（除非 L4 选 B）。

---

## 8. 顺序

1. L1 分句 + 前缀 + 指代（含 12 条新测试）→ 全量回归。
2. L2 语义 plural 兼容 + 补充闸门（含超时与合并过滤）。
3. L3 编排通用化（两条链路一起改）。
4. 补 trace 逗号拼接 + 计数器，跑一周看复合占比，再定 L4 走 A 还是 B。

---

## 9. 实施结果（2026-11-26）

### 改了哪些文件

| 文件 | 改动 |
|---|---|
| `app/services/intent_router.py` | `split_clauses`、`analyze_intents`（分句 + 合并 + 指代继承 + collapsed 统计）、`_merge_cooking_constraints`（过敏原/人数跨分句保留）、`_FOOD_PREFIXES` 补连接词、推荐菜正则 |
| `app/services/intent_validator.py` | 新增 `normalize_semantic_batch`（兼容 `intents` 数组与单对象）、`MAX_SEMANTIC_INTENTS=4` |
| `app/services/intent_result.py` | 新增 `IntentResult.from_semantic_dict` |
| `app/services/intent_classifier.py` | `classify_message` 返回 `pending_supplement`/`notes`；新增 `supplement_intents`（6s 超时、身份槽位过滤、重算 reply） |
| `app/services/ai_service.py` | `ANSWERABLE_INTENTS`/`has_answerable_intent`、`_apply_supplement`、出卡后继续回答、补充出 action 时重试一次任务分流、`_annotate_pending_action`、`intent_label` 逗号拼接 |
| `tests/test_intent_compound.py` | 新增 23 条 |
| `tests/test_ai_service.py` | 新增 4 条编排用例 + 1 条 pending 判定 |

### 实测（真实链路，开关开启，DeepSeek + Qdrant + MySQL）

| 输入 | 结果 |
|---|---|
| 我吃了200克米饭，再帮我看看鸡蛋的热量 | `message(卡提示)` → `action(diet_record)` → `message(鸡蛋热量回答)` → `done` |
| 晚上鸡腿怎么做，我吃了200克米饭 | 卡 + `knowledge:ok` + 做菜 sources + 完整菜谱正文 |
| 今天跑步30分钟，还能吃多少热量 | 运动卡 + 剩余热量回答 |
| 吃了200克米饭，跑了30分钟 | 运动卡 + "还有一条「米饭200克」，本轮先没记…" |
| 吃了200克米饭，还喝了250毫升牛奶 | 米饭卡 + "这句话里有 2 样内容，本轮先处理第一条…" |
| 减脂期间晚饭吃什么好，我今天跑了30分钟 | 运动卡 + 日志 `复合句补充 intents=health_advice` + 带 sources 的建议 |
| 帮我记一下早饭两个鸡蛋，再查下牛奶的热量 | 鸡蛋卡（2 个按份量映射换算）+ 牛奶热量回答 |

回归：**641 passed / 7 skipped**（改造前 613），前端未改动。

### 遗留（别当成已完成）

- 同一句里两条同类记录仍只处理第一条（有提示，但不支持"一次记两样"）；要支持需要任务层允许同类型多活跃任务。
- 补充意图若只有数量缺失，会真的建一张卡——如果模型把食物名猜偏，用户需要自己取消。当前只用"身份槽位缺失就丢弃"兜底，没有加置信度阈值。
- 卡片发出后、正文生成失败（模型 502）时，卡还在、正文没有。用户点确认仍能保存，但会少一半回答；这是"先出卡"的代价，未做补偿文案。
