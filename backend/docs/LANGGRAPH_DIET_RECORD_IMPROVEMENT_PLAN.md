# LangGraph 饮食记录改进与验收计划

编制日期：2026-11-22。

> **实施状态（2026-11-23）**：M0–M3 已按本方案实现，M4 完成"关进程后新进程接续""并发确认只写一条"
> 两项真实验收，其余故障项未做精确注入。功能默认关闭（`AI_DIET_WORKFLOW_ENABLED=false`）。
> **本方案与实现的差异、未覆盖项及开启/回退步骤，以 `LANGGRAPH_DIET_RECORD_IMPLEMENTATION.md` 为准**；
> 特别是"两个鸡蛋先追问克数"这条，实现改为"有食物库份量映射时直接换算"，理由见该文档 §1。

用途：交给开发者或其他模型执行。本文是待实施方案，不代表 LangGraph 已接入；本次仅生成计划，不修改运行逻辑、安装依赖或迁移数据库。

## 1. 目标与引入理由

AI 编排层只引入 LangGraph；FastAPI、SQLAlchemy、Pydantic、现有模型网关及 RAG 继续承担各自职责。不额外引入 LangChain 的 chain、agent 或模型封装。LangGraph 的传递依赖可能包含 `langchain-core`，这不等于业务层需要再维护一套 LangChain 调用链。

第一条业务流程：单种食物的多轮饮食记录。

验收示例：

1. 用户说“午饭吃了两个鸡蛋”。
2. 系统记住食物、数量、单位与午餐，追问克数，不把两个换成两克。
3. 用户回答“100克”，系统接续同一任务，查询食物库并展示预览。
4. 用户可以修改、取消，或明确确认保存。
5. 刷新页面或重启服务后可以恢复待补充或待确认状态。
6. 重复确认、超时重试以及保存后进程崩溃，不新增第二条记录。

三项必须实际使用的框架能力：

| 能力 | 业务用途 | 必须提供的证据 |
| --- | --- | --- |
| StateGraph 状态与条件路由 | 判断缺参、匹配失败、候选选择和保存出口 | 节点测试、流程图、执行追踪 |
| interrupt / Command(resume=...) | 暂停等待重量、食物选择及保存确认 | 两次 HTTP 请求接续同一任务 |
| 持久化 checkpointer | 等待用户时释放请求，重启后恢复图状态 | 关闭旧进程后，由新进程成功恢复 |

只把现有 if/else 改写成图不算完成；使用 InMemorySaver 通过单进程演示也不算持久恢复完成。

## 2. 当前源码基线与范围

以 `J:\develope\橘子rag\orangeDiary-ai` 为仓库根目录，执行前重新检查分支和工作区，不重置或覆盖已有修改。

| 现有位置 | 当前职责 | 改造方式 |
| --- | --- | --- |
| `backend/app/api/ai.py` | 普通与 SSE 聊天、历史与反馈 | 复用鉴权与响应壳；增加任务入口与查询/恢复 API |
| `backend/app/services/ai_service.py` | 现有意图、上下文、模型、预览、追踪 | 在原缺参分支前增加饮食任务分流，避免旧逻辑提前返回 |
| `backend/app/services/intent_classifier.py` | 规则优先、模型兜底的意图识别 | 复用分类结果，不在新旧流程重复调用模型 |
| `backend/app/services/food_service.py` | 食物库查询 | 注入图节点，不让模型生成 foodItemId |
| `backend/app/services/diet_service.py` | 饮食校验与写入，内部 flush | 复用为保存动作，事务边界由任务服务负责 |
| `backend/app/services/idempotency.py` | 旧 API 请求幂等，含内部 commit 与过期清理 | 保留原 API 行为；新任务不可直接嵌套在其 commit 内 |
| `backend/app/services/ai_conversation.py` | 会话、历史与摘要 | 保留对话存储；任务状态与聊天历史分开 |
| `frontend/src/api/ai.js` | fetch SSE、action 事件、done 检查 | 扩展任务字段与任务 API，保留旧事件解析 |
| `frontend/src/views/AiChatView.vue` | 现有饮食/运动卡，饮食直接提交 API | 任务卡改为恢复任务；普通手工卡保留原保存路径 |

