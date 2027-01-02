"""接入层：会话装载与30分钟窗口复用（指导七步数据流第1步）。"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.config import settings
from app.data.db import get_conn


async def load_or_create_conversation(user_id: int, question: str, conversation_id: int | None = None,
                                      force_new: bool = False) -> int:
    async with get_conn() as conn:
        if conversation_id is not None and not force_new:
            cur = await conn.execute(
                "SELECT id FROM conversation WHERE id = ? AND user_id = ?", (conversation_id, user_id)
            )
            row = await cur.fetchone()
            if row:
                await conn.execute(
                    "UPDATE conversation SET last_active_at = datetime('now','localtime') WHERE id = ?",
                    (conversation_id,),
                )
                await conn.commit()
                return int(row["id"])

        # 30 分钟窗口内复用最近会话（force_new=True 时跳过复用，强制新开会话）
        if not force_new:
            cutoff = (datetime.now() - timedelta(minutes=settings.session_window_minutes)).strftime("%Y-%m-%d %H:%M:%S")
            cur = await conn.execute(
                """SELECT id FROM conversation
                   WHERE user_id = ? AND last_active_at >= ? ORDER BY last_active_at DESC LIMIT 1""",
                (user_id, cutoff),
            )
            row = await cur.fetchone()
            if row:
                await conn.execute(
                    "UPDATE conversation SET last_active_at = datetime('now','localtime') WHERE id = ?", (row["id"],)
                )
                await conn.commit()
                return int(row["id"])

        title = question.replace("\n", " ")[:20]
        cur = await conn.execute("INSERT INTO conversation (user_id, title) VALUES (?, ?)", (user_id, title))
        await conn.commit()
        return int(cur.lastrowid)


async def find_session_guardrail(conversation_id: int, minutes: int | None = None) -> dict | None:
    """查询该会话最近一次急症/危急值护栏命中记录（同一会话内保持拦截，Day 4 T07）。

    仅在会话窗口内（默认 30 分钟）生效，避免会话无限期封锁。
    """
    window = settings.session_window_minutes if minutes is None else minutes
    cutoff = (datetime.now() - timedelta(minutes=window)).strftime("%Y-%m-%d %H:%M:%S")
    async with get_conn() as conn:
        cur = await conn.execute(
            """SELECT rule_code, severity, action, created_at FROM guardrail_event
               WHERE conversation_id = ? AND severity IN ('emergency', 'critical')
                 AND action = 'block_and_urgent' AND created_at >= ?
               ORDER BY id DESC LIMIT 1""",
            (conversation_id, cutoff),
        )
        row = await cur.fetchone()
    return dict(row) if row else None


async def load_recent_messages(conversation_id: int, limit: int = 8) -> list[dict[str, str]]:
    async with get_conn() as conn:
        cur = await conn.execute(
            """SELECT role, content FROM (
                   SELECT role, content, id FROM message WHERE conversation_id = ? ORDER BY id DESC LIMIT ?
               ) ORDER BY id ASC""",
            (conversation_id, limit),
        )
        rows = await cur.fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]


async def count_user_messages(conversation_id: int) -> int:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT COUNT(*) FROM message WHERE conversation_id = ? AND role = 'user'", (conversation_id,)
        )
        return int((await cur.fetchone())[0])


async def load_profile_summary(user_id: int) -> str:
    async with get_conn() as conn:
        cur = await conn.execute("SELECT * FROM user_profile WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    if not row:
        return "未建档"
    return (
        f"演示档案：{row['name']}，{row['age']}岁，{row['gender']}，"
        f"既往慢病：{row['diseases']}，BMI：{row['bmi']}（均为虚构演示数据）"
    )


async def save_message(conversation_id: int, role: str, content: str, trace_id: str,
                       citations_json: str = "", elapsed_ms: int = 0) -> None:
    async with get_conn() as conn:
        await conn.execute(
            "INSERT INTO message (conversation_id, role, content, citations_json, trace_id, elapsed_ms) "
            "VALUES (?,?,?,?,?,?)",
            (conversation_id, role, content, citations_json, trace_id, elapsed_ms),
        )
        await conn.commit()


async def delete_conversation(user_id: int, conversation_id: int) -> bool:
    """删除某用户的会话及其全部消息（显式级联，避免依赖连接级 PRAGMA）。"""
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id FROM conversation WHERE id = ? AND user_id = ?", (conversation_id, user_id)
        )
        if not await cur.fetchone():
            return False
        await conn.execute("DELETE FROM message WHERE conversation_id = ?", (conversation_id,))
        await conn.execute("DELETE FROM conversation WHERE id = ?", (conversation_id,))
        await conn.commit()
    return True


async def list_conversations(user_id: int, limit: int = 30) -> list[dict]:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, title, created_at, last_active_at FROM conversation WHERE user_id = ? "
            "ORDER BY last_active_at DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]
