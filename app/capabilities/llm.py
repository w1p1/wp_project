"""能力层：模型适配。

cloud：OpenAI 兼容 chat/completions（需 LLM_API_KEY）；
local：离线确定性答案组织器，只使用检索片段与规则结论，保证引用一致性与零外网冷启动。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from app.config import BASE_DIR, settings
from app.infra.logging import get_logger

logger = get_logger(__name__)


def load_system_prompt() -> str:
    path = BASE_DIR / "prompts" / "system_prompt.md"
    return path.read_text(encoding="utf-8") if path.exists() else "你是慢病健康管理问答助手（教学演示），不得诊断或调药。"


async def generate_answer(
    question: str,
    context: str,
    citations: list[dict[str, Any]],
    rule_summary: str = "",
    history: list[dict[str, str]] | None = None,
) -> tuple[str, str]:
    """返回 (answer_body, backend_name)。不附加 AI 标识与免责声明，由编排层统一补齐。"""
    if settings.cloud_llm_enabled:
        try:
            return await _generate_cloud(question, context, citations, rule_summary, history or []), "cloud"
        except Exception as exc:  # noqa: BLE001
            logger.warning("cloud llm failed -> local fallback: %s", exc)
    return _generate_local(question, context, citations, rule_summary), "local"


async def _generate_cloud(question, context, citations, rule_summary, history) -> str:
    messages = [
        {"role": "system", "content": load_system_prompt()},
    ]
    for h in history[-4:]:
        messages.append({"role": h["role"], "content": h["content"]})
    user_content = (
        f"用户问题：{question}\n\n"
        f"检索证据片段（仅可依据这些片段作答，逐条标注[n]）：\n{context or '（无可用证据，必须拒答）'}\n\n"
        f"确定性规则计算结果（可直接引用，不得改动数值）：\n{rule_summary or '（无）'}\n\n"
        "请按系统提示词输出结论与参考出处，不要重复输出免责声明与AI标识。"
    )
    messages.append({"role": "user", "content": user_content})
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 800,
    }
    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        r = await client.post(
            f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json=payload,
        )
        r.raise_for_status()
        return str(r.json()["choices"][0]["message"]["content"]).strip()


def _generate_local(question: str, context: str, citations: list[dict[str, Any]], rule_summary: str) -> str:
    """离线确定性生成：从命中证据中抽取与问题最相关的 1~2 个陈述句，保留 [n] 编号，杜绝幻觉。"""
    parts: list[str] = []
    if rule_summary:
        parts.append(rule_summary)
    if citations:
        lines = [seg.strip() for seg in context.split("\n\n") if seg.strip()][:len(citations)]
        q_words = set(re.findall(r"[\u4e00-\u9fff]{2,3}", question or ""))
        q_nums = set(re.findall(r"\d+(?:\.\d+)?", question or ""))
        scored: list[tuple[float, int, str]] = []
        for idx, line in enumerate(lines, start=1):
            body = line.split("：", 1)[1] if "：" in line else line
            for raw in re.split(r"(?<=[。；;])", body):
                sent = raw.strip()
                if len(sent) < 12 or sent.endswith("？") or "?" in sent:
                    continue
                hit = sum(1 for w in q_words if w in sent) / max(len(q_words), 1)
                num_bonus = 0.25 * sum(1 for n in q_nums if n in sent)
                scored.append((hit + num_bonus, idx, sent))
        if not scored:
            scored = [(0.0, i + 1, (l.split("：", 1)[1] if "：" in l else l).split("。")[0].strip() + "。")
                      for i, l in enumerate(lines)]
        scored.sort(key=lambda x: x[0], reverse=True)
        chosen = [(scored[0][1], scored[0][2])]
        # 次高句若相关度足够且来自不同证据片段，一并展示以补充完整结论
        for score, idx, sent in scored[1:]:
            if score >= max(0.25, scored[0][0] * 0.65) and idx != chosen[0][0]:
                chosen.append((idx, sent))
                break
        for idx, sent in sorted(chosen):
            parts.append(f"根据指南，{sent} [{idx}]")
        used = {idx for idx, _ in chosen}
        rest = [str(c["index"]) for c in citations if c["index"] not in used]
        if rest:
            parts.append(f"更多依据见 [{', '.join(rest)}]。")
    if not parts:
        return "当前知识库中没有与你的问题直接相关的权威证据，暂不能给出可靠回答。请换个问法，或咨询医生。"
    if citations:
        parts.append("\n参考出处：")
        for c in citations:
            meta = "，".join(x for x in (c.get("publisher"), str(c.get("year"))) if x)
            parts.append(f"[{c['index']}] 《{c['doc_title']}》{('（' + meta + '）') if meta else ''}，{c.get('source','')}（{c.get('license','')}）")
    return "\n".join(parts)


def format_final_answer(body: str) -> str:
    """统一附加 AI 显式标识与免责声明（开题指导 1.4 / 医疗 AI 合规）。"""
    text = body.strip()
    if text.startswith("【AI生成内容】"):
        text = text[len("【AI生成内容】"):].strip()
    return f"【AI生成内容】\n{text}\n\n免责声明：{settings.disclaimer}"