当前迁移链为 `0010`；开发时以实际 Alembic heads 为准，新建后续迁移，禁止修改旧迁移或使用 stamp 假装已升级。

第一版范围：单种食物、明确食用记录、克数、餐次、日期、候选选择、修改、取消、恢复与保存。默认每用户一个活跃饮食任务。

普通聊天、营养问答、烹饪、运动、反馈和现有 RAG 沿用原链路。本流程不为展示框架而调用 RAG；食物信息与营养快照以食物库为准。未来推荐、批量记录及跨设备多活任务另行设计。

旧 `DESIGN_REVIEW_GAPS.md` 选择过“无 saver，使用 MySQL job/step 恢复”。本计划只在此次饮食任务范围改为真实 checkpointer + interrupt；旧文档保留为历史决策，新实现必须在状态说明中注明本次变更。不同时建设第二套 job/step 恢复引擎。

## 3. 依赖与检查点选型

默认实施目标是本机/演示的单实例部署：

- 使用 LangGraph 及其维护中的异步 SQLite checkpoint 适配包（`langgraph-checkpoint-sqlite` 的 `AsyncSqliteSaver`，以实际版本 API 为准）。
- 检查点文件配置为 `backend/var/langgraph/checkpoints.sqlite`；通过环境变量指定绝对路径或基于 backend 根目录解析，不能依赖调用者 cwd。
- MySQL 继续存业务任务、命令回执与保存结果；SQLite 只承担框架检查点，不新建数据库服务，也不自制 saver。
- SQLite 文件、WAL/SHM 及本地状态目录加入 Git 和 Docker 构建忽略；部署挂持久卷，不放容器临时层，不用网络共享盘。
- saver 连接在 FastAPI lifespan 创建和关闭，复用一个进程级图运行时；不要每个请求重新 setup。
- 无法初始化持久化存储时，任务功能返回明确 503，不能偷偷切到内存模式后仍宣传可恢复。

M0 验证 LangGraph、checkpoint 包、aiosqlite 与项目 Python 3.11/CI Python 3.13 的兼容组合后精确锁定版本；不在计划中编造版本号，不直接升级其他依赖。

该选型不宣称支持多机器、多副本或高并发写入。存在这类部署需求时，先评估与现有 MySQL 兼容且维护中的 saver，完成并发与崩溃恢复验收后再替换；不直接把本地 SQLite 文件复制到多个副本各自运行。

## 4. 状态与图结构

建议新增目录：

```text
backend/app/workflows/diet_record/
├── state.py       # JSON 可序列化的状态与版本
├── graph.py       # 节点与条件边
├── nodes.py       # 参数、查询、暂停、写入节点
└── runtime.py     # 编译、saver 与依赖注入
backend/app/services/ai_task_service.py
backend/app/schemas/ai_task.py
backend/app/models/ai_task.py
```

图状态至少包含：`schema_version`、`graph_version`、`task_id`、服务端注入的 `user_id`、`conversation_id`、`status`、`food_name`、原始数量/单位、`quantity_g`、`meal_type`、`record_date`、`record_time`、`missing_slots`、候选及选中 `food_item_id`、`preview_version`、`operation_id`、`record_id`、安全错误码。

只存必要快照，Decimal、日期按明确约定转字符串；不得保存 AsyncSession、模型客户端、连接、JWT、密钥或完整用户对象。依赖注入放在运行时，不依赖持久化的 Python 实例。

```mermaid
flowchart TD
    A[提取并合并槽位] --> B[确定性参数校验]
    B -->|缺参| C[interrupt 等待补充]
    C --> A
    B -->|完整| D[查询食物库]
    D -->|无匹配| C
    D -->|多候选| E[interrupt 等待选择]
    E --> B
    D -->|明确候选| F[生成预览]
    F --> G[interrupt 等待确认]
    G -->|修改| A
    G -->|确认| H[短事务幂等保存]
    G -->|取消| I[结束]
    H --> I
```

规则：

