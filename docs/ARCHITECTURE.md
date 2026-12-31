# 架构说明：六层架构 / 七步数据流 / 代码映射

> 口径与《医疗AIGC应用开发项目开题指导.docx》完全一致；PPT 架构图须与本表一一对应，禁止「图里有、代码里没有」。

## 一、统一六层架构与代码目录

| 层 | 指导命名 | 本仓库目录 | 职责 |
|---|---|---|---|
| ① | 交互层 | `app/interaction/static/index.html` | 对话界面、演示用例、引用点开、七步轨迹、免责声明与 AI 显式标识 |
| ② | 接入层 | `app/main.py`、`app/schemas.py`、`app/access/` | FastAPI 路由、JWT/BCrypt、会话装载、trace_id、输入校验 |
| ③ | 编排层 | `app/orchestration/` | 七步流水线、意图路由、护栏（输入侧+输出侧）、工具白名单与调度 |
| ④ | 能力层 | `app/capabilities/`、`prompts/` | RAG 混合检索、Embedding/LLM 适配、13 个白名单业务工具、系统提示词全文 |
| ⑤ | 数据层 | `app/data/` | SQLite 八类业务表、Qdrant 向量库 REST 适配、离线向量降级 |
| ⑥ | 基础设施层 | `Dockerfile`、`docker-compose.yml`、`app/infra/`、`.env.example` | 容器编排、结构化日志、脱敏、环境变量与密钥管理 |

## 二、七步数据流（开题检查须按顺序讲）

| 步骤 | 名称 | 代码位置 | 关键动作 |
|---|---|---|---|
| 1 | 输入与会话装载 | `pipeline.py::run` + `guardrail.check_input_guardrail` + `access/session.py` + `orchestration/context.py` | 输入校验 → **输入侧护栏预检**（急症/危急值/越界调药即短路）→ 会话与档案装载 → **多轮上下文与指代消解**（`resolve_context` 产出 `effective_question`） |
| 2 | 意图识别与路由 | `orchestration/intent.py` | 至少四类：知识问答、工具调用、报告/指标评估、闲聊与越界；置信度 <0.6 追问澄清；对 `effective_question` 做分类 |
| 3 | 检索或工具执行 | `orchestration/tool_registry.py` + `capabilities/tools/` | 白名单工具（13 个）、参数三重校验、3s 超时重试 1 次、调用留痕；RAG 作为 `knowledge_search` 工具被调用；指标落库 + 随访计划落库 + 提醒设置/打卡/稍后/漏服/随访回填 |
| 4 | 结果校验 | `pipeline.py::run` 第 4 步 | 证据与引用编号一致性校验；无有效证据转拒答 |
| 5 | 提示词组装 | `capabilities/llm.py::load_system_prompt` | 注入 `prompts/system_prompt.md`（Git 版本 `v1.1.0-day3`）+ 证据片段 + 规则结论 |
| 6 | 生成与护栏 | `capabilities/llm.py` + `guardrail.check_output_guardrail` | cloud 模型或 local 离线组织；输出侧复核禁处方/调药表述；统一附加 AI 标识与免责声明 |
| 7 | 返回与留痕 | `pipeline.py::_finish` | 对话落库、trace_id 结构化日志、全链路 StepTrace 返回前端 |

## 三、三要素拼装关系（题 3 工具 Agent 型）

```
工具 Agent（orchestration/pipeline.py + tool_registry.py）
   ├── 知识库检索工具 knowledge_search  ← RAG（capabilities/rag.py + data/vector_store.py）
   └── 12 个业务工具：classify_bp / classify_glucose / check_critical / followup_rule /
                      get_reference_range / save_metric / set_reminder / create_followup_plan /
                      complete_followup / checkin_reminder / snooze_reminder / missed_reminders
```

主线多步演示：「我今天量了血压 155/95，需要多久随访一次？」
`classify_bp` → `check_critical` → `save_metric` → `followup_rule` → `create_followup_plan` → `get_reference_range` → `knowledge_search` → 生成与输出复核。

多轮主线演示（第 3 天）：
1️⃣「我今天量了血压 155/95，需要多久随访一次？」→ 判级 1 级、落库指标、生成 2 周随访计划，并提示可回复「好的，帮我设置提醒」；
2️⃣「那控制目标是多少？」→ 指代消解为「血压 控制目标是多少？」→ 知识检索带引用；
3️⃣「那每天吃多少盐合适？」→ 指代消解为「血压 每天吃多少盐合适？」→ 命中食盐 ≤6 g 指南依据；
4️⃣「好的，帮我设置提醒」→ 为最近待处理随访计划创建单次提醒；
5️⃣「帮我设置早上 7 点和晚上 7 点吃氨氯地平 1 片」→ `set_reminder` 生成 2 条每日提醒，可在左栏「已服药 / 稍后 15 分钟」操作。

