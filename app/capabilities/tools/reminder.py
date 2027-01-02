"""能力层业务工具：指标入库、用药/随访提醒、打卡、稍后提醒与漏服判定（Day 3 完整版）。

口径：
- 提醒仅站内展示与演示，不发送真实短信或电话；
- 打卡/稍后提醒/漏服均写 reminder_log 留痕；
- 指标更正（corrected=True）更新最近一条同类型记录，而不是新增。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from app.capabilities.tools.metric import classify_bp, classify_glucose
from app.data.db import get_conn

TIME_FMT = "%Y-%m-%d %H:%M:%S"

KNOWN_DRUGS = [
    "氨氯地平", "硝苯地平", "左旋氨氯地平", "厄贝沙坦", "缬沙坦", "氯沙坦", "替米沙坦",
    "美托洛尔", "比索洛尔", "氢氯噻嗪", "吲达帕胺", "贝那普利", "依那普利", "培哚普利",
    "二甲双胍", "格列美脲", "格列齐特", "阿卡波糖", "西格列汀", "达格列净", "恩格列净",
    "阿司匹林", "阿托伐他汀", "瑞舒伐他汀", "胰岛素",
]

CN_TIME_RE = re.compile(r"(早上|早晨|上午|中午|下午|傍晚|晚上|睡前|每天)?\s*(\d{1,2})\s*(?:点|时|:|：)\s*(半|\d{1,2})?")
DOSE_RE = re.compile(r"(\d+(?:\.\d+)?\s*(?:片|粒|袋|支|喷|单位|mg|毫克|ml|毫升))", re.I)
CONSENT_RE = re.compile(r"好的|可以|要的|行|那就|麻烦|帮我设置|设置提醒|设个提醒|设提醒")


def _norm_hhmm(prefix: str | None, hour: int, minute: int) -> str | None:
    if prefix in ("下午", "傍晚", "晚上"):
        if hour < 12:
            hour += 12
    elif prefix == "中午":
        if hour < 11:
            hour += 12
    elif prefix in ("早上", "早晨", "上午"):
        if hour == 12:
            hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def parse_reminder_from_text(text: str) -> dict[str, Any] | None:
    """从自然语言中抽取提醒要素：药名、剂量、时间列表、是否只是同意设置。"""
    t = (text or "").strip()
    if "提醒" not in t and not DOSE_RE.search(t):
        return None
    times: list[str] = []
    if "睡前" in t and not re.search(r"睡前\s*\d", t):
        times.append("21:00")
    m_sleep = re.search(r"睡前\s*(\d{1,2})\s*点", t)
    if m_sleep:
        hh = int(m_sleep.group(1))
        if 0 <= hh <= 23:
            times.append(f"{hh:02d}:00")
    for m in CN_TIME_RE.finditer(t):
        prefix, hh, mm = m.group(1), int(m.group(2)), m.group(3)
        minute = 30 if mm == "半" else (int(mm) if mm and mm.isdigit() else 0)
        hhmm = _norm_hhmm(prefix, hh, minute)
        if hhmm and hhmm not in times:
            times.append(hhmm)
    times = sorted(dict.fromkeys(times))

    drug = next((d for d in KNOWN_DRUGS if d in t), "")
    if not drug:
        m = re.search(r"(?:吃|服用|口服|用)\s*([\u4e00-\u9fffA-Za-z]{2,12})", t)
        if m:
            cand = re.sub(r"(?:的?药|片|粒|提醒|吧|了|吗)+$", "", m.group(1))
            if 2 <= len(cand) <= 12:
                drug = cand
    if not drug:
        if "降压药" in t:
            drug = "降压药"
        elif "降糖药" in t:
            drug = "降糖药"
    dose_m = DOSE_RE.search(t)
    dose = dose_m.group(1).replace(" ", "") if dose_m else ""

    consent_only = bool(CONSENT_RE.search(t)) and not drug and not times
    return {
        "is_reminder": True,
        "drug_name": drug or None,
        "dose": dose,
        "times": times,
        "consent_only": consent_only,
    }


def _next_due(hhmm: str, now: datetime, start_date: str | None = None) -> datetime:
    """计算下一次提醒时间：给定日期则用该日期 + HH:MM；否则今天该时刻（已过则顺延到明天）。"""
    hour, minute = (int(x) for x in hhmm.split(":")[:2])
    if start_date:
        base = datetime.strptime(start_date[:10], "%Y-%m-%d").replace(hour=hour, minute=minute, second=0, microsecond=0)
        if base < now and start_date[:10] == now.strftime("%Y-%m-%d"):
            base += timedelta(days=1)
        return base
    cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= now:
        cand += timedelta(days=1)
    return cand


async def save_metric(user_id: int, metric_type: str, sbp: float | None = None,
                      dbp: float | None = None, value: float | None = None,
                      unit: str = "", corrected: bool = False) -> dict[str, Any]:
    """写入或更正指标记录。corrected=True 时更新最近一条同类型记录。"""
    if metric_type == "bp":
        result = classify_bp(sbp, dbp)
    else:
        meal = "postprandial" if metric_type == "postprandial_glucose" else "fasting"
        result = classify_glucose(value or 0, meal)
    if not result.get("valid"):
        return {"saved": False, "error": result.get("error", "参数不合法")}
    unit = unit or ("mmHg" if metric_type == "bp" else "mmol/L")
    async with get_conn() as conn:
        if corrected:
            cur = await conn.execute(
                "SELECT * FROM metric_record WHERE user_id = ? AND metric_type = ? ORDER BY id DESC LIMIT 1",
                (user_id, metric_type),
            )
            row = await cur.fetchone()
            if row:
                await conn.execute(
                    """UPDATE metric_record SET sbp=?, dbp=?, value=?, unit=?, grade=?, grade_detail=?,
                           source='corrected', measured_at=datetime('now','localtime') WHERE id=?""",
                    (sbp, dbp, value, unit, result["grade"], result["hit_range"], row["id"]),
                )
                await conn.commit()
                return {
                    "saved": True, "corrected": True, "metric_id": int(row["id"]),
                    "grade": result["grade"], "hit_range": result["hit_range"],
                    "previous": {
                        "sbp": row["sbp"], "dbp": row["dbp"], "value": row["value"],
                        "grade": row["grade"], "hit_range": row["grade_detail"],
                    },
                }
        cur = await conn.execute(
            """INSERT INTO metric_record (user_id, metric_type, sbp, dbp, value, unit, grade, grade_detail, critical)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (user_id, metric_type, sbp, dbp, value, unit, result["grade"], result["hit_range"], 0),
        )
        metric_id = int(cur.lastrowid)
        await conn.commit()
    return {"saved": True, "corrected": False, "metric_id": metric_id,
            "grade": result["grade"], "hit_range": result["hit_range"]}