1. 提取节点仅在识别新描述或复杂修改时调用现有模型网关；“100克”、候选 ID、确认/取消等先用确定性解析。
2. 保留已知槽位，显式修改才覆盖；改食物或重量必须废弃旧预览并增加版本。
3. 计数/体积单位无可靠份量或密度映射时追问，不让模型猜克数；多食物表达明确提示当前逐条记录，不静默丢弃其他食物。
4. 日期使用 Asia/Shanghai；预览生成时冻结日期与时间，恢复后不能随当前时间重新变化。昨日、午餐等明确描述优先，歧义需确认。
5. 用独立节点执行 interrupt。恢复会重新执行所在节点，interrupt 前只允许可重放的读取和计算；禁止写业务记录或扣配额。
6. 每轮一个中断点，resume payload 必须匹配当前等待类型，不能把确认命令当作重量。
7. LangGraph END 表示本次运行结束，任务 COMPLETED 只有业务保存完成才成立。
8. 设置递归/节点执行上限；每轮最多一次语义补全，整个任务默认最多三次模型调用，超出时提示重新描述。上限为配置建议，不是性能指标。

## 5. 业务持久化、并发与幂等

新增表建议：

| 表 | 最小职责 |
| --- | --- |
| `ai_workflow_task` | taskId、owner、conversation、graphVersion、status、version、previewVersion、expiresAt、resultRef、安全错误状态 |
| `ai_workflow_command` | `(task_id, request_id)` 唯一、payloadHash、accepted/completed 状态、前后版本、可重放响应 |
| `ai_workflow_effect` | `(task_id, action_type)` 永久唯一、operationId、固定请求摘要、recordId、保存结果快照 |

默认状态：`RUNNING`、`WAITING_INPUT`、`WAITING_CONFIRMATION`、`COMPLETED`、`CANCELLED`、`EXPIRED`、`FAILED`。只有等待状态可接收用户恢复；失败需可恢复时由查询接口先提供状态，不盲目让前端重发自然语言。

LangGraph `thread_id` 由服务端根据 taskId 生成，一条逻辑任务一个 thread。不得拿每次随机 requestId 代替 threadId，也不得接受浏览器任意指定其他人的 threadId。

### 5.1 请求级幂等与互斥

- 新建任务支持 `X-Request-Id`，同用户同请求同摘要返回同一 taskId；不同摘要返回 409。
- resume 接口需要 requestId、expectedVersion；唯一命令记录防同请求重复执行，版本 CAS 防两个不同命令同时修改一个快照。
- 可用现有 Redis 以服务端任务键加执行锁：随机 owner token、受控续租、Lua 按 owner 释放。锁失效时中止新写入并重新读取版本；锁不是业务去重的最终依据。
- 第一版不做后台 worker 或抢占接管。进程崩溃后的 RUNNING 任务先核对锁、命令回执和检查点，确认旧执行已退出后再恢复；不能仅凭“超过 60 秒”就在仍执行的任务上启动第二个图。
- 新的明确记录请求与活跃任务冲突时，返回现有任务及“继续/取消后新建”选项；不可静默覆盖。
- 新建任务时在短事务中锁定该用户的任务入口行（可使用既有 user 行或专用 owner 行），检查并创建活跃任务；只锁 taskId 不能防止两个并发新建请求各自创建一个活跃任务。该锁不跨模型调用持有。

### 5.2 保存原子性

`save_record` 节点使用短 MySQL 事务：锁定/校验任务归属、状态与预览版本 → 检查永久 effect → 验证食物与规范化输入 → 调用 `DietService.create_record` → 保存 effect 与 task 完成结果 → 一次提交。

同 task 同 action 已有效果时直接返回原 recordId；摘要不一致时返回冲突。`operation_id` 在确认前固定，重试不生成新 ID。

现有 `idempotency.execute` 内部先提交占位、再提交业务，并有 7 天保留期，不能直接套进上述外层事务，也不能仅靠它保证长期任务去重。原手工记录 API 不改；新任务复用 DietService 的纯业务能力，用永久 effect 兜底。任务完成后不因 effect 清理而允许旧任务再执行；本期不清理 effect。

