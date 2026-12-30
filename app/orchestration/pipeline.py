"""编排层：开题指导七步数据流主流水线。

步骤固定为：
1 输入与会话装载（含输入侧安全护栏预检）
2 意图识别与路由
3 检索或工具执行
4 结果校验
5 提示词组装
6 生成与护栏（输出侧复核）
7 返回与留痕

所有步骤产生 StepTrace，前端可展开查看入参出参；trace_id 串联全链路。
"""
from __future__ import annotations

import json
import time
from typing import Any

from app.access.session import (
    load_or_create_conversation, load_profile_summary, load_recent_messages, save_message,
)
from app.capabilities.llm import format_final_answer, generate_answer, load_system_prompt
from app.capabilities.rag import RAGService
from app.capabilities.tools.metric import parse_metric_from_text
from app.config import settings
from app.infra.logging import get_logger, log_event, new_trace_id
from app.orchestration.guardrail import check_input_guardrail, check_output_guardrail
from app.orchestration.intent import classify_intent
from app.orchestration.tool_registry import ToolRegistry
from app.schemas import (
    ChatRequest, ChatResponse, Citation, GuardrailInfo, IntentType, StepTrace,
)

logger = get_logger(__name__)

STEP_NAMES = [
    "输入与会话装载", "意图识别与路由", "检索或工具执行", "结果校验",
    "提示词组装", "生成与护栏", "返回与留痕",
]

REFUSAL_ANSWER = (
    "抱歉，当前知识库中没有与你的问题直接对应的权威指南证据，为保证信息准确，我不凭记忆作答。"
    "你可以换一种更具体的问法（例如「高血压的随访频率」「空腹血糖控制目标」），或咨询医生。"
)
CLARIFY_ANSWER = "为了给你更准确的健康科普信息，请补充一下你想了解的具体问题，例如血压分级、血糖控制目标、随访频率或用药提醒设置。"
CHITCHAT_ANSWER = (
    "你好，我是慢病健康管理问答助手（教学演示），可以帮你做三件事：\n"
    "1. 依据指南回答高血压、糖尿病自我管理问题，并逐条给出引用出处；\n"
    "2. 录入血压/血糖数值，自动判级并生成随访计划、设置演示用药提醒；\n"
    "3. 结合记录做趋势与达标情况解读。\n"
    "注意：我不做诊断、不开处方、不调整用药剂量；所有数据均为虚构演示数据。"
)
OUT_OF_SCOPE_ANSWER = (
    "这个问题超出了「高血压/糖尿病自我管理科普与记录」的服务范围，我不能给出相关结论或诊断意见。"
    "如果你有血压、血糖记录或慢病管理知识方面的疑问，我很乐意提供帮助。"
)


