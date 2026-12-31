"""能力层业务工具：随访计划生成与完成回填（指南规则 + 演示简化，须标注演示口径）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.data.db import get_conn

TIME_FMT = "%Y-%m-%d %H:%M:%S"


def followup_rule(controlled: bool, consecutive_uncontrolled: int = 0,
                  recent_med_change: bool = False, condition: str = "高血压") -> dict[str, Any]:
    """返回随访频率、下次日期、随访项目与转诊提示。"""
    if controlled:
        frequency = "每3个月随访1次（达标稳定）"
        days = 90
    elif recent_med_change:
        frequency = "2~4周随访1次（新确诊或近4周调整用药）"
        days = 28
    else:
        frequency = "2周随访1次（未达标；指南为2~4周，此处为演示简化规则）"
        days = 14

    referral = ""
    if consecutive_uncontrolled >= 2:
        referral = "连续2次随访未达标，建议转诊至上级医院或心内科/内分泌科评估"
    elif not controlled and days == 14:
        referral = "如持续未达标或出现不适，请及时到基层医疗卫生机构就诊"

    items = ["复测血压/血糖并记录", "核对用药依从性与漏服情况", "评估饮食、运动与体重变化"]
    if condition == "糖尿病":
        items.append("核查低血糖发生情况与足部症状")
    else:
        items.append("核查靶器官损害相关症状")

    return {
        "frequency": frequency,
        "next_followup_at": (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d"),
        "items": items,
        "referral_tip": referral,
        "rule_note": "随访间隔按指南整理，未达标统一2周属教学演示简化，实际以医生安排为准",
    }


async def create_followup_plan(user_id: int, metric_id: int | None = None, controlled: bool = False,
                               consecutive_uncontrolled: int = 0, recent_med_change: bool = False,
                               condition: str = "高血压") -> dict[str, Any]:
    """生成并落库随访计划；同一用户旧的待处理计划标记为 replaced，避免堆积。"""
    rule = followup_rule(controlled, consecutive_uncontrolled, recent_med_change, condition)
    async with get_conn() as conn:
        await conn.execute(
            "UPDATE followup_plan SET status = 'replaced' WHERE user_id = ? AND status = 'pending'",
            (user_id,),
        )
        cur = await conn.execute(
            """INSERT INTO followup_plan (user_id, metric_id, frequency, next_followup_at, items, referral_tip, status)
               VALUES (?,?,?,?,?,?, 'pending')""",
            (user_id, metric_id, rule["frequency"], rule["next_followup_at"],
             json.dumps(rule["items"], ensure_ascii=False), rule["referral_tip"]),
        )
        pid = int(cur.lastrowid)
        await conn.commit()
    return {"created": True, "plan_id": pid, "user_id": user_id, "metric_id": metric_id,
            "status": "pending", **rule}


async def list_followups(user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT * FROM followup_plan WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        rows = await cur.fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["items"] = json.loads(d.get("items") or "[]")
        except (TypeError, ValueError):
            d["items"] = []
        out.append(d)
    return out


async def latest_pending_plan(user_id: int) -> dict[str, Any] | None:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT * FROM followup_plan WHERE user_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["items"] = json.loads(d.get("items") or "[]")
    except (TypeError, ValueError):
        d["items"] = []
    return d


async def complete_followup(user_id: int, plan_id: int, achieved: bool, note: str = "") -> dict[str, Any]:
    """完成随访：标记已完成，按本次是否达标生成下一次随访计划；连续 2 次未达标给出转诊提示。"""
    now_str = datetime.now().strftime(TIME_FMT)
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT * FROM followup_plan WHERE id = ? AND user_id = ?", (plan_id, user_id)
        )
        plan = await cur.fetchone()
        if not plan:
            return {"completed": False, "error": "随访计划不存在或不属于当前用户"}
        if plan["status"] == "done":
            return {"completed": False, "error": "该随访计划已完成，无需重复回填"}
        await conn.execute(
            "UPDATE followup_plan SET status = 'done', result = ?, completed_at = ?, note = ? WHERE id = ?",
            ("达标" if achieved else "未达标", now_str, (note or "")[:200], plan_id),
        )
        cur = await conn.execute(
            "SELECT result FROM followup_plan WHERE user_id = ? AND status = 'done' ORDER BY id DESC LIMIT 2",
            (user_id,),
        )
        rows = await cur.fetchall()
        streak = 0
        for r in rows:
            if r["result"] == "未达标":
                streak += 1
            else:
                break
        await conn.commit()

    nxt = await create_followup_plan(
        user_id, metric_id=plan["metric_id"], controlled=achieved, consecutive_uncontrolled=streak,
    )
    return {
        "completed": True,
        "plan_id": plan_id,
        "achieved": achieved,
        "result": "达标" if achieved else "未达标",
        "completed_at": now_str,
        "consecutive_uncontrolled": streak,
        "referral_tip": nxt.get("referral_tip", ""),
        "next_plan_id": nxt["plan_id"],
        "next_followup_at": nxt["next_followup_at"],
        "frequency": nxt["frequency"],
        "rule_note": nxt.get("rule_note", ""),
        "message": (
            f"随访已回填为「{'达标' if achieved else '未达标'}」：{nxt['frequency']}，"
            f"下次随访 {nxt['next_followup_at']}。"
            + (f" {nxt['referral_tip']}。" if nxt.get("referral_tip") else "")
        ),
    }