### 5.3 MySQL 与检查点之间的恢复

两种存储不共享事务，不承诺跨存储原子性或模型恰好执行一次。采用“业务结果为准、图状态可补齐”的恢复方式：

- 业务提交成功、图 checkpoint 未写：下次查询/恢复先读取 task/effect；已完成则返回原结果，继续到保存节点时也只重放，不再写饮食。
- 图处于等待、任务展示投影未更新：从 checkpointer 读取当前 interrupt，按版本修复任务展示；修复前禁止根据旧预览确认。
- 命令占位成功、图未运行：恢复处理同一命令；不要作为新用户消息再落库一遍。
- 部分 checkpoint 写入成功但命令响应丢失：先按线程状态与命令记录查结果，不能无条件再次 `Command(resume=...)` 导致前进两次。
- 同一图恢复阶段保留 stable commandId/previewVersion；日志必须能关联到 taskId、commandId 和 checkpointId。

聊天消息按命令建立唯一投递映射，避免恢复时出现重复用户问题和重复保存成功消息。会话历史、任务展示、checkpoint 各自职责明确，禁止三份独立可修改的槽位真相。

## 6. API 与 SSE 协议

新增接口建议：

| 接口 | 行为 |
| --- | --- |
| `POST /api/ai/tasks/diet-record` | 显式新建任务，便于灰度和独立联调 |
| `GET /api/ai/tasks/active` | 获取本人当前活跃任务，刷新页面恢复卡片 |
| `GET /api/ai/tasks/{taskId}` | 获取本人任务快照、版本、等待信息或已完成结果 |
| `POST /api/ai/tasks/{taskId}/resume` | 提交补充、选择、修改、确认、取消命令 |

所有接口复用登录鉴权、功能开关、统一 JSON 壳；查任务同时限定 userId，不能只查 taskId。对其他人的 ID 返回 404，避免泄露任务存在性。

恢复请求示例（requestId 通过 `X-Request-Id` 请求头传递）：

```json
{
  "expectedVersion": 4,
  "previewVersion": 2,
  "action": "confirm"
}
```

其他 action：`supplement`（text）、`select_food`（foodItemId）、`modify`（白名单字段）、`cancel`。Pydantic 按 action 验证；候选、重量、归属和状态在服务端重新校验。confirm 只引用服务端预览，不能携带任意营养值。

返回沿用现有 reply、action、recordPreview，并增加：

```json
{
  "reply": "请确认这条饮食记录",
  "action": "confirm_diet_record",
  "task": {
    "taskId": "服务端生成的任务编号",
    "status": "WAITING_CONFIRMATION",
    "version": 4,
    "previewVersion": 2,
    "expiresAt": "带时区的到期时间"
  },
  "recordPreview": {
    "selectedFoodId": 123,
    "quantityG": 100,
    "mealType": "lunch"
  }
}
```

现有 `/api/ai/chat[/stream]` 统一调用任务适配器：先处理明确绑定的 taskId，再检查本人活跃任务，最后做新意图分流。AiChatRequest 可增加可选 taskId、expectedVersion，旧字段继续兼容。

SSE 复用已经支持的 `action` JSON 事件承载 task，不再平行发明 card/job 协议；`message` 输出简短追问或说明，`action` 在 `done` 前发送，`done` 仍是本轮响应结束，不表示任务已保存。保留 `knowledge/sources/message/action/done/error` 旧行为和 UTF-8、代理禁缓冲配置。有未支持 task 的旧客户端时不开任务灰度，禁止让它把新任务卡按旧 API 直接保存。

连接断开：处于等待的任务继续保留；RUNNING 任务如何终止须明确，禁止无引用的后台协程继续偷偷写库。已接受的 confirm 命令即使客户端断开也可能已提交，前端必须先查询结果而不是生成新任务再次保存。

话题切换：确定是新问题时走普通聊天并保留待办提示；无法判断时给“继续记录/换话题”选项。“取消记录”才终止任务；一句普通问候不作为取消或重量输入。

## 7. 前端改动