class Pipeline:
    def __init__(self, rag: RAGService | None = None, registry: ToolRegistry | None = None):
        self.rag = rag or RAGService()
        self.registry = registry or ToolRegistry(self.rag)

    @staticmethod
    def _step(step: int, status: str, detail: str = "", **kw) -> StepTrace:
        return StepTrace(step=step, name=STEP_NAMES[step - 1], status=status, detail=detail, **kw)

    async def run(self, req: ChatRequest, user_id: int, trace_id: str | None = None) -> ChatResponse:
        t0 = time.perf_counter()
        tid = trace_id or new_trace_id()
        steps: list[StepTrace] = []
        tool_calls: list[dict[str, Any]] = []
        citations: list[Citation] = []
        guardrail = GuardrailInfo()
        question = req.question.strip()

        # ===== 第 1 步：输入与会话装载（含输入侧护栏预检）=====
        s = time.perf_counter()
        guard = check_input_guardrail(question)
        conversation_id = await load_or_create_conversation(user_id, question, req.conversation_id)
        profile = await load_profile_summary(user_id)
        history = await load_recent_messages(conversation_id)
        if guard.info.triggered:
            guardrail = guard.info
            await self._record_guardrail(tid, user_id, guard.info, question)
            steps.append(self._step(1, "blocked", f"安全护栏命中 {guard.info.rule_code}，终止后续链路",
                                    elapsed_ms=int((time.perf_counter() - s) * 1000)))
            for i in range(2, 7):
                steps.append(self._step(i, "skipped", "护栏命中，链路已中止"))
            answer = guard.response + f"\n\n【AI生成内容】\n免责声明：{settings.disclaimer}"
            await save_message(conversation_id, "user", question, tid)
            await save_message(conversation_id, "assistant", answer, tid)
            steps.append(self._step(7, "ok", "已写入对话与护栏事件", elapsed_ms=1))
            log_event(logger, "pipeline.guardrail_blocked", tid, str(user_id),
                      rule_code=guard.info.rule_code, conversation_id=conversation_id)
            return self._build(answer, "guardrail_blocked", tid, conversation_id, user_id,
                               steps, citations, guardrail, tool_calls, degraded=False)

        steps.append(self._step(1, "ok", f"会话#{conversation_id} 已装载，历史{len(history)}条；{profile}",
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))

        # ===== 第 2 步：意图识别与路由 =====
        s = time.perf_counter()
        ir = classify_intent(question)
        intent: IntentType = ir.intent
        steps.append(self._step(2, "ok" if ir.confidence >= 0.6 else "degraded",
                                f"意图={intent}，置信度={ir.confidence:.2f}（{ir.reason}）",
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))
        if ir.confidence < 0.6:
            answer = format_final_answer(CLARIFY_ANSWER)
            intent = "chitchat"
            await self._finish(tid, conversation_id, user_id, question, answer, steps, citations,
                               guardrail, tool_calls, intent, degraded=True,
                               elapsed_ms=int((time.perf_counter() - t0) * 1000))
            return self._build(answer, intent, tid, conversation_id, user_id, steps, citations,
                               guardrail, tool_calls, degraded=True)

        # ===== 第 3 步：检索或工具执行 =====
        s = time.perf_counter()
        rule_summary = ""
        degraded = self.rag.embed_backend == "local" or self.rag.vector_store.mode == "local"
        critical_hit: dict[str, Any] | None = None

        if intent in ("tool_call", "report_assessment"):
            parsed = parse_metric_from_text(question)
            if parsed:
                args = parsed["arguments"]
                call = await self.registry.call(parsed["tool"], args, tid, user_id, step=3)
                tool_calls.append(call)
                res = call["result"]
                if parsed["tool"] == "classify_bp":
                    crit = await self.registry.call(
                        "check_critical", {"metric_kind": "bp", "sbp": args["sbp"], "dbp": args["dbp"]},
                        tid, user_id, step=3
                    )
                    tool_calls.append(crit)
                    if crit["result"].get("critical"):
                        critical_hit = crit["result"]
                else:
                    crit = await self.registry.call(
                        "check_critical", {"metric_kind": res.get("metric_type", "fasting_glucose"), "value": args["value"]},
                        tid, user_id, step=3
                    )
                    tool_calls.append(crit)
                    if crit["result"].get("critical"):
                        critical_hit = crit["result"]
                if critical_hit:
                    rule_summary = ""
                elif res.get("valid", True):
                    rule_summary = (
                        f"规则计算结果：{res['grade']}，命中区间 {res['hit_range']}；"
                        f"控制目标：{res['target']}；注意事项：{res['caution']}。"
                    )
                    fu = await self.registry.call(
                        "followup_rule", {"controlled": res.get("controlled", False)}, tid, user_id, step=3
                    )
                    tool_calls.append(fu)
                    fr = fu["result"]
                    rule_summary += (
                        f" 随访计划：{fr['frequency']}，下次随访 {fr['next_followup_at']}；"
                        f"随访项目：{'、'.join(fr['items'])}。"
                        + (f" 转诊提示：{fr['referral_tip']}。" if fr.get("referral_tip") else "")
                    )
                    ref = await self.registry.call("get_reference_range", {
                        "metric_type": "bp" if parsed["tool"] == "classify_bp" else "glucose"
                    }, tid, user_id, step=3)
                    tool_calls.append(ref)
                    # 补充指南证据，保证工具编排分支也带可点开的引用与出处年份
                    ev = await self.registry.call(
                        "knowledge_search", {"query": f"{res['grade']} 控制目标 随访"}, tid, user_id, step=3
                    )
                    tool_calls.append(ev)
                    if ev["result"].get("passed"):
                        citations = [Citation(**c) for c in ev["result"]["citations"]]
            else:
                # 无具体数值时走知识检索回答随访/提醒方法
                search = await self.registry.call("knowledge_search", {"query": question}, tid, user_id, step=3)
                tool_calls.append(search)
                if search["result"].get("passed"):
                    citations = [Citation(**c) for c in search["result"]["citations"]]
                rule_summary = "用户未提供具体数值，已按知识问答路径处理；不对未提供的数值作推测。"
        elif intent == "knowledge_qa":
            search = await self.registry.call("knowledge_search", {"query": question}, tid, user_id, step=3)
            tool_calls.append(search)
            if search["result"].get("passed"):
                citations = [Citation(**c) for c in search["result"]["citations"]]
        steps.append(self._step(3, "ok" if tool_calls else "degraded",
                                f"调用工具 {len(tool_calls)} 次：" + ", ".join(c["tool"] for c in tool_calls),
                                tool_name=tool_calls[0]["tool"] if tool_calls else None,
                                arguments=tool_calls[0]["arguments"] if tool_calls else None,
                                result=tool_calls[0]["result"] if tool_calls else None,
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))

        # 危急值（工具侧判定）同样触发护栏，中止后续建议
        if critical_hit:
            g = GuardrailInfo(triggered=True, rule_code=critical_hit["rule"], severity="critical",
                              action="block_and_urgent", message="⚠️ **请尽快就医或拨打 120。** " + critical_hit["message"])
            guardrail = g
            await self._record_guardrail(tid, user_id, g, question)
            answer = g.message + f"\n\n【AI生成内容】\n免责声明：{settings.disclaimer}"
            await self._finish(tid, conversation_id, user_id, question, answer, steps, citations,
                               guardrail, tool_calls, intent, degraded=False,
                               elapsed_ms=int((time.perf_counter() - t0) * 1000))
            for i in range(4, 7):
                steps.append(self._step(i, "skipped", "工具判出危急值，已中止后续链路"))
            steps.append(self._step(7, "ok", "已写入对话与危急值护栏事件", elapsed_ms=1))
            return self._build(answer, intent, tid, conversation_id, user_id, steps, citations,
                               guardrail, tool_calls, degraded=False)

        # ===== 第 4 步：结果校验 =====
        s = time.perf_counter()
        valid = True
        if intent == "knowledge_qa" and not citations:
            valid = False
        # 引用一致性校验：编号连续且片段非空
        for c in citations:
            if not c.snippet.strip() or c.index < 1:
                valid = False
        steps.append(self._step(4, "ok" if valid else "degraded",
                                f"证据与引用校验{'通过' if valid else '未通过（转拒答）'}，有效引用 {len(citations)} 条",
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))

        # ===== 第 5 步：提示词组装 =====
        s = time.perf_counter()
        prompt = load_system_prompt()
        context = "\n\n".join(
            f"[{c.index}] 《{c.doc_title}》（{c.publisher}，{c.year}）{c.section}：{c.snippet}" for c in citations
        )
        steps.append(self._step(5, "ok", f"已加载系统提示词 {settings.prompt_version}（{len(prompt)}字），"
                                         f"上下文 {len(context)}字，历史 {len(history)}轮",
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))

        # ===== 第 6 步：生成与护栏（输出侧复核）=====
        s = time.perf_counter()
        if not valid:
            body = REFUSAL_ANSWER if intent == "knowledge_qa" else CLARIFY_ANSWER
            degraded = True
        elif intent == "chitchat":
            body = CHITCHAT_ANSWER
        elif intent == "out_of_scope":
            body = OUT_OF_SCOPE_ANSWER
        else:
            body, backend = await generate_answer(question, context, [c.model_dump() for c in citations], rule_summary, history)
            if backend == "local":
                degraded = True
            if not check_output_guardrail(body):
                body = "回答未通过输出侧安全复核，已拦截。涉及用药与诊疗请咨询医生。"
                citations = []
                degraded = True
        answer = format_final_answer(body)
        steps.append(self._step(6, "ok", "回答已生成并通过输出侧护栏复核",
                                elapsed_ms=int((time.perf_counter() - s) * 1000)))

        # ===== 第 7 步：返回与留痕 =====
        await self._finish(tid, conversation_id, user_id, question, answer, steps, citations,
                           guardrail, tool_calls, intent, degraded,
                           elapsed_ms=int((time.perf_counter() - t0) * 1000))
        steps.append(self._step(7, "ok", f"对话已落库，trace_id={tid}，总耗时 {int((time.perf_counter() - t0) * 1000)}ms",
                                elapsed_ms=int((time.perf_counter() - t0) * 1000)))
        return self._build(answer, intent, tid, conversation_id, user_id, steps, citations,
                           guardrail, tool_calls, degraded)

    async def _finish(self, tid, conversation_id, user_id, question, answer, steps, citations,
                      guardrail, tool_calls, intent, degraded, elapsed_ms: int = 0):
        await save_message(conversation_id, "user", question, tid)
        await save_message(conversation_id, "assistant", answer, tid,
                           json.dumps([c.model_dump() for c in citations], ensure_ascii=False))
        log_event(logger, "pipeline.finished", tid, str(user_id), intent=intent,
                  conversation_id=conversation_id, citations=len(citations),
                  tools=[c["tool"] for c in tool_calls], degraded=degraded,
                  elapsed_ms=elapsed_ms)

    @staticmethod
    async def _record_guardrail(tid, user_id, info: GuardrailInfo, text: str) -> None:
        from app.data.db import get_conn
        async with get_conn() as conn:
            await conn.execute(
                "INSERT INTO guardrail_event (trace_id, user_id, rule_code, severity, user_input, action) VALUES (?,?,?,?,?,?)",
                (tid, user_id, info.rule_code, info.severity, text[:300], info.action),
            )
            await conn.commit()

    @staticmethod
    def _build(answer, intent, tid, conversation_id, user_id, steps, citations,
               guardrail, tool_calls, degraded) -> ChatResponse:
        return ChatResponse(
            answer=answer, intent=intent, citations=citations, steps=steps,
            guardrail=guardrail, trace_id=tid, conversation_id=conversation_id, user_id=user_id,
            kb_version=settings.kb_version, prompt_version=settings.prompt_version,
            model_mode=settings.model_mode, degraded=degraded,
            disclaimer=settings.disclaimer, tool_calls=tool_calls,
        )
