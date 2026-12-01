# LangGraph 饮食记录：实施与验收记录

实施日期：2026-11-23。对应方案：`LANGGRAPH_DIET_RECORD_IMPROVEMENT_PLAN.md`。

状态：**M0–M3 已实施，M4 的真实故障项部分完成；阶段 A（运动接入同一套任务机制）
已完成**。功能默认关闭（`AI_DIET_WORKFLOW_ENABLED=false`），关闭时任务接口 404、
聊天走原链路。

## 1. 与方案的差异（按方案 §11 要求注明）

| 方案要求 | 实际实现 | 原因 |
| --- | --- | --- |
| 用户说"两个鸡蛋"先追问克数 | 食物库有"个→克"映射时直接换算成 100g，不追问 | 上一轮已修复过的体验问题：有可靠映射还让用户心算等于白问一次。无映射（碗/毫升/个没有对应行）仍然追问，且绝不用经验值 |
| 用 Redis 执行锁防并发 | 用"用户行 `FOR UPDATE` + 任务行 `FOR UPDATE` + `(task_id, action_type)` 唯一键" | 本项目改造成本更低、且唯一键是最后一道闸；Redis 只用于登录会话。单实例部署下足够，多副本前需补 |
| 每轮一次语义补全、整任务最多三次模型调用 | 第一版没有新增模型调用节点，槽位直接复用既有意图分类结果 | 计划允许"只在识别新描述时调用"；当前补参全部可确定性解析，没必要多付一次模型费 |
| 确定性补参不重复计新任务额度 | 聊天入口仍扣一次配额（与普通问答一致），未做"纯规则补参退还" | 额度语义不变更，避免出现"补参免费无限调用"的口子；后续要做需在任务服务里区分是否发生模型调用 |
| 前端卡片修改后先 modify 再 confirm | 已实现：重量或食物变化时先 `modify` 拿新版本，再 `confirm` | 与方案一致，旧版本确认会被服务端 409 |

## 2. 代码位置

```text
backend/app/workflows/diet_record/
├── state.py       状态契约（JSON 安全、版本号、状态枚举）
├── parse.py       确定性解析：克数/中文数字/餐次/日期/命令归一
├── nodes.py       校验、追问、查库、选候选、预览、确认、保存节点
├── graph.py       条件边与编译入口
└── runtime.py     saver 生命周期、路径解析、进程级单例
backend/app/services/ai_task_service.py   任务、命令回执、effect、保存事务
backend/app/schemas/ai_task.py            新建/恢复请求体（按 action 校验）
backend/app/models/ai_task.py             三张表的 ORM
backend/app/api/ai_tasks.py               /api/ai/tasks 系列接口
backend/alembic/versions/0011_ai_workflow_task.py
backend/scripts/verify_langgraph_resume.py  跨进程恢复探针（M0 出口证据）
```

前端：`frontend/src/api/ai.js`（任务方法与 `chatStream` 的 task 参数）、
`frontend/src/views/AiChatView.vue`（有 taskId 的卡只走 resume，无 taskId 的旧卡保持原路径）。

配置（`app/config.py`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `AI_DIET_WORKFLOW_ENABLED` | `false` | 关掉时任务接口直接 404 |
| `AI_DIET_CHECKPOINT_PATH` | `backend/var/langgraph/checkpoints.sqlite` | 相对路径按 backend 根解析，不依赖启动 cwd |
| `AI_DIET_TASK_TTL_HOURS` | `24` | 过期只标 `EXPIRED`，不自动保存 |

迁移：`alembic upgrade head` → `0012`（`0011` 建任务表，`0012` 加 `task_type`）；
`REQUIRED_SCHEMA_REVISION` 同步为 `0012`。

## 3. 状态图

```mermaid
flowchart TD
    A[validate 校验槽位] -->|缺参| B[ask_missing 中断]
    B --> A
    A -->|食物未匹配| C[lookup_food]
    C -->|无候选| B
    C -->|多候选| D[choose_food 中断]
    D --> A
    A -->|匹配完成| E[build_preview 冻结时间/版本+1]
    E --> F[wait_confirm 中断]
    F -->|confirm| G[save 短事务+effect]
    F -->|modify/补充| A
    F -->|旧版本| H[stale：409]
    F -->|cancel| I[cancel]
    G --> J[END]
```

重放安全的三处约定：

1. interrupt 节点之前只做可重放的读取与计算，不写业务表、不扣配额；
2. `preview_seq` 用"状态里的旧值 + 1"，重跑不跳版本；
3. `record_time` 首次生成预览时写进状态，恢复后不再随当前时间漂移。

## 4. 验收证据

### 4.1 自动化

