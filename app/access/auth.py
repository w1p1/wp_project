"""接入层：JWT + BCrypt 认证与登录失败锁定（需求 6.1）。"""
from __future__ import annotations

from datetime import datetime, timedelta

import bcrypt
import jwt

from app.config import settings
from app.data.db import get_conn


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_token(user_id: int, phone: str) -> str:
    payload = {
        "uid": user_id,
        "phone": phone[:3] + "****" + phone[-4:],
        "exp": datetime.utcnow() + timedelta(hours=settings.jwt_expire_hours),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


async def ensure_demo_user() -> int:
    """第1天演示默认账号：虚构手机号 13800000000 / 密码 Demo@123456。"""
    async with get_conn() as conn:
        cur = await conn.execute("SELECT id FROM user WHERE phone = ?", ("13800000000",))
        row = await cur.fetchone()
        if row:
            uid = int(row["id"])
        else:
            cur = await conn.execute(
                "INSERT INTO user (phone, password_hash) VALUES (?, ?)",
                ("13800000000", hash_password("Demo@123456")),
            )
            uid = int(cur.lastrowid)
        await conn.execute(
            """INSERT OR IGNORE INTO user_profile (user_id, name, age, gender, diseases, height_cm, weight_kg, bmi)
               VALUES (?, '演示用户', 62, '男', '高血压', 170, 72, 24.9)""",
            (uid,),
        )
        await conn.commit()
        return uid


async def authenticate(phone: str, password: str) -> tuple[int | None, str]:
    async with get_conn() as conn:
        cur = await conn.execute("SELECT * FROM user WHERE phone = ?", (phone,))
        row = await cur.fetchone()
        if not row:
            return None, "账号或密码错误"
        if row["locked_until"]:
            locked_until = datetime.fromisoformat(row["locked_until"])
            if datetime.now() < locked_until:
                return None, "登录失败次数过多，请稍后再试"
            await conn.execute("UPDATE user SET failed_count = 0, locked_until = NULL WHERE id = ?", (row["id"],))
        if not verify_password(password, row["password_hash"]):
            cnt = int(row["failed_count"]) + 1
            lock = None
            if cnt >= settings.login_max_failures:
                lock = (datetime.now() + timedelta(minutes=settings.login_lock_minutes)).isoformat()
            await conn.execute("UPDATE user SET failed_count = ?, locked_until = ? WHERE id = ?", (cnt, lock, row["id"]))
            await conn.commit()
            return None, "账号或密码错误" if lock is None else "登录失败次数过多，已锁定5分钟"
        await conn.execute("UPDATE user SET failed_count = 0, locked_until = NULL WHERE id = ?", (row["id"],))
        await conn.commit()
        return int(row["id"]), "ok"