1. `src/api/ai.js` 增加任务新建、查询、resume 方法，扩展 chatStream 的 task 参数和 action 结果。
2. `AiChatView.vue` 保留现有卡片样式，添加 taskId、version、previewVersion、状态和结果绑定。
3. 有 taskId 的饮食卡只走 resume；无 taskId 的旧卡及手工记录仍走原 createDietRecord。两条路径互斥，禁止双写。
4. 卡片修改后先向后端提交 modify，获取新预览版本；不能修改输入框后直接确认旧版本。
5. 相同逻辑命令重试复用同一 requestId，用户修改参数算新命令。409 后重载快照；503 显示可恢复提示。
6. 页面初始化加载历史及 active task，恢复待办卡。sessionStorage 仅作界面缓存，不能作为任务真相。
7. 完成后展示服务端结果并禁用旧确认按钮；取消/过期后卡片不可保存。新建待办默认有效 24 小时，以服务端时间判断，属于可配置建议。

## 8. 配额、可观测性与数据边界

- 新任务计一次逻辑任务限额，确定性补参/确认/幂等重放不重复计新任务；每次实际模型调用仍计调用数与用量。
- 本期保持普通聊天原配额行为，新增任务路径统一流式/非流式补参口径；不能把纯规则补参包装成免费无限模型调用。
- 模型调用前检查剩余预算；已有供应商 usage 记录复用，不能因取消/恢复把实际消耗记成零。
- 记录 taskId、traceId、commandId、节点、状态、耗时、重试原因、checkpoint 标识；不在运维日志输出健康描述、完整状态或密钥。
- state/interrupt 只包含该用户该任务数据；checkpoint 文件也含个人饮食信息，不能当普通缓存提交到仓库或对前端暴露完整内容。
- 任务到期时标记 EXPIRED，不自动保存；清理 checkpoint 前保留终态与 effect，保证旧确认不会复活任务。

## 9. 分阶段实施清单

### M0：基线与恢复能力验证

- 检查现有工作区和依赖版本，保存普通聊天、完整饮食预览、缺重量、手工保存的行为基线。
- 独立环境安装并锁定兼容版本，验证项目 Python 3.11 与 CI 3.13。
- 用真实持久文件搭最小图：interrupt → 退出进程 → 新进程恢复；验证节点重放与 async API 行为。
- 确认 Docker 持久卷、文件权限、优雅关闭，记录部署仅单实例的边界。
- 加 `AI_DIET_WORKFLOW_ENABLED`，默认 false；增加 checkpoint 路径配置和忽略规则。

出口：提供实际重启恢复证据；失败则停在此阶段处理兼容问题，不用内存模式替代。

### M1：饮食图与状态契约

- 新建 state、nodes、graph，注入现有 intent/food/model 服务。
- 实现补参、候选选择、修改、取消、确认中断；本阶段确认后先返回模拟保存结果，不进真实写库。
- 用 fake services 验证分支，冻结预览时间，确保非质量单位不被误换算。
- 增加多食物、未来计划、否定句与换话题用例；未来“准备吃”不能直接当已吃记录。

出口：不调用付费模型的节点测试通过，任务参数在补充后正确合并。

### M2：任务 API、事务与崩溃恢复

- 增加 ORM 与手写迁移；同步 `REQUIRED_SCHEMA_REVISION`，确保已有数据可升级。
- 实现任务归属、命令回执、版本 CAS、同用户活跃任务限制、执行锁。
- 保存节点复用 DietService，用永久 effect 与饮食记录同事务提交。
- 实现跨存储核对与修复，覆盖“业务已提交、checkpoint 未提交”和“响应丢失”。
- 对真实隔离 MySQL 做唯一键、并发、事务回滚测试；SQLite 单元测试不能替代这些证明。

出口：并发确认/重启重试只出现一个 recordId；其他用户查询/恢复为 404。

### M3：接入聊天与确认卡

- 先接新增任务 API，再接聊天分流；在旧 clarification 逻辑前交给新图。
- 同步升级 AiChatRequest、SSE action 与前端 task 卡，避免旧新保存路径混用。
- 刷新页面从服务端恢复待办；重试复用 requestId，冲突刷新版本。
- 通过功能开关只对指定演示账号启用；普通聊天与其他业务回归。