async def set_reminder(user_id: int, drug_name: str, dose: str = "按医嘱", times: str = "08:00",
                       repeat_mode: str = "daily", start_date: str | None = None) -> dict[str, Any]:
    """设置用药/随访提醒：每个时间点一条记录（便于逐条打卡与顺延）。"""
    raw_times = [t.strip() for t in re.split(r"[,，、;；\s]+", times or "") if t.strip()]
    valid: list[str] = []
    for t in raw_times:
        m = re.fullmatch(r"(\d{1,2})[:：](\d{2})", t)
        if m:
            hh, mm = int(m.group(1)), int(m.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                valid.append(f"{hh:02d}:{mm:02d}")
    if not valid:
        valid = ["08:00"]
    now = datetime.now()
    mode = "once" if repeat_mode == "once" else "daily"
    created: list[dict[str, Any]] = []
    async with get_conn() as conn:
        for hhmm in dict.fromkeys(valid):
            nxt = _next_due(hhmm, now, start_date)
            cur = await conn.execute(
                "INSERT INTO reminder (user_id, drug_name, dose, times, next_time, repeat_mode) VALUES (?,?,?,?,?,?)",
                (user_id, drug_name, dose, hhmm, nxt.strftime(TIME_FMT), mode),
            )
            created.append({
                "id": int(cur.lastrowid), "drug_name": drug_name, "dose": dose,
                "times": hhmm, "next_time": nxt.strftime(TIME_FMT), "repeat_mode": mode,
            })
        await conn.commit()
    return {
        "created": True,
        "reminder_id": created[0]["id"],
        "reminder_ids": [c["id"] for c in created],
        "count": len(created),
        "reminders": created,
        "drug_name": drug_name,
        "dose": dose,
        "times": [c["times"] for c in created],
        "repeat_mode": mode,
        "note": "演示提醒：仅站内展示，不发送真实短信或电话",
    }


async def list_reminders(user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, drug_name, dose, times, next_time, status, repeat_mode, created_at "
            "FROM reminder WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]


async def checkin_reminder(user_id: int, reminder_id: int, now: datetime | None = None) -> dict[str, Any]:
    """提醒打卡：写日志；每日提醒顺延到下一次时刻，单次提醒标记完成。"""
    now = now or datetime.now()
    async with get_conn() as conn:
        cur = await conn.execute("SELECT * FROM reminder WHERE id = ? AND user_id = ?", (reminder_id, user_id))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "提醒不存在或不属于当前用户"}
        if row["status"] == "done":
            return {"ok": False, "error": "该提醒已完成，无需重复打卡"}
        await conn.execute(
            "INSERT INTO reminder_log (reminder_id, action, created_at) VALUES (?,?,?)",
            (reminder_id, "checkin", now.strftime(TIME_FMT)),
        )
        if (row["repeat_mode"] or "daily") == "once":
            await conn.execute("UPDATE reminder SET status = 'done' WHERE id = ?", (reminder_id,))
            status, next_time = "done", None
            message = f"打卡成功：{row['drug_name']} 本次随访提醒已完成。"
        else:
            nxt = _next_due(row["times"] or "08:00", now)
            await conn.execute("UPDATE reminder SET next_time = ? WHERE id = ?", (nxt.strftime(TIME_FMT), reminder_id))
            status, next_time = "active", nxt.strftime(TIME_FMT)
            message = f"打卡成功：{row['drug_name']} 已记录本次服药，下一次提醒 {next_time}。"
        await conn.commit()
    return {"ok": True, "reminder_id": reminder_id, "status": status,
            "checked_at": now.strftime(TIME_FMT), "next_time": next_time, "message": message}


async def snooze_reminder(user_id: int, reminder_id: int, minutes: int = 15,
                          now: datetime | None = None) -> dict[str, Any]:
    """稍后提醒：下次提醒时间顺延 N 分钟（默认 15 分钟）。"""
    now = now or datetime.now()
    minutes = max(1, min(int(minutes or 15), 240))
    async with get_conn() as conn:
        cur = await conn.execute("SELECT * FROM reminder WHERE id = ? AND user_id = ?", (reminder_id, user_id))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "提醒不存在或不属于当前用户"}
        if row["status"] == "done":
            return {"ok": False, "error": "该提醒已完成，无法稍后提醒"}
        nxt = now + timedelta(minutes=minutes)
        await conn.execute("UPDATE reminder SET next_time = ? WHERE id = ?", (nxt.strftime(TIME_FMT), reminder_id))
        await conn.execute(
            "INSERT INTO reminder_log (reminder_id, action, created_at) VALUES (?,?,?)",
            (reminder_id, "snooze", now.strftime(TIME_FMT)),
        )
        await conn.commit()
    return {"ok": True, "reminder_id": reminder_id, "minutes": minutes,
            "next_time": nxt.strftime(TIME_FMT),
            "message": f"已设置为 {minutes} 分钟后再次提醒（{nxt.strftime('%H:%M')}）。"}