| 范围 | 结果 |
| --- | --- |
| `pytest -q` 全量离线 | **587 passed / 7 skipped**（改造前 562，新增 25 条，无回归） |
| `tests/test_diet_record_graph.py` | 10 passed：缺参追问、份量映射直出、多候选、找不到食物、修改版本、旧版本确认、取消、命令错配、补菜名+克数、体积单位不换算、保存失败 |
| `tests/test_ai_task_service.py` | 10 passed：建任务→确认落库、重复确认复用 effect、新建幂等、活跃任务互斥、换实例接续、修改版本、取消与跨用户 404、过期、找不到食物、命令只记一次 |
| `tests/test_ai_task_api.py` | 5 passed：开关 404、未登录 401、闭环、跨用户 404、旧预览 409 |
| `tests/test_diet_task_chat.py` | 4 passed：聊天建任务、做菜不被吞、闲聊不被吞、开关关闭回原链路 |
| 前端 `node --test` / `npm run build` | 2 passed / 构建通过（AiChatView 13.96 kB） |

### 4.2 跨进程恢复（M0 出口）

`scripts/verify_langgraph_resume.py start` 与 `resume` 是两个独立进程：

- start 结束时的 `checkpoint_id`：`1f1e6ded-2a69-6716-8001-2d8ec1b11898`
- 新进程 `resumed_from`：同一个值；补参后 `quantity_g=100`、`finished=true`

### 4.3 真实 HTTP 链路（服务重启）

1. 进程 A 建任务：`中午吃了点米饭` → `WAITING_INPUT`，追问"米饭吃了多少克"；
2. 杀掉进程 A，启动进程 B；
3. `GET /api/ai/tasks/active` 在新进程里恢复同一 `taskId`、同一追问；
4. `resume supplement "150克"` → `WAITING_CONFIRMATION`，`previewVersion=1`，
   `recordTime=2026-11-23T10:00:34`（冻结）；
5. `resume confirm` → `COMPLETED`，`record.id=1401`；
6. 用同一 `X-Request-Id` 重放确认 → 仍返回 `1401`，未新增；
7. `GET /api/ai/tasks/active` → `null`。

### 4.4 并发确认

两个不同 `X-Request-Id` 的 `confirm` 并发（`asyncio.gather`）：都返回 200 / `COMPLETED`，
指向同一条记录（`1402`）。库里 `diet_record=2`（两个任务各一条）、`effect=2`、
`command=4`（任务一的 supplement+confirm，任务二的两次并发 confirm）。

### 4.5 迁移

业务账号 `orange_diary_app` 无 DDL 权限（`1142 CREATE command denied`），按既有约定用
root 执行：`0010 -> 0011` 成功，`alembic current` 为 `0011 (head)`；`/ready` 返回
`{"business":"ready"}`。

## 5. 未覆盖与已知限制

1. **"MySQL 提交后强杀进程"没有做精确注入**：代码路径（先读 task/effect，已完成直接返回）
   有单测，但没有在真实进程里卡在提交后那一刻。方案 §10 这一条属于未验证。
2. **checkpoint 写入后响应丢失**：只有代码分支（`from_checkpoint` 不等则按图状态收敛）
   与人工推演，没有真实断网注入。
3. **过期清理**：只把任务标成 `EXPIRED`，没有后台清理 checkpoint 的作业；旧 checkpoint
   会留在 SQLite 文件里。
4. **多副本不支持**：SQLite 检查点只适用于单实例；Docker 部署要挂持久卷，不能放临时层。
5. **语义补全未接入**：`_parse_supplement` 只认确定性表达，像"差不多一小碗"这类仍会判
   `SUPPLEMENT_UNPARSED` 并重新追问。
6. **前端只做了构建与单测**：卡片点击、刷新恢复没有做浏览器端回归；`取消` 调接口失败时
   静默（服务端会按过期处理，不会自动写入）。
7. **aiosqlite 关闭告警**：测试结束时偶尔出现 "Event loop is closed" 线程告警，不影响结果；
   生产侧由 `close_workflow()` 在 lifespan 关闭时释放。

## 6. 开启与回退

