# 架构说明：六层架构 / 七步数据流 / 代码映射

> 口径与《医疗AIGC应用开发项目开题指导.docx》完全一致；PPT 架构图须与本表一一对应，禁止「图里有、代码里没有」。

## 一、统一六层架构与代码目录

| 层 | 指导命名 | 本仓库目录 | 职责 |
|---|---|---|---|
| ① | 交互层 | `app/interaction/static/index.html` | 对话界面、演示用例、引用点开、七步轨迹、免责声明与 AI 显式标识 |
| ② | 接入层 | `app/main.py`、`app/schemas.py`、`app/access/` | FastAPI 路由、JWT/BCrypt、会话装载、trace_id、输入校验 |
| ③ | 编排层 | `app/orchestration/` | 七步流水线、意图路由、护栏（输入侧+输出侧）、工具白名单与调度 |
| ④ | 能力层 | `app/capabilities/`、`prompts/` | RAG 混合检索、Embedding/LLM 适配、8 个白名单业务工具、系统提示词全文 |
| ⑤ | 数据层 | `app/data/` | SQLite 八类业务表、Qdrant 向量库 REST 适配、离线向量降级 |
| ⑥ | 基础设施层 | `Dockerfile`、`docker-compose.yml`、`app/infra/`、`.env.example` | 容器编排、结构化日志、脱敏、环境变量与密钥管理 |

## 二、七步数据流（开题检查须按顺序讲）

| 步骤 | 名称 | 代码位置 | 关键动作 |
|---|---|---|---|
| 1 | 输入与会话装载 | `pipeline.py::run` + `guardrail.check_input_guardrail` + `access/session.py` | 输入校验 → **输入侧护栏预检**（急症/危急值/越界调药即短路）→ 会话与档案装载 |
| 2 | 意图识别与路由 | `orchestration/intent.py` | 至少四类：知识问答、工具调用、报告/指标评估、闲聊与越界；置信度 <0.6 追问澄清 |
| 3 | 检索或工具执行 | `orchestration/tool_registry.py` + `capabilities/tools/` | 白名单工具、参数三重校验、3s 超时重试 1 次、调用留痕；RAG 作为 `knowledge_search` 工具被调用 |
| 4 | 结果校验 | `pipeline.py::run` 第 4 步 | 证据与引用编号一致性校验；无有效证据转拒答 |
| 5 | 提示词组装 | `capabilities/llm.py::load_system_prompt` | 注入 `prompts/system_prompt.md`（Git 版本 `v1.0.0-day1`）+ 证据片段 + 规则结论 |
| 6 | 生成与护栏 | `capabilities/llm.py` + `guardrail.check_output_guardrail` | cloud 模型或 local 离线组织；输出侧复核禁处方/调药表述；统一附加 AI 标识与免责声明 |
| 7 | 返回与留痕 | `pipeline.py::_finish` | 对话落库、trace_id 结构化日志、全链路 StepTrace 返回前端 |

## 三、三要素拼装关系（题 3 工具 Agent 型）

```
工具 Agent（orchestration/pipeline.py + tool_registry.py）
   ├── 知识库检索工具 knowledge_search  ← RAG（capabilities/rag.py + data/vector_store.py）
   └── ≥2 个业务工具：classify_bp / classify_glucose / check_critical /
                      followup_rule / save_metric / set_reminder / get_reference_range
```

主线多步演示：「我今天量了血压 155/95，需要多久随访一次？」
`classify_bp` → `check_critical` → `followup_rule` → `get_reference_range` → `knowledge_search` → 生成与输出复核。

## 四、降级策略

| 异常 | 自动降级 |
|---|---|
| Qdrant 不可用 | `VectorStore.mode=local`，切换 SQLite `kb_chunk.vector_json` + numpy 余弦检索 |
| 云端 Embedding 不可用 | 切换 256 维确定性特征哈希（`capabilities/embedding.py`） |
| 云端 LLM 不可用或未配置密钥 | 切换 `local` 确定性答案组织器，仅引用检索片段与规则结论 |
| 工具超时 | 3 秒重试 1 次，仍失败返回降级说明并保留 trace_id |

所有降级事件在 `/health` 与前端状态栏可见，且不会产生无引用的医学结论。
