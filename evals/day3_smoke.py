"""第 3 天验收脚本：多轮追问（≥3 轮）、指代消解、指标纠错、随访与提醒工具全流程。

离线确定性运行（不依赖 Qdrant 与外网），产出 evals/day3_dialogue_smoke.json。
运行：python evals/day3_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.access.auth import ensure_demo_user
from app.access.session import delete_conversation, list_conversations
from app.capabilities.rag import RAGService
from app.capabilities.tools.followup import complete_followup, create_followup_plan, list_followups
from app.capabilities.tools.reminder import (
    checkin_reminder, list_metrics, missed_reminders, set_reminder, snooze_reminder,
)
from app.config import BASE_DIR, settings
from app.data.db import get_conn, init_db
from app.data.vector_store import VectorStore
from app.orchestration.pipeline import Pipeline
from app.schemas import ChatRequest


async def main() -> None:
    tmp = tempfile.mkdtemp(prefix="day3_")
    settings.sqlite_path = str(Path(tmp) / "day3.db")
    settings.qdrant_url = "http://127.0.0.1:1"  # 强制离线向量，保证无外部服务也能复现
    await init_db()
    rag = RAGService(VectorStore("http://127.0.0.1:1", "day3"), BASE_DIR / "corpus")
    pipe = Pipeline(rag)
    uid = await ensure_demo_user()

    async def ask(q: str, cid: int | None = None) -> dict:
        r = await pipe.run(ChatRequest(question=q, conversation_id=cid), uid)
        return {
            "question": q, "conversation_id": r.conversation_id, "intent": r.intent,
            "tools": [t["tool"] for t in r.tool_calls], "citations": len(r.citations),
            "guardrail": r.guardrail.triggered,
            "step1_detail": r.steps[0].detail,
            "answer_head": r.answer[:220].replace("\n", " "),
        }

    # 1) 多轮 3 轮（血压主题）：录入 → 控制目标（指代）→ 食盐（指代）
    t1 = await ask("我今天量了血压 155/95，需要多久随访一次？")
    conv = t1["conversation_id"]
    t2 = await ask("那控制目标是多少？", conv)
    t3 = await ask("那每天吃多少盐合适？", conv)
    multiturn_bp = [t1, t2, t3]

    # 2) 指代消解（空腹血糖）
    g1 = await ask("什么是空腹血糖？")
    g2 = await ask("那控制目标是多少？", g1["conversation_id"])
    pronoun_glucose = [g1, g2]

    # 3) 指标纠错：6.8 → 7.2，更新而非新增
    c1 = await ask("空腹血糖 6.8 算不算高？控制目标是多少？", g1["conversation_id"])
    c2 = await ask("我刚才说错了，空腹血糖其实是 7.2", g1["conversation_id"])
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT value, grade, source FROM metric_record WHERE user_id = ? AND metric_type = 'fasting_glucose' "
            "ORDER BY id DESC LIMIT 1", (uid,),
        )
        row = await cur.fetchone()
        cur = await conn.execute(
            "SELECT COUNT(*) AS c FROM metric_record WHERE user_id = ? AND metric_type = 'fasting_glucose'", (uid,)
        )
        glucose_count = int((await cur.fetchone())["c"])
    metric_correction = {
        "rounds": [c1, c2], "glucose_record_count": glucose_count,
        "latest_record": dict(row) if row else None,
    }

    # 4) 同意设置随访提醒 + 用药提醒两个时间点
    p1 = await ask("好的，帮我设置提醒", conv)
    p2 = await ask("帮我设置早上 7 点和晚上 7 点吃氨氯地平 1 片", conv)
    reminder_chat = [p1, p2]

    # 5) 工具生命周期：打卡 / 稍后 15 分钟 / 漏服 3 天提示
    now = datetime.now()
    r = await set_reminder(uid, "厄贝沙坦", "1片", "08:00")
    rid = r["reminder_ids"][0]
    checkin = await checkin_reminder(uid, rid, now=now)
    snooze = await snooze_reminder(uid, rid, 15, now=now)
    async with get_conn() as conn:
        await conn.execute(
            "UPDATE reminder SET next_time = ? WHERE id = ?",
            ((now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S"), rid),
        )
        await conn.commit()
    missed = await missed_reminders(uid, now=now)

    # 6) 随访完成：两次未达标 → 转诊提示
    plan = await create_followup_plan(uid, controlled=False, condition="高血压")
    c_first = await complete_followup(uid, plan["plan_id"], achieved=False, note="家庭自测仍偏高")
    c_second = await complete_followup(uid, c_first["next_plan_id"], achieved=False)
    followups = {
        "first": c_first, "second": c_second,
        "pending_count": sum(1 for p in await list_followups(uid) if p["status"] == "pending"),
    }

    # 7) 会话删除
    del_conv = await delete_conversation(uid, g1["conversation_id"])
    remaining = await list_conversations(uid)
    delete_check = {"deleted": del_conv, "remaining_ids": [c["id"] for c in remaining]}

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "prompt_version": settings.prompt_version,
        "kb_version": settings.kb_version,
        "model_mode": settings.model_mode,
        "multiturn_bp_3rounds": multiturn_bp,
        "pronoun_glucose": pronoun_glucose,
        "metric_correction": metric_correction,
        "reminder_chat": reminder_chat,
        "reminder_lifecycle": {"checkin": checkin, "snooze": snooze, "missed": missed},
        "followup_lifecycle": followups,
        "delete_conversation": delete_check,
        "metrics_sample": (await list_metrics(uid))[:3],
    }
    out = BASE_DIR / "evals" / "day3_dialogue_smoke.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    print("multiturn:", [(t["intent"], t["citations"], "指代消解" in t["step1_detail"]) for t in multiturn_bp])
    print("pronoun glucose:", [(t["intent"], t["citations"]) for t in pronoun_glucose])
    print("correction:", metric_correction["latest_record"], "count=", glucose_count)
    print("reminders:", [(t["intent"], t["tools"]) for t in reminder_chat])
    print("checkin/snooze:", checkin["ok"], snooze["next_time"], "| missed alert:", missed["alert"], missed["max_overdue_days"])
    print("followup streak:", c_second["consecutive_uncontrolled"], "| referral:", c_second["referral_tip"][:30])
    print("delete:", delete_check)
    print("written:", out)


if __name__ == "__main__":
    asyncio.run(main())