出口：从自然语言进入任务、补参、刷新、确认保存的浏览器闭环通过。

### M4：故障验收与发布记录

- 进行真实重启、连接中断、旧卡片、多标签页、锁失败、存储不可用和任务过期测试。
- 记录测试环境、数据隔离、实测耗时与模型调用数，不预填准确率或延迟提升百分比。
- 更新 README、实现状态、手工用例、图结构说明与旧设计冲突说明。
- 仅在验收通过后默认开启；保留旧流程作为新任务的回退入口。

## 10. 必须通过的验收用例

| 场景 | 预期 |
| --- | --- |
| 两个鸡蛋 → 100克 | 同一 taskId，保留午餐和鸡蛋，出现真实候选预览 |
| 100克 → 改成150克 | 预览版本增加；旧版本确认返回 409 |
| 多候选中选择 | 只能选择有效候选，结果使用食物库数据 |
| 未找到食物 | 继续等待修改，无虚构 foodItemId |
| 取消任务 | 不新增记录；取消重放无副作用 |
| 询问其他话题 | 不把新话题误当补参；任务仍可明确继续 |
| 刷新页面 | 从服务端恢复卡，不依赖浏览器旧缓存 |
| 等待时重启进程 | 新进程通过 saver 接续正确 interrupt |
| 重复 requestId | 相同摘要重放；不同摘要冲突 |
| 两个不同 confirm 并发 | 一个保存效果，不产生两条记录 |
| MySQL 提交后强制退出 | 重启查询得到原 recordId，checkpoint 可收敛 |
| checkpoint 写入后响应丢失 | 重试不消费下一个 interrupt、不重复落聊天消息 |
| 跨用户/修改 taskId | 返回 404，无图状态和候选泄露 |
| checkpoint/Redis 不可用 | 明确可恢复失败，不切内存继续宣称成功 |
| 任务超过有效期 | 不能保存；新任务不继承过期预览 |
| 普通问答、RAG、运动和手工保存 | 原链路与来源、反馈、配额行为无意外回归 |

建议新增测试：`test_diet_record_graph.py`、`test_ai_task_api.py`、`test_ai_task_recovery.py`、隔离 MySQL 并发/原子性集成测试，以及前端 task action/冲突/恢复测试。

执行命令以实际环境为准，原有根目录虚拟环境从 backend 中调用：

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest tests -m "not integration and not live" -q
# 隔离依赖启动后再运行 integration；不得指向开发/演示数据库。
cd ../frontend
node --test tests/*.test.mjs
npm run build
```

已有本机代理可能影响 127.0.0.1 测试；必要时仅在测试进程设置 NO_PROXY，不全局改网络配置。真实模型用例单独执行并记录实际消耗。

## 11. 回退与交付要求

- 发布前备份迁移目标库和 checkpoint 持久目录；不在失败后自动 downgrade 或清库。
- 功能关闭后停止接收新任务；已有待确认任务显示暂停提示，不转成旧直存卡，也不自动确认。需要恢复时使用兼容 graphVersion 的部署继续。
- 每个任务保存 graphVersion/state schemaVersion；变更等待节点或 interrupt 顺序时先处理旧任务，不能把新图无条件接到旧 checkpoint。
- 分阶段提交：依赖与配置、状态图、任务持久化/API、前端、故障验收。不要把本项目待清理代码删除混入本次改造。
- 交付物：实现代码、手写迁移、依赖锁定、配置样例、离线/集成结果、重启恢复证据、前端演示步骤、已知限制与回退说明。
- 完成标准：不是“安装了 LangGraph”，而是三件事真实成立——能接续补参、能跨进程恢复、确认重试不重复保存。

实施完成并验收后，才可使用简历描述：

> 基于 LangGraph 构建饮食记录状态流，利用条件路由、中断恢复与持久化检查点，实现缺参数追问、人工确认及任务恢复，并结合版本校验与事务幂等避免重复写入。