```powershell
# 1) 迁移（业务账号无 DDL 权限，需 root）
$env:DATABASE_URL="mysql+asyncmy://root:<密码>@127.0.0.1:3306/calorie_tracker"
..\.venv\Scripts\python.exe -m alembic upgrade head

# 2) 启动（只需本机/演示单实例）
$env:AI_DIET_WORKFLOW_ENABLED="true"
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

日志出现 `饮食任务工作流已启用，checkpoint=...` 才算生效；初始化失败时服务仍启动，
任务接口返回 503。

回退：把 `AI_DIET_WORKFLOW_ENABLED` 设回 `false` 并重启。已创建的待确认任务会保留在
检查点里，不会自动保存；需要在开启状态下确认/取消，或等 24 小时过期。不要手工删除
`backend/var/langgraph/` 来"清理"，那会让待确认任务变成无状态的孤儿卡片。

## 7. 手工演示（5 步）

1. 打开 `/ai`，发"午饭吃了两个鸡蛋"：应出确认卡（鸡蛋有份量映射，直接 100g），
   卡上带任务号；
2. 把重量改成 80：点确认——前端先 `modify` 再 `confirm`，不会拿旧版本提交；
3. 刷新页面：卡还在（`GET /api/ai/tasks/active` 恢复）；
4. 点"取消"：`GET /api/ai/tasks/active` 变 null，饮食记录没有新增；
5. 关掉开关重启后再发同样的话：回到改造前的确认卡路径，且 `/api/ai/tasks/*` 返回 404。

## 8. 阶段 A：记录任务通用化（饮食 + 运动）

目标：两种记录共用一套"图骨架 + 任务服务 + 接口 + 前端卡片"，先把流程层抽出来，
再挂运动，避免复制第二份节点与追问文案。**识别层没有改动**，仍是 9 条规则 + 1 个
仅语义的 `health_advice`。

### 8.1 分层

```text
backend/app/workflows/record_task/        与业务无关的流程层
├── state.py        统一状态枚举、等待类型、节点名（FlowNames）、递归上限
├── graph.py        build_flow_graph：validate → ask/lookup/choose → preview → confirm → save
└── runtime.py      检查点路径解析、compile_flow、WorkflowUnavailable
backend/app/workflows/diet_record/        饮食：槽位、解析、节点、路由
backend/app/workflows/exercise_record/    运动：槽位、解析、节点、路由（复用同一 saver）
backend/app/services/record_task_service.py  RecordTaskService 基类（新建/恢复/回执/effect/响应）
backend/app/services/ai_task_service.py      DietTaskService（profile + 四个钩子）
backend/app/services/exercise_task_service.py ExerciseTaskService
```

`RecordTaskService` 只保留流程逻辑；子类实现四件事：`_deps`（业务依赖）、`_graph_for`、
`_initial_state`、`save`（业务写入 + 摘要字段）。基类通过 `_save_with_effect` 统一做
"锁任务行 → 查 effect → 校验预览版本 → 写业务 → 落 effect → 标完成"。

### 8.2 两类任务不能混的四处

| 位置 | 饮食 | 运动 |
| --- | --- | --- |
| checkpoint thread | `diet:{taskId}` | `exercise:{taskId}`（同前缀会互相覆盖状态） |
| effect 类型 | `save_diet_record` | `save_exercise_record` |
| 卡片动作 / 字段 | `confirm_diet_record` / `recordPreview` | `confirm_exercise_record` / `exercisePreview` |
| 任务类型列 | `task_type='diet_record'` | `task_type='exercise_record'` |

`_owned` 会校验 `task_type`：拿饮食服务查运动任务号返回 404，避免跨类型串状态。

### 8.3 接口与聊天分流

- `POST /api/ai/tasks/exercise-record` 新建运动任务；`/active` 返回最近更新的活跃任务，
  响应带 `taskType`，前端据此决定渲染哪种卡；
- `/{taskId}` 与 `/{taskId}/resume` 按数据库里的 `task_type` 选服务，不靠任务号前缀猜；
- 聊天分流顺序：显式 `taskId` → 明确意图（`food_record` / `exercise_record`）→
  意图不明确时按"时长/克数"信号判断归属。两类任务**各自最多一个待办**，
  饮食卡未确认不会挡住运动记录。

### 8.4 运动独有的三处业务约束

1. 只有项目 + 时长（可选距离），没有份量换算与餐次；
2. 卡路里在保存时按最新体重算，预览里不冻结数字（用户改体重后卡上不会过期）；
3. 匹配不到项目时清空名称重新追问，**不编造 `exerciseItemId`**；"改成40分钟"会先剥掉
   "改成"再解析，不会被当成一个叫「改成」的项目。

### 8.5 验证

- 自动化：`pytest -q` → **613 passed / 7 skipped**（新增运动图 10 条、运动任务服务 4 条、
  聊天分流 2 条、接口 1 条、RAG 清单与降级 3 条、餐次/日期 2 条）。
- 真实链路（`var/_e2e_exercise.py`，真实 MySQL + 真实 HTTP）：
  `今天跑步30分钟` → 任务 `ex_...` 待确认（30 分钟）→ `改成40分钟` → 同一任务
  `previewVersion=2`、40 分钟 → `确认` → `exercise_record id=20`，`calorieBurned=293.33`
  （55kg × MET 8 × 40/60），同会话再说 `中午吃了200克米饭` 仍走饮食任务并落 `lunch`。
- 迁移：`0012` 已在真实 MySQL 执行；`/ready` 正常。

### 8.6 仍未做

- 运动任务的**跨进程恢复**只在单测里换 saver 实例验证过，没有像饮食那样起两个真实进程；
- `distance_km` 目前只落库字段，未做成可修改槽位的独立追问（"跑了5公里"能被解析，
  但卡上不展示）；
- 旧运动卡（无 `taskId`）仍保留 `submitIdempotently` 路径，用于开关关闭时回退。
