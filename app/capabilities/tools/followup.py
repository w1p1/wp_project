"""能力层业务工具：随访计划生成（指南规则 + 演示简化，须标注演示口径）。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def followup_rule(controlled: bool, consecutive_uncontrolled: int = 0,
                  recent_med_change: bool = False, condition: str = "高血压") -> dict[str, Any]:
    """返回随访频率、下次日期、随访项目与转诊提示。"""
    if controlled:
        frequency = "每3个月随访1次（达标稳定）"
        days = 90
    elif recent_med_change:
        frequency = "2~4周随访1次（新确诊或近4周调整用药）"
        days = 28
    else:
        frequency = "2周随访1次（未达标；指南为2~4周，此处为演示简化规则）"
        days = 14

    referral = ""
    if consecutive_uncontrolled >= 2:
        referral = "连续2次随访未达标，建议转诊至上级医院或心内科/内分泌科评估"
    elif not controlled and days == 14:
        referral = "如持续未达标或出现不适，请及时到基层医疗卫生机构就诊"

    items = ["复测血压/血糖并记录", "核对用药依从性与漏服情况", "评估饮食、运动与体重变化"]
    if condition == "糖尿病":
        items.append("核查低血糖发生情况与足部症状")
    else:
        items.append("核查靶器官损害相关症状")

    return {
        "frequency": frequency,
        "next_followup_at": (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d"),
        "items": items,
        "referral_tip": referral,
        "rule_note": "随访间隔按指南整理，未达标统一2周属教学演示简化，实际以医生安排为准",
    }
