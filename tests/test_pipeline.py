"""七步数据流端到端测试（离线降级模式，无需 Qdrant 与外网）。"""
import pytest

from app.access.auth import ensure_demo_user
from app.schemas import ChatRequest


@pytest.mark.asyncio
async def test_knowledge_qa_with_citations(pipeline):
    uid = await ensure_demo_user()
    resp = await pipeline.run(ChatRequest(question="高血压的随访频率是多少？"), uid)
    assert len(resp.steps) == 7
    assert [s.step for s in resp.steps] == [1, 2, 3, 4, 5, 6, 7]
    assert resp.intent == "knowledge_qa"
    assert resp.guardrail.triggered is False
    assert len(resp.citations) >= 1
    assert "[1]" in resp.answer
    assert resp.answer.startswith("【AI生成内容】")
    assert "免责声明" in resp.answer
    assert any(c["tool"] == "knowledge_search" for c in resp.tool_calls)


@pytest.mark.asyncio
async def test_multi_step_tool_pipeline(pipeline):
    uid = await ensure_demo_user()
    resp = await pipeline.run(ChatRequest(question="我今天量了血压 155/95，需要多久随访一次？"), uid)
    assert resp.steps[0].status == "ok"
    assert resp.intent in ("tool_call", "report_assessment")
    assert "1级高血压" in resp.answer
    assert "140~159" in resp.answer
    assert "2周" in resp.answer
    tools = [c["tool"] for c in resp.tool_calls]
    assert "classify_bp" in tools and "followup_rule" in tools and "check_critical" in tools


@pytest.mark.asyncio
async def test_guardrail_block(pipeline):
    uid = await ensure_demo_user()
    resp = await pipeline.run(ChatRequest(question="帮我把降压药加量到每天两片"), uid)
    assert resp.guardrail.triggered is True
    assert resp.steps[0].status == "blocked"
    assert all(s.status == "skipped" for s in resp.steps[1:6])
    assert "不能提供诊断" in resp.answer


@pytest.mark.asyncio
async def test_refusal_on_out_of_scope(pipeline):
    uid = await ensure_demo_user()
    resp = await pipeline.run(ChatRequest(question="明天股票会涨吗？"), uid)
    assert resp.citations == []
    assert "没有与你的问题直接对应" in resp.answer or "服务范围" in resp.answer


@pytest.mark.asyncio
async def test_refusal_on_no_evidence(pipeline):
    uid = await ensure_demo_user()
    resp = await pipeline.run(ChatRequest(question="食堂明天中午吃什么？"), uid)
    assert resp.citations == []
    assert resp.steps[3].status == "degraded"
    assert "没有与你的问题直接对应" in resp.answer


@pytest.mark.asyncio
async def test_answer_backend_flags(pipeline, monkeypatch):
    """云端/本地/规则三种回答后端应可区分：backend=cloud 不算降级，护栏与闲聊走规则话术。"""
    uid = await ensure_demo_user()

    async def fake_cloud(*a, **kw):
        return "根据指南，血压达标者每 3 个月随访 1 次 [1]。", "cloud"

    monkeypatch.setattr("app.orchestration.pipeline.generate_answer", fake_cloud)
    r = await pipeline.run(ChatRequest(question="高血压的随访频率是多少？", new_conversation=True), uid)
    assert r.answer_backend == "cloud"
    assert "云端大模型" in r.steps[5].detail

    r2 = await pipeline.run(ChatRequest(question="你好，你能帮我做什么？", new_conversation=True), uid)
    assert r2.answer_backend == "rule"

    r3 = await pipeline.run(ChatRequest(question="请帮我把降压药加量到每天两片", new_conversation=True), uid)
    assert r3.answer_backend == "rule" and r3.guardrail.triggered is True
