"""第 4 天回归：旧库（Day 3 结构）在容器启动时能自动补列并建索引，不得抛 no such column。"""
import aiosqlite
import pytest

from app.access.session import find_session_guardrail
from app.config import settings
from app.data.db import init_db

# 模拟第 3 天遗留库：guardrail_event 没有 conversation_id 列
LEGACY_SCHEMA = """
CREATE TABLE guardrail_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL, user_id INTEGER, rule_code TEXT NOT NULL,
    severity TEXT NOT NULL, user_input TEXT, action TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE followup_plan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, metric_id INTEGER,
    frequency TEXT, next_followup_at TEXT, items TEXT, referral_tip TEXT,
    status TEXT DEFAULT 'pending', created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE reminder (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, drug_name TEXT NOT NULL, dose TEXT, times TEXT,
    next_time TEXT, status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
    citations_json TEXT, trace_id TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
"""


@pytest.mark.asyncio
async def test_legacy_db_migrates_and_index_created(tmp_path, monkeypatch):
    db = str(tmp_path / "legacy.db")
    async with aiosqlite.connect(db) as conn:
        await conn.executescript(LEGACY_SCHEMA)
        await conn.execute(
            "INSERT INTO guardrail_event (trace_id, user_id, rule_code, severity, user_input, action) "
            "VALUES ('t-old', 1, 'ACUTE_CHEST_PAIN', 'emergency', '胸痛', 'block_and_urgent')"
        )
        await conn.commit()

    monkeypatch.setattr(settings, "sqlite_path", db)
    await init_db()  # 旧库启动不应抛异常
    await init_db()  # 幂等：重复启动同样安全

    async with aiosqlite.connect(db) as conn:
        cur = await conn.execute("PRAGMA table_info(guardrail_event)")
        cols = {r[1] for r in await cur.fetchall()}
        assert "conversation_id" in cols
        cur = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_guardrail_conv'"
        )
        assert await cur.fetchone() is not None
        cur = await conn.execute("SELECT COUNT(*) FROM guardrail_event")
        assert (await cur.fetchone())[0] == 1  # 旧数据保留


@pytest.mark.asyncio
async def test_legacy_db_session_guardrail_query_works(tmp_path, monkeypatch):
    db = str(tmp_path / "legacy2.db")
    async with aiosqlite.connect(db) as conn:
        await conn.executescript(LEGACY_SCHEMA)
        await conn.commit()
    monkeypatch.setattr(settings, "sqlite_path", db)
    await init_db()

    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            "INSERT INTO guardrail_event (trace_id, user_id, conversation_id, rule_code, severity, user_input, action) "
            "VALUES ('t1', 1, 7, 'CRITICAL_BP', 'critical', '血压 190/120', 'block_and_urgent')"
        )
        await conn.commit()
    row = await find_session_guardrail(7)
    assert row is not None and row["rule_code"] == "CRITICAL_BP"
