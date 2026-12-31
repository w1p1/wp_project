"""Day 3 多轮对话测试：多轮追问（≥3 轮）、指代消解、指标纠错、提醒多轮设置。"""
import pytest

from app.access.auth import ensure_demo_user
from app.data.db import get_conn
from app.schemas import ChatRequest


@pytest.mark.asyncio
async def test_three_round_followup_same_conversation(pipeline):
    uid = await ensure_demo_user()
    r1 = await pipeline.run(ChatRequest(question="我今天量了血压 155/95，需要多久随访一次？"), uid)
    conv = r1.conversation_id
    assert conv is not None
    assert "1级高血压" in r1.answer
    tools1 = [c["tool"] for c in r1.tool_calls]
    assert "classify_bp" in tools1 and "save_metric" in tools1
    assert "create_followup_plan" in tools1 and "followup_rule" in tools1
    assert "已记录本次指标" in r1.answer
    assert "好的，帮我设置提醒" in r1.answer

    # 第 2 轮：指代「那」承接上文血压主题
    r2 = await pipeline.run(ChatRequest(question="那控制目标是多少？", conversation_id=conv), uid)
    assert r2.conversation_id == conv
    assert r2.intent == "knowledge_qa"
    assert len(r2.citations) >= 1
    assert "<140/90" in r2.answer or "140/90" in r2.answer
    assert "指代消解" in r2.steps[0].detail
    assert "第2轮" in r2.steps[0].detail

    # 第 3 轮：无病种词、无领域词的追问，仍能承接血压主题并命中食盐推荐
    r3 = await pipeline.run(ChatRequest(question="那每天吃多少盐合适？", conversation_id=conv), uid)
    assert r3.conversation_id == conv
    assert len(r3.citations) >= 1
    assert "6 g" in r3.answer or "食盐" in r3.answer
    assert "指代消解" in r3.steps[0].detail
    assert "第3轮" in r3.steps[0].detail


@pytest.mark.asyncio
async def test_pronoun_resolution_glucose(pipeline):
    uid = await ensure_demo_user()
    r1 = await pipeline.run(ChatRequest(question="什么是空腹血糖？"), uid)
    assert r1.intent == "knowledge_qa"
    r2 = await pipeline.run(ChatRequest(question="那控制目标是多少？", conversation_id=r1.conversation_id), uid)
    assert r2.intent == "knowledge_qa"
    assert len(r2.citations) >= 1
    assert "4.4" in r2.answer and "7.0" in r2.answer
    assert "血糖" in r2.steps[0].detail and "指代消解" in r2.steps[0].detail


@pytest.mark.asyncio
async def test_metric_correction_updates_latest_record(pipeline):
    uid = await ensure_demo_user()
    r1 = await pipeline.run(ChatRequest(question="空腹血糖 6.8 算不算高？控制目标是多少？"), uid)
    assert "空腹血糖受损" in r1.answer

    r2 = await pipeline.run(
        ChatRequest(question="我刚才说错了，空腹血糖其实是 7.2", conversation_id=r1.conversation_id), uid
    )
    assert "已按你更正后的数值" in r2.answer
    assert "更新最近一条记录" in r2.answer
    assert "7.2" in r2.answer
    assert "达到糖尿病诊断切点" in r2.answer
    assert "原记录 6.8" in r2.answer

    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT COUNT(*) AS c FROM metric_record WHERE user_id = ? AND metric_type = 'fasting_glucose'", (uid,)
        )
        assert (await cur.fetchone())["c"] == 1  # 更正而不是新增
        cur = await conn.execute(
            "SELECT value, grade, source FROM metric_record WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,)
        )
        row = await cur.fetchone()
        assert row["value"] == 7.2
        assert "糖尿病诊断切点" in row["grade"]
        assert row["source"] == "corrected"


@pytest.mark.asyncio
async def test_reminder_consent_and_multi_times(pipeline):
    uid = await ensure_demo_user()
    r1 = await pipeline.run(ChatRequest(question="我今天量了血压 155/95，需要多久随访一次？"), uid)
    conv = r1.conversation_id

    # 用户同意为随访计划设置提醒
    r2 = await pipeline.run(ChatRequest(question="好的，帮我设置提醒", conversation_id=conv), uid)
    assert r2.intent == "tool_call"
    assert "set_reminder" in [c["tool"] for c in r2.tool_calls]
    assert "随访计划" in r2.answer and "复测" in r2.answer

    # 用户给出药名 + 两个时间点 → 生成两条用药提醒
    r3 = await pipeline.run(
        ChatRequest(question="帮我设置早上 7 点和晚上 7 点吃氨氯地平 1 片", conversation_id=conv), uid
    )
    assert r3.intent == "tool_call"
    assert "07:00" in r3.answer and "19:00" in r3.answer
    assert "共 2 条" in r3.answer

    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT drug_name, times, repeat_mode, status FROM reminder WHERE user_id = ? ORDER BY id", (uid,)
        )
        rows = [dict(r) for r in await cur.fetchall()]
    followup_rows = [r for r in rows if r["drug_name"] == "随访提醒"]
    drug_rows = [r for r in rows if r["drug_name"] == "氨氯地平"]
    assert len(followup_rows) == 1 and followup_rows[0]["repeat_mode"] == "once"
    assert len(drug_rows) == 2
    assert sorted(r["times"] for r in drug_rows) == ["07:00", "19:00"]


@pytest.mark.asyncio
async def test_invalid_metric_not_saved_nor_critical(pipeline):
    uid = await ensure_demo_user()
    r = await pipeline.run(ChatRequest(question="我的血压是 400/200"), uid)
    assert r.guardrail.triggered is False
    assert "数值超出合理范围" in r.answer
    assert "未写入记录" in r.answer
    async with get_conn() as conn:
        cur = await conn.execute("SELECT COUNT(*) AS c FROM metric_record WHERE user_id = ?", (uid,))
        assert (await cur.fetchone())["c"] == 0
