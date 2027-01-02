"""接入层：FastAPI 入口（六层架构统一命名见 docs/ARCHITECTURE.md）。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.access.auth import authenticate, ensure_demo_user, hash_password
from app.access.session import delete_conversation, list_conversations
from app.capabilities.tools.followup import complete_followup, list_followups
from app.capabilities.tools.reminder import (
    checkin_reminder, due_reminders, list_metrics, list_reminders, missed_reminders, snooze_reminder,
)
from app.capabilities.tools.trend import analyze_trends
from app.config import BASE_DIR, settings
from app.data.db import get_conn, init_db
from app.infra.logging import get_logger
from app.orchestration.pipeline import Pipeline
from app.schemas import ChatRequest, ChatResponse

logger = get_logger(__name__)
pipeline = Pipeline()


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    await ensure_demo_user()
    chunks = await pipeline.rag.build_index()
    logger.info("app ready: chunks=%d, model_mode=%s, vector_store=%s",
                chunks, settings.model_mode, pipeline.rag.vector_store.mode)
    yield


app = FastAPI(title=settings.app_name, version="1.2.0-day4", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "interaction" / "static")), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(str(BASE_DIR / "app" / "interaction" / "static" / "index.html"))


@app.get("/health")
async def health():
    vs = await pipeline.rag.vector_store.health()
    return {
        "status": "ok",
        "app": settings.app_name,
        "vector_store": vs,
        "rag_chunks": len(pipeline.rag.chunks),
        "embed_backend": pipeline.rag.embed_backend,
        "model_mode": settings.model_mode,
        "kb_version": settings.kb_version,
        "prompt_version": settings.prompt_version,
    }


@app.get("/api/v1/meta")
async def meta():
    return {
        "app_name": settings.app_name,
        "kb_version": settings.kb_version,
        "prompt_version": settings.prompt_version,
        "model_mode": settings.model_mode,
        "whitelist_tools": pipeline.registry.whitelist,
        "disclaimer": settings.disclaimer,
        "demo_account": {"phone": "13800000000", "password": "Demo@123456"},
    }


@app.get("/api/v1/prompt", summary="提交系统提示词全文（指导 2.2）")
async def system_prompt():
    from app.capabilities.llm import load_system_prompt
    return {"version": settings.prompt_version, "content": load_system_prompt()}


@app.post("/api/v1/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    user_id = req.user_id or await ensure_demo_user()
    return await pipeline.run(req, user_id)


@app.post("/api/v1/auth/login")
async def login(body: dict):
    phone = str(body.get("phone", ""))
    password = str(body.get("password", ""))
    uid, msg = await authenticate(phone, password)
    if uid is None:
        raise HTTPException(status_code=401, detail=msg)
    from app.access.auth import create_token
    return {"token": create_token(uid, phone), "user_id": uid}


@app.post("/api/v1/auth/register")
async def register(body: dict):
    phone = str(body.get("phone", ""))
    password = str(body.get("password", ""))
    if len(phone) != 11 or not phone.startswith("1") or len(password) < 8:
        raise HTTPException(status_code=400, detail="手机号需为11位，密码不少于8位（演示数据）")
    from app.access.auth import create_token
    async with get_conn() as conn:
        cur = await conn.execute("SELECT id FROM user WHERE phone = ?", (phone,))
        if await cur.fetchone():
            raise HTTPException(status_code=409, detail="该演示账号已存在")
        cur = await conn.execute("INSERT INTO user (phone, password_hash) VALUES (?, ?)", (phone, hash_password(password)))
        uid = int(cur.lastrowid)
        await conn.execute(
            "INSERT OR IGNORE INTO user_profile (user_id, name, diseases) VALUES (?, '演示用户', '高血压')",
            (uid,),
        )
        await conn.commit()
    return {"token": create_token(uid, phone), "user_id": uid}


@app.get("/api/v1/conversations")
async def conversations():
    uid = await ensure_demo_user()
    return {"items": await list_conversations(uid)}


@app.delete("/api/v1/conversations/{conversation_id}")
async def conversation_delete(conversation_id: int):
    uid = await ensure_demo_user()
    ok = await delete_conversation(uid, conversation_id)
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在或不属于当前用户")
    return {"deleted": True, "conversation_id": conversation_id}


@app.get("/api/v1/conversations/{conversation_id}/messages")
async def conversation_messages(conversation_id: int):
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT role, content, citations_json, trace_id, created_at FROM message WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        return {"items": [dict(r) for r in await cur.fetchall()]}


# ===== Day 3：随访、提醒、指标与统计接口 =====
@app.get("/api/v1/followups")
async def followups():
    uid = await ensure_demo_user()
    return {"items": await list_followups(uid)}


@app.post("/api/v1/followups/{plan_id}/complete")
async def followup_complete(plan_id: int, body: dict | None = None):
    uid = await ensure_demo_user()
    body = body or {}
    achieved = bool(body.get("achieved", True))
    note = str(body.get("note", ""))[:200]
    res = await complete_followup(uid, plan_id, achieved, note)
    if not res.get("completed"):
        raise HTTPException(status_code=400, detail=res.get("error", "随访回填失败"))
    return res


@app.get("/api/v1/reminders")
async def reminders():
    uid = await ensure_demo_user()
    return {
        "items": await list_reminders(uid),
        "missed": await missed_reminders(uid),
        "due": await due_reminders(uid),
    }


@app.post("/api/v1/reminders/{reminder_id}/checkin")
async def reminder_checkin(reminder_id: int):
    uid = await ensure_demo_user()
    res = await checkin_reminder(uid, reminder_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "打卡失败"))
    return res


@app.post("/api/v1/reminders/{reminder_id}/snooze")
async def reminder_snooze(reminder_id: int, body: dict | None = None):
    uid = await ensure_demo_user()
    minutes = int((body or {}).get("minutes", 15))
    res = await snooze_reminder(uid, reminder_id, minutes)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "稍后提醒失败"))
    return res


@app.get("/api/v1/reminders/missed")
async def reminders_missed():
    uid = await ensure_demo_user()
    return await missed_reminders(uid)


@app.get("/api/v1/metrics")
async def metrics(limit: int = 30):
    uid = await ensure_demo_user()
    return {"items": await list_metrics(uid, max(1, min(limit, 100)))}


@app.get("/api/v1/trends", summary="指标趋势与达标率统计（Day 4）")
async def trends(limit: int = 12):
    uid = await ensure_demo_user()
    return await analyze_trends(uid, max(3, min(limit, 30)))


@app.get("/api/v1/stats")
async def stats():
    async with get_conn() as conn:
        out = {}
        for key, sql in {
            "questions": "SELECT COUNT(*) FROM message WHERE role = 'user'",
            "answers": "SELECT COUNT(*) FROM message WHERE role = 'assistant'",
            "guardrail_events": "SELECT COUNT(*) FROM guardrail_event",
            "tool_calls": "SELECT COUNT(*) FROM tool_call_log",
            "conversations": "SELECT COUNT(*) FROM conversation",
            "reminders": "SELECT COUNT(*) FROM reminder",
            "followups_pending": "SELECT COUNT(*) FROM followup_plan WHERE status = 'pending'",
            "metrics": "SELECT COUNT(*) FROM metric_record",
        }.items():
            cur = await conn.execute(sql)
            out[key] = int((await cur.fetchone())[0])
        cur = await conn.execute("SELECT COUNT(*) FROM message WHERE content LIKE '%暂不能给出可靠回答%' OR content LIKE '%没有与你的问题直接对应%'")
        out["refusals"] = int((await cur.fetchone())[0])
        cur = await conn.execute(
            "SELECT AVG(elapsed_ms) FROM message WHERE role = 'assistant' AND elapsed_ms > 0"
        )
        avg = (await cur.fetchone())[0]
        out["avg_response_ms"] = round(float(avg), 1) if avg else 0.0
    return out
