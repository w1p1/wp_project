# 接入真实大模型（DeepSeek / OpenAI 兼容）操作与验收

> 状态说明（如实记录）：云端生成分支 `capabilities/llm.py::_generate_cloud` 自第 1 天起已实现，
> 但截至第 4 天一直以 `MODEL_MODE=local` 离线运行，**尚未真实调用过外部大模型**。
> 本文件是接入步骤与验收口径，按此执行后 `answer_backend=cloud`、`/health` 的 `model_mode=cloud`。

## 0. 模型在系统里的位置

```
第1步 输入护栏 → 第2步 意图路由 → 第3步 检索/工具 → 第4步 结果校验
     → 第5步 提示词组装（prompts/system_prompt.md + 证据 + 规则结论）
     → 第6步 生成与护栏 ← 只有这一步调用大模型
     → 第7步 落库留痕
```

- 意图识别、检索、判级、随访、提醒、趋势统计、护栏**全部是确定性规则，不经过大模型**；
- 大模型只负责第 6 步把「证据片段 + 规则结论」组织成自然语言，并保留 `[n]` 引用；
- 因此护栏命中（急症/危急值/越界调药）时**不会调用大模型**，接入后仍由规则短路。

## 1. 切换步骤（Windows PowerShell）

```powershell
cd D:\biyeshixi1\chronic-qa-assistant

# 1) .env（已在 .gitignore，不会进仓库）
Copy-Item .env.example .env -Force
notepad .env
# 改两行：
#   MODEL_MODE=cloud
#   LLM_API_KEY=sk-你的DeepSeekKey
# 保持：LLM_BASE_URL=https://api.deepseek.com/v1   LLM_MODEL=deepseek-chat

# 2) 重建并启动（本次含 pipeline/schemas/index.html 改动，必须 --build）
docker compose up -d --build

# 3) 确认已切换
curl.exe -s http://localhost:8000/health
# 期望："model_mode":"cloud"；vector_store.mode=qdrant；rag_chunks=152
```

**Embedding 不要动**：`EMBEDDING_*` 留空即用本地 256 维特征哈希向量，检索与 Day 2 的评测数字保持不变；
一旦换成云端 embedding，维度变化会导致 Qdrant 集合重建，152 切片与检索消融结果全部作废。

## 2. 接入后的三项验收

### 2.1 云端联调冒烟（容器内执行，6 项自检）

```powershell
docker compose exec -T app python evals/cloud_smoke.py
# 期望：[cloud-smoke] 6/6 passed, model_mode=cloud, vector_mode=qdrant

# 把报告取回本地，用于提交
docker compose cp app:/app/evals/day5_cloud_smoke.json evals/day5_cloud_smoke.json
```

检查点：`model_mode=cloud`；知识问答 / 工具编排 / 趋势解读三类必须 `answer_backend=cloud` 且
`degraded=false`、带引用、正文 `[n]` 不越界、含「【AI生成内容】」与免责声明；
越界调药与急症必须 `answer_backend=rule`、工具 0 次；超纲与闲聊不调模型。

### 2.2 云端模式护栏回归（9 条）

```powershell
docker compose exec -T app python evals/guardrail_regression.py
docker compose cp app:/app/evals/day4_guardrail_regression.json evals/day4_guardrail_regression.json
# 期望：9/9 passed
```

护栏在第 1 步短路，两种模式判定应完全一致；该步骤同时验证「接入大模型后护栏没有被绕过」。

### 2.3 页面观察

打开 `http://localhost:8000`：

- 顶部状态栏：`云端模型`（不再是「离线降级模式」）；
- 任一条回答下方 meta 出现 `☁ 云端大模型`；七步轨迹第 6 步详情为「（后端：云端大模型）」；
- 回答正文带 `[n]` 引用编号，点击右栏引用卡片可核对原文。

## 3. 降级与排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `/health` 仍 `model_mode=local` | `.env` 没生效或容器没重建 | 确认 `.env` 在仓库根；`docker compose up -d` 重建后复查 |
| `answer_backend=local`、页面显示「离线降级模式（local）」 | 云端调用失败自动降级（401 无效 key、超时 8s、网络不通） | `docker compose logs --tail 50 app` 搜 `cloud llm failed` |
| `401 Unauthorized` | key 错误、余额不足或 base_url 不配对 | 核对 `LLM_API_KEY` 与 `LLM_BASE_URL=https://api.deepseek.com/v1`、`LLM_MODEL=deepseek-chat` |
| 回答超过 8 秒无响应后降级 | 默认 `LLM_TIMEOUT_SECONDS=8`，网络慢 | 可临时调大到 15（`.env` 改完 `up -d`） |
| 回答里出现 `[6]` 而只有 5 条引用 | 模型未遵守引用约束 | 记录失败样例；`cloud_smoke.py` 的 `markers_within_range` 会检出 |
| 答辩现场无网 | 云端不可用 | 保持 `restart: unless-stopped`，自动降级 local 照常出答案；或提前把 `MODEL_MODE` 改回 `local` |

## 4. 成本与安全

- 一次 30 题评测（每题约 1200 输入 + 500 输出 token）约几分钱到几毛钱，建议在 DeepSeek 后台设置消费上限；
- key 只写在本地 `.env`，不提交仓库、不截图、不发群；`/api/v1/prompt` 只返回提示词，不返回任何密钥；
- 提示词全文与调用参数（`temperature=0.2`、`max_tokens=800`）在 `capabilities/llm.py`，可评审。
