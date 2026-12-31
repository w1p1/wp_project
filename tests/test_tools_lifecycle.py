"""Day 3 业务工具生命周期测试：提醒打卡、稍后提醒、漏服提示、随访完成顺延/转诊、会话删除。"""
from datetime import datetime, timedelta

import pytest

from app.access.auth import ensure_demo_user
from app.access.session import delete_conversation, list_conversations
from app.capabilities.tools.followup import (
    complete_followup, create_followup_plan, latest_pending_plan, list_followups,
)
from app.capabilities.tools.reminder import (
    checkin_reminder, list_metrics, missed_reminders, save_metric, set_reminder, snooze_reminder,
)
from app.data.db import get_conn
from app.schemas import ChatRequest


@pytest.mark.asyncio
async def test_reminder_checkin_and_snooze(pipeline):
    uid = await ensure_demo_user()
    r = await set_reminder(uid, "氨氯地平", "1片", "07:00,19:00")
    assert r["count"] == 2
    rid = r["reminder_ids"][0]

    now = datetime(2026, 1, 1, 7, 5, 0)
    res = await checkin_reminder(uid, rid, now=now)
    assert res["ok"] is True and res["status"] == "active"
    assert res["next_time"] == "2026-01-02 07:00:00"  # 每日提醒顺延到次日同一时刻

    s = await snooze_reminder(uid, rid, 15, now=now)
    assert s["ok"] is True and s["minutes"] == 15
    assert s["next_time"] == (now + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")

    async with get_conn() as conn:
        cur = await conn.execute("SELECT action FROM reminder_log WHERE reminder_id = ? ORDER BY id", (rid,))
        actions = [row["action"] for row in await cur.fetchall()]
    assert actions == ["checkin", "snooze"]

    # 单次提醒（随访提醒）打卡后直接完成
    once = await set_reminder(uid, "随访提醒", "复测", "09:00", repeat_mode="once", start_date="2030-01-01")
    rid_once = once["reminder_ids"][0]
    done = await checkin_reminder(uid, rid_once, now=now)
    assert done["ok"] is True and done["status"] == "done" and done["next_time"] is None
    again = await checkin_reminder(uid, rid_once, now=now)
    assert again["ok"] is False and "已完成" in again["error"]


@pytest.mark.asyncio
async def test_missed_reminder_alert_after_three_days(pipeline):
    uid = await ensure_demo_user()
    r = await set_reminder(uid, "氨氯地平", "1片", "08:00")
    rid = r["reminder_ids"][0]
    now = datetime.now()
    four_days_ago = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
    async with get_conn() as conn:
        await conn.execute("UPDATE reminder SET next_time = ? WHERE id = ?", (four_days_ago, rid))
        await conn.commit()

    m = await missed_reminders(uid, now=now)
    assert m["alert"] is True
    assert m["max_overdue_days"] >= 3
    assert any(i["reminder_id"] == rid for i in m["items"])
    assert "未完成用药打卡" in m["message"] and "咨询医生" in m["message"]

    # 打卡后不再属于逾期未处理
    await checkin_reminder(uid, rid, now=now)
    m2 = await missed_reminders(uid, now=now)
    assert all(i["reminder_id"] != rid for i in m2["items"])


@pytest.mark.asyncio
async def test_followup_complete_extends_and_refers(pipeline):
    uid = await ensure_demo_user()
    plan = await create_followup_plan(uid, controlled=False, condition="高血压")
    pid = plan["plan_id"]
    assert "2周" in plan["frequency"]

    first = await complete_followup(uid, pid, achieved=False, note="家庭自测仍偏高")
    assert first["completed"] is True
    assert first["result"] == "未达标"
    assert first["consecutive_uncontrolled"] == 1
    assert first["next_plan_id"] != pid
    assert first["next_followup_at"]

    # 第二次仍未达标 → 连续 2 次未达标 → 转诊提示
    second = await complete_followup(uid, first["next_plan_id"], achieved=False)
    assert second["completed"] is True
    assert second["consecutive_uncontrolled"] == 2
    assert "连续2次" in second["referral_tip"]
    assert "转诊" in second["message"]

    # 重复回填被拒绝
    dup = await complete_followup(uid, pid, achieved=True)
    assert dup["completed"] is False

    plans = await list_followups(uid)
    assert sum(1 for p in plans if p["status"] == "done") == 2
    pending = await latest_pending_plan(uid)
    assert pending and pending["status"] == "pending"

    # 达标回填 → 下次随访顺延 3 个月
    third = await complete_followup(uid, pending["id"], achieved=True)
    assert "3个月" in third["frequency"]
    assert third["consecutive_uncontrolled"] == 0


@pytest.mark.asyncio
async def test_metric_correction_and_list(pipeline):
    uid = await ensure_demo_user()
    first = await save_metric(uid, "bp", sbp=155, dbp=95)
    assert first["saved"] and first["corrected"] is False
    fixed = await save_metric(uid, "bp", sbp=145, dbp=88, corrected=True)
    assert fixed["saved"] and fixed["corrected"] is True
    assert fixed["previous"]["sbp"] == 155
    assert "1级高血压" in fixed["grade"]
    items = await list_metrics(uid)
    assert len(items) == 1 and items[0]["sbp"] == 145 and items[0]["source"] == "corrected"


@pytest.mark.asyncio
async def test_delete_conversation_cascades(pipeline):
    uid = await ensure_demo_user()
    r = await pipeline.run(ChatRequest(question="高血压的随访频率是多少？"), uid)
    cid = r.conversation_id
    assert any(c["id"] == cid for c in await list_conversations(uid))

    assert await delete_conversation(uid, cid) is True
    assert all(c["id"] != cid for c in await list_conversations(uid))
    async with get_conn() as conn:
        cur = await conn.execute("SELECT COUNT(*) AS c FROM message WHERE conversation_id = ?", (cid,))
        assert (await cur.fetchone())["c"] == 0
        cur = await conn.execute("SELECT COUNT(*) AS c FROM conversation WHERE id = ?", (cid,))
        assert (await cur.fetchone())["c"] == 0
    # 重复删除 / 删除别人会话均返回 False
    assert await delete_conversation(uid, cid) is False
    assert await delete_conversation(uid + 999, cid) is False