## 四、降级策略

| 异常 | 自动降级 |
|---|---|
| Qdrant 不可用 | `VectorStore.mode=local`，切换 SQLite `kb_chunk.vector_json` + numpy 余弦检索 |
| 云端 Embedding 不可用 | 切换 256 维确定性特征哈希（`capabilities/embedding.py`） |
| 云端 LLM 不可用或未配置密钥 | 切换 `local` 确定性答案组织器，仅引用检索片段与规则结论 |
| 工具超时 | 3 秒重试 1 次，仍失败返回降级说明并保留 trace_id |

所有降级事件在 `/health` 与前端状态栏可见，且不会产生无引用的医学结论。

## 五、多轮上下文与工具生命周期（第 3 天）

### 5.1 指代消解规则（`orchestration/context.py`，确定性、可单测）

| 输入（上文主题） | 本轮问题 | effective_question | 说明 |
|---|---|---|---|
| 血压 155/95 | 那控制目标是多少？ | 血压 控制目标是多少？ | 承接词「那」+ 无领域词 → 补主题 |
| 空腹血糖 | 那控制目标是多少？ | 血糖 控制目标是多少？ | 上文病种为血糖 → 补血糖 |
| 血压 155/95 | 那每天吃多少盐合适？ | 血压 每天吃多少盐合适？ | 「盐」不在领域词表 → 补主题后命中 6 g 推荐 |
| 血压 155/95 | 那它多久随访一次？ | 血压 多久随访一次 | 指代词「那它」强制承接并去掉指代 |
| 空腹血糖 6.8 | 我刚才说错了，空腹血糖其实是 7.2 | 原文（含病种词不改写） | 标记 correction，走更正路径更新记录 |
| 任意 | 明天的股票怎么走？/ 食堂？ | 原文 | 超纲/离题句不做改写 |

### 5.2 指标更正口径

`save_metric(..., corrected=True)` 更新最近一条同类型 `metric_record`，`source='corrected'`，返回 `previous` 原记录；回答首句说明「已按你更正后的数值重新判读并更新最近一条记录（原记录 …）」，不新增重复记录。

### 5.3 提醒与随访生命周期

| 状态/动作 | 数据表 | 接口 / 工具 | 说明 |
|---|---|---|---|
| 创建提醒（多时间点） | `reminder`（每时间点一条） | `set_reminder` | 「早上7点和晚上7点」→ 07:00、19:00 两条；`repeat_mode` = daily / once |
| 同意设置随访提醒 | `reminder`（once） | `set_reminder(repeat_mode='once', start_date=随访日)` | 仅当存在待处理随访计划 |
| 打卡 | `reminder_log(action='checkin')` | `POST /api/v1/reminders/{id}/checkin` | 每日提醒顺延到下一次时刻；单次提醒置 done |
| 稍后 15 分钟 | `reminder_log(action='snooze')` | `POST /api/v1/reminders/{id}/snooze` | `next_time = now + 15min` |
| 漏服提示 | 查询逾期 `active` 提醒 | `GET /api/v1/reminders/missed` | 逾期 ≥3 天返回文案「不要自行加倍服药，建议咨询医生」 |
| 随访完成 | `followup_plan.status=done, result=达标/未达标` | `POST /api/v1/followups/{id}/complete` | 自动生成下一次计划：达标 3 个月、未达标 2 周 |
| 转诊提示 | 连续 2 次 `result=未达标` | 同上返回 `referral_tip` | 「连续2次随访未达标，建议转诊至上级医院…」 |
| 会话删除 | `message` + `conversation` | `DELETE /api/v1/conversations/{id}` | 显式级联删除并校验归属 |

新增接口一览：`GET /api/v1/followups`、`POST /api/v1/followups/{id}/complete`、`GET /api/v1/reminders`、`POST /api/v1/reminders/{id}/checkin`、`POST /api/v1/reminders/{id}/snooze`、`GET /api/v1/reminders/missed`、`GET /api/v1/metrics`、`DELETE /api/v1/conversations/{id}`；`/api/v1/stats` 增加提醒数、待处理随访数、指标数、平均响应时长。
