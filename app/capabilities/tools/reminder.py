"""能力层工具：用药提醒设置与指标入库（第1天最小可运行实现）。"""
from __future__ import annotations

from typing import Any

from app.capabilities.tools.metric import classify_bp, classify_glucose
from app.data.db import get_conn


async def save_metric(user_id: int, metric_type: str, sbp: float | None = None,
                      dbp: float | None = None, value: float | None = None,
                      unit: str = "") -> dict[str, Any]:
    result = classify_bp(sbp, dbp) if metric_type == "bp" else classify_glucose(value or 0, "fasting")
    if not result.get("valid"):
        return {"saved": False, "error": result.get("error", "参数不合法")}
    async with get_conn() as conn:
        cur = await conn.execute(
            """INSERT INTO metric_record (user_id, metric_type, sbp, dbp, value, unit, grade, grade_detail, critical)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                user_id, metric_type, sbp, dbp, value, unit or ("mmHg" if metric_type == "bp" else "mmol/L"),
                result["grade"], result["hit_range"], 0,
            ),
        )
        metric_id = int(cur.lastrowid)
        await conn.commit()
    return {"saved": True, "metric_id": metric_id, "grade": result["grade"], "hit_range": result["hit_range"]}


async def set_reminder(user_id: int, drug_name: str, dose: str = "按医嘱", times: str = "08:00") -> dict[str, Any]:
    async with get_conn() as conn:
        cur = await conn.execute(
            "INSERT INTO reminder (user_id, drug_name, dose, times, next_time) VALUES (?,?,?,?,?)",
            (user_id, drug_name, dose, times, "2026-01-01 08:00:00"),
        )
        rid = int(cur.lastrowid)
        await conn.commit()
    return {"created": True, "reminder_id": rid, "drug_name": drug_name, "times": times,
            "note": "演示提醒：仅站内展示，不发送真实短信或电话"}