async def missed_reminders(user_id: int, now: datetime | None = None, days: int = 3) -> dict[str, Any]:
    """漏服判定：提醒已过点且未打卡累计超过阈值天数给出提示。"""
    now = now or datetime.now()
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, drug_name, dose, times, next_time FROM reminder "
            "WHERE user_id = ? AND status = 'active' AND next_time IS NOT NULL",
            (user_id,),
        )
        rows = await cur.fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        try:
            due = datetime.strptime(r["next_time"], TIME_FMT)
        except (TypeError, ValueError):
            continue
        if due > now:
            continue
        overdue_days = int((now - due).total_seconds() // 86400)
        items.append({
            "reminder_id": int(r["id"]), "drug_name": r["drug_name"], "dose": r["dose"],
            "times": r["times"], "next_time": r["next_time"], "overdue_days": overdue_days,
        })
    max_days = max([i["overdue_days"] for i in items], default=0)
    alert = max_days >= days
    message = ""
    if alert:
        message = (
            f"已连续 {max_days} 天未完成用药打卡（提醒超过 {days} 天未处理）。"
            "请先核对是否漏服，不要自行加倍服药；建议咨询医生或药师。"
        )
    return {"alert": alert, "days_threshold": days, "max_overdue_days": max_days,
            "items": items, "message": message}


async def due_reminders(user_id: int, now: datetime | None = None) -> list[dict[str, Any]]:
    """到期提醒（Day 4 调度展示）：next_time 已到且仍为 active 的提醒，按到期时间升序。"""
    now = now or datetime.now()
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, drug_name, dose, times, next_time, repeat_mode FROM reminder "
            "WHERE user_id = ? AND status = 'active' AND next_time IS NOT NULL",
            (user_id,),
        )
        rows = await cur.fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        try:
            due = datetime.strptime(r["next_time"], TIME_FMT)
        except (TypeError, ValueError):
            continue
        if due <= now:
            items.append({
                "reminder_id": int(r["id"]), "drug_name": r["drug_name"], "dose": r["dose"] or "",
                "times": r["times"], "next_time": r["next_time"],
                "overdue_minutes": int((now - due).total_seconds() // 60),
                "repeat_mode": r["repeat_mode"] or "daily",
            })
    items.sort(key=lambda x: x["next_time"])
    return items


async def list_metrics(user_id: int, limit: int = 30) -> list[dict[str, Any]]:
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, metric_type, sbp, dbp, value, unit, grade, grade_detail, source, measured_at "
            "FROM metric_record WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]
