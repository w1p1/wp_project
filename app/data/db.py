"""数据层：SQLite 异步连接与八类业务表结构（与需求说明书 6.8/数据底座一致）。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from app.config import settings

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 1. 用户与演示健康档案
CREATE TABLE IF NOT EXISTS user (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now','localtime')),
    failed_count INTEGER DEFAULT 0,
    locked_until TEXT
);
CREATE TABLE IF NOT EXISTS user_profile (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER UNIQUE NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    name TEXT DEFAULT '演示用户',
    age INTEGER DEFAULT 60,
    gender TEXT DEFAULT '未填写',
    diseases TEXT DEFAULT '高血压',
    height_cm REAL DEFAULT 170,
    weight_kg REAL DEFAULT 70,
    bmi REAL,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 2. 指标记录
CREATE TABLE IF NOT EXISTS metric_record (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    metric_type TEXT NOT NULL,          -- bp | fasting_glucose | postprandial_glucose
    sbp REAL, dbp REAL, value REAL, unit TEXT,
    grade TEXT, grade_detail TEXT, critical INTEGER DEFAULT 0,
    measured_at TEXT DEFAULT (datetime('now','localtime')),
    source TEXT DEFAULT 'demo'
);

-- 3. 随访计划
CREATE TABLE IF NOT EXISTS followup_plan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    metric_id INTEGER,
    frequency TEXT, next_followup_at TEXT, items TEXT, referral_tip TEXT,
    status TEXT DEFAULT 'pending', created_at TEXT DEFAULT (datetime('now','localtime')),
    result TEXT, completed_at TEXT, note TEXT
);

-- 4. 用药提醒与打卡日志
CREATE TABLE IF NOT EXISTS reminder (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    drug_name TEXT NOT NULL, dose TEXT, times TEXT,
    next_time TEXT, status TEXT DEFAULT 'active',
    repeat_mode TEXT DEFAULT 'daily',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS reminder_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_id INTEGER NOT NULL REFERENCES reminder(id) ON DELETE CASCADE,
    action TEXT, created_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 5. 会话与消息
CREATE TABLE IF NOT EXISTS conversation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    title TEXT, created_at TEXT DEFAULT (datetime('now','localtime')),
    last_active_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation(id) ON DELETE CASCADE,
    role TEXT NOT NULL, content TEXT NOT NULL,
    citations_json TEXT, trace_id TEXT,
    elapsed_ms INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 6. 工具调用日志
CREATE TABLE IF NOT EXISTS tool_call_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL, user_id INTEGER, tool_name TEXT NOT NULL,
    arguments_json TEXT, result_json TEXT, status TEXT, elapsed_ms INTEGER,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 7. 安全护栏事件
CREATE TABLE IF NOT EXISTS guardrail_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL, user_id INTEGER, conversation_id INTEGER,
    rule_code TEXT NOT NULL,
    severity TEXT NOT NULL, user_input TEXT, action TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 8. 知识库切片（离线降级检索使用，Qdrant 为在线主库）
CREATE TABLE IF NOT EXISTS kb_chunk (
    id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL, doc_title TEXT NOT NULL, source TEXT NOT NULL,
    publisher TEXT, year TEXT, format TEXT, license TEXT,
    section TEXT, content TEXT NOT NULL,
    vector_json TEXT, kb_version TEXT, enabled INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_kb_doc ON kb_chunk(doc_id);
CREATE INDEX IF NOT EXISTS idx_metric_user ON metric_record(user_id, measured_at);
CREATE INDEX IF NOT EXISTS idx_guardrail_trace ON guardrail_event(trace_id);
"""


@asynccontextmanager
async def get_conn():
    path = Path(settings.sqlite_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(str(path)) as conn:
        conn.row_factory = aiosqlite.Row
        yield conn


# 旧库平滑升级（Day 3 新增列）：CREATE TABLE IF NOT EXISTS 不会给已存在的表加列
MIGRATIONS: list[tuple[str, str, str]] = [
    ("followup_plan", "result", "TEXT"),
    ("followup_plan", "completed_at", "TEXT"),
    ("followup_plan", "note", "TEXT"),
    ("reminder", "repeat_mode", "TEXT DEFAULT 'daily'"),
    ("message", "elapsed_ms", "INTEGER DEFAULT 0"),
    ("guardrail_event", "conversation_id", "INTEGER"),
]


async def _ensure_column(conn, table: str, column: str, ddl: str) -> None:
    cur = await conn.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in await cur.fetchall()}
    if column not in cols:
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


async def init_db() -> None:
    Path(settings.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
    async with get_conn() as conn:
        await conn.executescript(SCHEMA_SQL)
        for table, column, ddl in MIGRATIONS:
            await _ensure_column(conn, table, column, ddl)
        # 依赖迁移新增列的索引必须放在补列之后，否则旧库启动时会报 no such column（Day 4 修复）
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_guardrail_conv ON guardrail_event(conversation_id)")
        await conn.commit()


def sqlite_path_for_test(tmp_path) -> str:
    return str(Path(tmp_path) / "test.db")
