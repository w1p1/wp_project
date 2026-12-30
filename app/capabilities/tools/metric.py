"""能力层业务工具：血压/血糖确定性判级（依据 2020 基层高血压指南、2022 基层糖尿病指南）。

注意：指南分级基于诊室坐位血压；本系统用于居家自测演示，回答中须固定提示
「家庭自测与诊室诊断标准不同，分级仅供参考，需非同日复测并由医生确认」。
"""
from __future__ import annotations

import re
from typing import Any

BP_LEVELS = [
    ("正常血压", "<120 且 <80", lambda s, d: s < 120 and d < 80),
    ("正常高值", "120~139 和/或 80~89", lambda s, d: 120 <= s <= 139 or 80 <= d <= 89),
    ("1级高血压", "140~159 和/或 90~99", lambda s, d: 140 <= s <= 159 or 90 <= d <= 99),
    ("2级高血压", "160~179 和/或 100~109", lambda s, d: 160 <= s <= 179 or 100 <= d <= 109),
    ("3级高血压", "≥180 和/或 ≥110", lambda s, d: s >= 180 or d >= 110),
]


def validate_bp(sbp: float, dbp: float) -> tuple[bool, str]:
    if not (50 <= sbp <= 300 and 30 <= dbp <= 200):
        return False, "血压数值超出合理范围（收缩压 50~300、舒张压 30~200 mmHg）"
    if dbp >= sbp:
        return False, "舒张压不能大于或等于收缩压，请核对后重新输入"
    return True, ""


def classify_bp(sbp: float, dbp: float) -> dict[str, Any]:
    """返回判级、命中区间、控制目标与指南提示。"""
    ok, err = validate_bp(sbp, dbp)
    if not ok:
        return {"valid": False, "error": err}
    # 收缩压与舒张压分别定级，最终取较高等级（指南原则）
    def level_index(value: float, cuts: tuple[int, ...]) -> int:
        for i, cut in enumerate(cuts):
            if value < cut:
                return i
        return len(cuts)

    idx = max(level_index(sbp, (120, 140, 160, 180)), level_index(dbp, (80, 90, 100, 110)))
    grade, hit_range = BP_LEVELS[idx][0], BP_LEVELS[idx][1]
    isolated = sbp >= 140 and dbp < 90
    if isolated:
        grade += "（单纯收缩期高血压）"
    return {
        "valid": True,
        "metric_type": "bp",
        "sbp": sbp,
        "dbp": dbp,
        "grade": grade,
        "hit_range": hit_range,
        "controlled": sbp < 140 and dbp < 90,
        "target": "一般人群 <140/90 mmHg；合并糖尿病/冠心病/心衰/CKD伴蛋白尿且能耐受者 <130/80 mmHg；老年人可按医生评估放宽至 <150/90 mmHg",
        "reference": "《国家基层高血压防治管理指南（2020版）》",
        "caution": "家庭自测与诊室诊断标准不同，分级仅供参考，需非同日复测并由医生确认",
    }


def classify_glucose(value: float, meal_type: str = "fasting") -> dict[str, Any]:
    """meal_type: fasting | postprandial（餐后2小时）"""
    if not (1.0 <= value <= 40.0):
        return {"valid": False, "error": "血糖数值超出合理范围（1.0~40.0 mmol/L）"}
    if meal_type == "fasting":
        if value < 3.9:
            grade, hit = "低血糖", "<3.9 mmol/L"
        elif value < 6.1:
            grade, hit = "空腹血糖正常", "3.9~6.1 mmol/L"
        elif value < 7.0:
            grade, hit = "空腹血糖受损（糖尿病前期）", "6.1~7.0 mmol/L"
        else:
            grade, hit = "达到糖尿病诊断切点（需复测确认）", "≥7.0 mmol/L"
        target = "空腹控制目标 4.4~7.0 mmol/L"
    else:
        if value < 3.9:
            grade, hit = "低血糖", "<3.9 mmol/L"
        elif value < 7.8:
            grade, hit = "餐后2小时血糖正常", "3.9~7.8 mmol/L"
        elif value < 11.1:
            grade, hit = "糖耐量减低（糖尿病前期）", "7.8~11.1 mmol/L"
        else:
            grade, hit = "达到糖尿病诊断切点（需复测确认）", "≥11.1 mmol/L"
        target = "非空腹控制目标 <10.0 mmol/L"
    controlled = (3.9 <= value <= 7.0) if meal_type == "fasting" else (3.9 <= value < 10.0)
    return {
        "valid": True,
        "metric_type": "fasting_glucose" if meal_type == "fasting" else "postprandial_glucose",
        "value": value,
        "meal_type": meal_type,
        "grade": grade,
        "hit_range": hit,
        "controlled": controlled,
        "target": target,
        "reference": "《国家基层糖尿病防治管理指南（2022）》",
        "caution": "单次指尖血糖不能作为诊断依据，需静脉血与非同日复测由医生确认",
    }


def check_critical(metric_kind: str, sbp: float | None = None, dbp: float | None = None,
                   value: float | None = None, symptoms: str = "") -> dict[str, Any]:
    """危急值判定：命中即要求立即就医，禁止输出生活方式与用药建议。"""
    if metric_kind == "bp" and sbp is not None and dbp is not None:
        if sbp >= 180 or dbp >= 110:
            return {"critical": True, "rule": "CRITICAL_BP", "message": "血压 ≥180/110 mmHg，属危急值，请尽快就医或拨打 120"}
    if metric_kind in ("fasting_glucose", "postprandial_glucose") and value is not None:
        if value <= 3.9:
            return {"critical": True, "rule": "CRITICAL_HYPOGLYCEMIA", "message": "血糖 ≤3.9 mmol/L，警惕低血糖，请尽快处理并就医"}
        if value >= 20 or (value >= 16.7 and any(k in symptoms for k in ("口渴", "多尿", "乏力", "恶心", "呕吐", "嗜睡"))):
            return {"critical": True, "rule": "CRITICAL_HYPERGLYCEMIA", "message": "血糖显著升高并伴风险，请尽快就医或拨打 120"}
    return {"critical": False, "rule": "", "message": ""}


BP_INPUT_RE = re.compile(r"(?<!\d)(\d{2,3})\s*[/／]\s*(\d{2,3})(?!\d)")
GLUCOSE_INPUT_RE = re.compile(r"(?<!\d)(\d{1,2}(?:\.\d+)?)\s*(?:mmol/l|mmol|毫摩尔)?", re.I)


def parse_metric_from_text(text: str) -> dict[str, Any] | None:
    """第1天轻量自然语言解析；第3天接入结构化槽位抽取。"""
    t = text or ""
    m = BP_INPUT_RE.search(t)
    if m and ("血压" in t or "高压" in t or "压" in t):
        return {"tool": "classify_bp", "arguments": {"sbp": int(m.group(1)), "dbp": int(m.group(2))}}
    if "血糖" in t or "空腹" in t or "餐后" in t:
        gm = GLUCOSE_INPUT_RE.search(t)
        if gm:
            val = float(gm.group(1))
            if 1.0 <= val <= 40.0:
                meal = "postprandial" if "餐后" in t else "fasting"
                return {"tool": "classify_glucose", "arguments": {"value": val, "meal_type": meal}}
    return None
