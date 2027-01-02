"""第 4 天：趋势与达标率统计（工具 + 意图路由）与提醒到期判定。"""
from datetime import datetime, timedelta

import pytest

from app.access.auth import ensure_demo_user
from app.capabilities.tools.reminder import due_reminders, set_reminder
from app.capabilities.tools.trend import analyze_trends, trend_direction, trend_summary
from app.schemas import ChatRequest


def test_trend_direction_thresholds():
    assert trend_direction([150, 152, 142, 140], 3.0)[0] == "下降"
    assert trend_direction([140, 142, 152, 155], 3.0)[0] == "上升"
    assert trend_direction([145, 146, 144, 145], 3.0)[0] == "基本平稳"
    assert trend_direction([145], 3.0)[0] == "数据不足"
    # 差值绝对值小于阈值时判为基本平稳
    assert trend_direction([140, 141], 3.0)[0] == "基本平稳"
    # 差值方向：后段均值 - 前段均值
    assert trend_direction([140, 150], 3.0)[1] == 10.0


@pytest.mark.asyncio
async def test_analyze_bp_trend_and_control_rate(pipeline):
    uid = await ensure_demo_user()
    for sbp, dbp in [(152, 96), (158, 99), (136, 84), (132, 82)]:
        await pipeline.registry.call("save_metric", {"user_id": uid, "metric_type": "bp", "sbp": sbp, "dbp": dbp}, "t-trend", uid)

    data = await analyze_trends(uid, limit=12)
    bp = data["bp"]
    assert bp["has_data"] is True
    assert bp["stats"]["count"] == 4
    assert bp["stats"]["controlled_count"] == 2
    assert bp["stats"]["controlled_rate"] == 0.5
    assert bp["stats"]["streak_uncontrolled"] == 0
    assert bp["stats"]["trend"] == "下降"
    assert bp["stats"]["avg_sbp"] == 144.5
    text = bp["text"]
    assert "达标 2/4 次（50%）" in text
    assert "下降" in text
    assert "最近一次血压记录达标" in text
    assert [p["sbp"] for p in bp["series"]] == [152, 158, 136, 132]


@pytest.mark.asyncio
async def test_analyze_bp_streak_and_referral_hint(pipeline):
    uid = await ensure_demo_user()
    for sbp, dbp in [(132, 82), (136, 84), (150, 95), (155, 99)]:
        await pipeline.registry.call("save_metric", {"user_id": uid, "metric_type": "bp", "sbp": sbp, "dbp": dbp}, "t-streak", uid)

    bp = (await analyze_trends(uid))["bp"]
    assert bp["stats"]["streak_uncontrolled"] == 2
    assert bp["stats"]["trend"] == "上升"
    assert "连续 2 次血压未达标" in bp["text"]
    assert "2 周" in bp["text"]


@pytest.mark.asyncio
async def test_analyze_glucose_and_low_count(pipeline):
    uid = await ensure_demo_user()
    for value in [6.8, 7.4, 7.1]:
        await pipeline.registry.call(
            "save_metric", {"user_id": uid, "metric_type": "fasting_glucose", "value": value}, "t-glu", uid
        )
    await pipeline.registry.call(
        "save_metric", {"user_id": uid, "metric_type": "postprandial_glucose", "value": 8.2}, "t-glu2", uid
    )

    data = await analyze_trends(uid)
    fast = data["fasting_glucose"]
    assert fast["has_data"] is True
    assert fast["stats"]["count"] == 3
    assert fast["stats"]["controlled_count"] == 1  # 只有 6.8 落在 3.9~7.0
    assert "空腹血糖" in fast["text"] and "达标 1/3 次" in fast["text"]
    assert "连续 2 次空腹血糖未达标" in fast["text"]

    post = data["postprandial_glucose"]
    assert post["has_data"] is True and post["stats"]["count"] == 1
    assert post["stats"]["trend"] == "数据不足"
    assert "记录少于 2 次" in post["text"]


@pytest.mark.asyncio
async def test_trend_summary_without_records(pipeline):
    uid = await ensure_demo_user()
    res = await trend_summary(uid, "bp")
    assert res["ok"] is True and res["has_data"] is False
    assert "还没有血压记录" in res["summary"]


@pytest.mark.asyncio
async def test_trend_intent_routes_to_tool_and_citations(pipeline):
    uid = await ensure_demo_user()
    for sbp, dbp in [(152, 96), (134, 84)]:
        await pipeline.registry.call("save_metric", {"user_id": uid, "metric_type": "bp", "sbp": sbp, "dbp": dbp}, "t-pipe", uid)

    r = await pipeline.run(ChatRequest(question="我的血压最近趋势怎么样？", new_conversation=True), uid)
    assert r.intent == "trend_review"
    tools = [c["tool"] for c in r.tool_calls]
    assert tools[0] == "trend_summary" and "knowledge_search" in tools
    assert "达标 1/2 次" in r.answer
    assert "统计描述" in r.answer and "不构成诊断" in r.answer
    assert len(r.citations) >= 1
    assert r.guardrail.triggered is False
    assert len(r.steps) == 7


@pytest.mark.asyncio
async def test_metric_record_still_routes_to_tool_call(pipeline):
    """确保新增趋势意图不会抢走指标录入/判读类问句。"""
    uid = await ensure_demo_user()
    r = await pipeline.run(ChatRequest(question="我今天量了血压 155/95，需要多久随访一次？", new_conversation=True), uid)
    assert r.intent in ("tool_call", "report_assessment")
    assert "1级高血压" in r.answer


@pytest.mark.asyncio
async def test_due_reminders_detection(pipeline):
    uid = await ensure_demo_user()
    res = await set_reminder(uid, "氨氯地平", dose="1片", times="07:00", repeat_mode="daily")
    rid = res["reminders"][0]["id"]

    now = datetime.now()
    assert await due_reminders(uid, now=now) == []  # 下次提醒在将来，未到期
    future = now + timedelta(days=2)
    due = await due_reminders(uid, now=future)
    assert len(due) == 1
    assert due[0]["reminder_id"] == rid and due[0]["overdue_minutes"] > 0
