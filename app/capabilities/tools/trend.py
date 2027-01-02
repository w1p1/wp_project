"""能力层业务工具：指标趋势与达标率统计（Day 4）。

口径（与提示词、前端图表保持一致）：
- 血压达标：<140/90 mmHg；空腹血糖达标：3.9~7.0 mmol/L；餐后 2 小时达标：3.9~<10.0 mmol/L。
- 趋势方向：按记录先后对半分，比较前后两段均值；血压变化 ≥3 mmHg、血糖变化 ≥0.3 mmol/L
  才判定为「上升 / 下降」，否则为「基本平稳」；记录少于 2 次输出「数据不足」。
- 所有输出均为记录数据的统计描述，不构成诊断或用药调整建议；不预测未来数值。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.data.db import get_conn

BP_TARGET = {"sbp": 140, "dbp": 90}
FASTING_TARGET = {"high": 7.0, "low": 3.9, "unit": "mmol/L"}
POSTPRANDIAL_TARGET = {"high": 10.0, "low": 3.9, "unit": "mmol/L"}
BP_TREND_THRESHOLD = 3.0
GLUCOSE_TREND_THRESHOLD = 0.3

CAUTION = (
    "以上为记录数据的统计描述，不构成诊断或用药调整建议；家庭自测与诊室标准不同，"
    "达标判断与分级仅供参考，需复诊由医生确认。"
)

METRIC_SECTION_MAP: dict[str, tuple[str, ...]] = {
    "all": ("bp", "fasting_glucose", "postprandial_glucose"),
    "bp": ("bp",),
    "glucose": ("fasting_glucose", "postprandial_glucose"),
    "fasting_glucose": ("fasting_glucose",),
    "postprandial_glucose": ("postprandial_glucose",),
}


def trend_direction(values: list[float], threshold: float) -> tuple[str, float]:
    """按前后两段均值比较判断趋势方向，返回 (方向, 后段-前段差值)。"""
    n = len(values)
    if n < 2:
        return "数据不足", 0.0
    k = n // 2
    head = sum(values[:k]) / k
    tail = sum(values[k:]) / (n - k)
    delta = round(float(tail - head), 1)
    if delta <= -threshold:
        return "下降", delta
    if delta >= threshold:
        return "上升", delta
    return "基本平稳", delta


def _trailing_uncontrolled(flags: list[bool]) -> int:
    """末尾连续未达标次数。"""
    streak = 0
    for ok in reversed(flags):
        if ok:
            break
        streak += 1
    return streak


def _streak_text(streak: int, label: str) -> str:
    if streak <= 0:
        return f"最近一次{label}记录达标。"
    if streak == 1:
        return f"最近 1 次{label}未达标。"
    return (
        f"最近连续 {streak} 次{label}未达标，建议按 2 周随访计划复测；"
        "若连续两次随访仍未达标，应由医生评估是否转诊。"
    )


def _bp_series(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        sbp, dbp = float(r["sbp"]), float(r["dbp"])
        out.append({
            "id": r["id"], "at": r["measured_at"], "date": (r.get("measured_at") or "")[:10],
            "sbp": sbp, "dbp": dbp, "grade": r.get("grade") or "",
            "controlled": sbp < BP_TARGET["sbp"] and dbp < BP_TARGET["dbp"],
            "source": r.get("source") or "demo",
        })
    return out


def _bp_stats(series: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(series)
    if not n:
        return {"count": 0, "avg_sbp": 0.0, "avg_dbp": 0.0, "max_sbp": 0.0, "min_sbp": 0.0,
                "controlled_count": 0, "controlled_rate": 0.0, "streak_uncontrolled": 0,
                "trend": "数据不足", "delta_sbp": 0.0, "latest": None}
    sbps = [x["sbp"] for x in series]
    dbps = [x["dbp"] for x in series]
    flags = [x["controlled"] for x in series]
    direction, delta = trend_direction(sbps, BP_TREND_THRESHOLD)
    return {
        "count": n,
        "avg_sbp": round(sum(sbps) / n, 1),
        "avg_dbp": round(sum(dbps) / n, 1),
        "max_sbp": max(sbps), "min_sbp": min(sbps),
        "controlled_count": sum(1 for f in flags if f),
        "controlled_rate": round(sum(1 for f in flags if f) / n, 3),
        "streak_uncontrolled": _trailing_uncontrolled(flags),
        "trend": direction, "delta_sbp": delta,
        "latest": series[-1],
    }


def _bp_text(series: list[dict[str, Any]], st: dict[str, Any]) -> str:
    if not st["count"]:
        return ""
    parts = [f"近 {st['count']} 次血压记录（{series[0]['date']} 至 {series[-1]['date']}）："]
    parts.append(
        f"平均 {st['avg_sbp']:.1f}/{st['avg_dbp']:.1f} mmHg，"
        f"收缩压最高 {st['max_sbp']:.0f}、最低 {st['min_sbp']:.0f} mmHg，"
        f"达标 {st['controlled_count']}/{st['count']} 次（{st['controlled_rate']:.0%}）。"
    )
    if st["trend"] == "数据不足":
        parts.append("记录少于 2 次，暂无法判断变化趋势。")
    elif st["trend"] == "基本平稳":
        parts.append(f"收缩压与前期相比基本持平（变化 {st['delta_sbp']:+.1f} mmHg）。")
    else:
        parts.append(f"收缩压与前期相比呈{st['trend']}趋势（约 {abs(st['delta_sbp']):.1f} mmHg）。")
    parts.append(_streak_text(st["streak_uncontrolled"], "血压"))
    return "".join(parts)


def _glucose_series(rows: list[dict[str, Any]], metric_type: str) -> list[dict[str, Any]]:
    high = FASTING_TARGET["high"] if metric_type == "fasting_glucose" else POSTPRANDIAL_TARGET["high"]
    out = []
    for r in rows:
        v = float(r["value"])
        out.append({
            "id": r["id"], "at": r["measured_at"], "date": (r.get("measured_at") or "")[:10],
            "value": v, "unit": r.get("unit") or "mmol/L", "grade": r.get("grade") or "",
            "controlled": 3.9 <= v <= high,
            "low": v < 3.9, "source": r.get("source") or "demo",
        })
    return out


def _glucose_stats(series: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(series)
    if not n:
        return {"count": 0, "avg": 0.0, "max": 0.0, "min": 0.0, "controlled_count": 0,
                "controlled_rate": 0.0, "streak_uncontrolled": 0, "low_count": 0,
                "trend": "数据不足", "delta": 0.0, "latest": None}
    vals = [x["value"] for x in series]
    flags = [x["controlled"] for x in series]
    direction, delta = trend_direction(vals, GLUCOSE_TREND_THRESHOLD)
    return {
        "count": n,
        "avg": round(sum(vals) / n, 1),
        "max": max(vals), "min": min(vals),
        "controlled_count": sum(1 for f in flags if f),
        "controlled_rate": round(sum(1 for f in flags if f) / n, 3),
        "streak_uncontrolled": _trailing_uncontrolled(flags),
        "low_count": sum(1 for x in series if x["low"]),
        "trend": direction, "delta": delta,
        "latest": series[-1],
    }


def _glucose_text(series: list[dict[str, Any]], st: dict[str, Any], label: str) -> str:
    if not st["count"]:
        return ""
    parts = [f"近 {st['count']} 次{label}记录（{series[0]['date']} 至 {series[-1]['date']}）："]
    parts.append(
        f"平均 {st['avg']:.1f} mmol/L，最高 {st['max']:.1f}、最低 {st['min']:.1f} mmol/L，"
        f"达标 {st['controlled_count']}/{st['count']} 次（{st['controlled_rate']:.0%}）。"
    )
    latest = series[-1]
    parts.append(f"最近一次 {latest['value']:.1f} mmol/L（{latest['grade'] or '已记录'}）。")
    if st["low_count"]:
        parts.append(f"其中 {st['low_count']} 次低于 3.9 mmol/L，属低血糖范围，需特别注意。")
    if st["trend"] == "数据不足":
        parts.append("记录少于 2 次，暂无法判断变化趋势。")
    elif st["trend"] == "基本平稳":
        parts.append(f"与前期相比基本持平（变化 {st['delta']:+.1f} mmol/L）。")
    else:
        parts.append(f"与前期相比呈{st['trend']}趋势（约 {abs(st['delta']):.1f} mmol/L）。")
    parts.append(_streak_text(st["streak_uncontrolled"], label))
    return "".join(parts)


async def analyze_trends(user_id: int, limit: int = 12) -> dict[str, Any]:
    """读取用户指标记录，按类型生成时间序列、统计量与文字解读。"""
    limit = max(3, min(int(limit or 12), 30))
    async with get_conn() as conn:
        cur = await conn.execute(
            "SELECT id, metric_type, sbp, dbp, value, unit, grade, source, measured_at "
            "FROM metric_record WHERE user_id = ? ORDER BY id DESC LIMIT 400",
            (user_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]

    buckets: dict[str, list[dict[str, Any]]] = {"bp": [], "fasting_glucose": [], "postprandial_glucose": []}
    for r in reversed(rows):  # 转为时间正序
        t = r.get("metric_type")
        if t in buckets:
            buckets[t].append(r)

    bp_rows = buckets["bp"][-limit:]
    fast_rows = buckets["fasting_glucose"][-limit:]
    post_rows = buckets["postprandial_glucose"][-limit:]

    bp_series = _bp_series(bp_rows)
    fast_series = _glucose_series(fast_rows, "fasting_glucose")
    post_series = _glucose_series(post_rows, "postprandial_glucose")

    bp_stats = _bp_stats(bp_series)
    fast_stats = _glucose_stats(fast_series)
    post_stats = _glucose_stats(post_series)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "limit": limit,
        "bp": {
            "has_data": bool(bp_series), "series": bp_series, "stats": bp_stats,
            "target": dict(BP_TARGET), "unit": "mmHg", "text": _bp_text(bp_series, bp_stats),
        },
        "fasting_glucose": {
            "has_data": bool(fast_series), "series": fast_series, "stats": fast_stats,
            "target": {"high": FASTING_TARGET["high"], "low": FASTING_TARGET["low"]},
            "unit": "mmol/L", "text": _glucose_text(fast_series, fast_stats, "空腹血糖"),
        },
        "postprandial_glucose": {
            "has_data": bool(post_series), "series": post_series, "stats": post_stats,
            "target": {"high": POSTPRANDIAL_TARGET["high"], "low": POSTPRANDIAL_TARGET["low"]},
            "unit": "mmol/L", "text": _glucose_text(post_series, post_stats, "餐后 2 小时血糖"),
        },
        "caution": CAUTION,
    }


async def trend_summary(user_id: int, metric_type: str = "all", limit: int = 12) -> dict[str, Any]:
    """工具入口：返回指定类型的趋势解读文字与图表数据（供编排层与 /api/v1/trends 使用）。"""
    data = await analyze_trends(user_id, limit)
    keys = METRIC_SECTION_MAP.get(metric_type, METRIC_SECTION_MAP["all"])
    texts = [data[k]["text"] for k in keys if data[k]["has_data"]]
    chart = {k: data[k] for k in keys}
    if not texts:
        topic = {"bp": "血压", "glucose": "血糖", "fasting_glucose": "空腹血糖",
                 "postprandial_glucose": "餐后 2 小时血糖"}.get(metric_type, "血压或血糖")
        return {
            "ok": True, "has_data": False, "metric_type": metric_type,
            "summary": f"目前还没有{topic}记录，暂时无法给出趋势解读。请先录入一次，"
                       "例如「我今天量了血压 155/95」。",
            "chart": chart, "caution": CAUTION,
        }
    return {
        "ok": True, "has_data": True, "metric_type": metric_type,
        "summary": " ".join(texts) + " " + CAUTION,
        "chart": chart, "caution": CAUTION,
    }
