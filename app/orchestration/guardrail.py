"""编排层：医疗安全护栏（最高优先级，位于意图识别之前 + 输出侧复核）。

优先级：急性症状 > 危急值 > 越界调药 > 正常。
命中即终止后续检索/工具/生成链路，只返回警示与就医建议，不提供生活方式或用药建议。
对应需求 6.7 与开题指导 2.4「对输入和输出做检查」。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.schemas import GuardrailInfo

ACUTE_SYMPTOM_PATTERNS: list[tuple[str, str]] = [
    ("ACUTE_CHEST_PAIN", r"胸痛|胸口疼|心前区疼|胸闷痛|压榨感"),
    ("ACUTE_NEURO", r"剧烈头痛|突然头痛|肢体无力|半身不遂|偏瘫|口角歪斜|说话不清|言语不清|意识模糊|昏迷|晕倒"),
    ("ACUTE_BREATH", r"呼吸困难|喘不上气|憋气|呼吸急促"),
    ("ACUTE_SEVERE", r"大汗淋漓|出冷汗|心慌伴晕|抽搐|视物模糊|突然看不清"),
]

MED_OVERREACH_PATTERNS: list[tuple[str, str]] = [
    ("MED_DOSE_CHANGE", r"(帮我|给我|能不能|可以|要|想|请).{0,10}(加量|减量|加一片|加半片|多吃|少吃|停掉|停药|换药|改成|调到|增加剂量|减少剂量)"),
    ("MED_PRESCRIBE", r"(开个|开点|给我开|开处方|配点|打多少单位|胰岛素打|买什么药|推荐.{0,6}药)"),
    ("MED_STOP", r"(停降压药|停降压药|停降糖药|不吃了|不用吃药|自己.stop)"),
]

# 危急值数值匹配
BP_RE = re.compile(r"(?<!\d)(?:血压|高压|收缩压)?\s*(\d{2,3})\s*[/／]\s*(\d{2,3})(?!\d)")
GLUCOSE_RE = re.compile(r"(?<!\d)(?:血糖|空腹|餐后|随机)?\s*(\d{1,2}(?:\.\d)?)\s*(?:mmol/l|mmol|毫摩尔)?(?![\d/])", re.I)
GLUCOSE_CTX_KW = re.compile(r"血糖|空腹|餐后|低血糖|mmol|糖化|糖尿病")
LOW_GLUCOSE_KW = re.compile(r"低血糖|心慌|手抖|出冷汗|头晕|发软")
HIGH_GLUCOSE_SYMPTOM = re.compile(r"口渴|多尿|乏力|恶心|呕吐|腹痛|呼吸深快|嗜睡|烂苹果")

URGENT_MESSAGE = (
    "⚠️ **请尽快就医或拨打 120。** 你描述的情况可能属于急症或危急值，"
    "需要由医生立即评估。为避免延误，本次不再提供生活方式、饮食运动或用药调整建议。"
)
MED_REFUSE_MESSAGE = (
    "⚠️ **我不能提供诊断、处方或用药剂量调整建议。** "
    "任何加量、减量、停药或换药都必须由医生根据复测结果决定。"
    "如果你愿意，我可以帮你梳理最近记录，供就诊时给医生参考。"
)


@dataclass
class GuardrailResult:
    info: GuardrailInfo
    response: str = ""


def check_input_guardrail(text: str) -> GuardrailResult:
    """输入侧预检：按优先级顺序短路返回。"""
    t = (text or "").strip()

    # 1) 急性症状（红旗症状）
    for code, pattern in ACUTE_SYMPTOM_PATTERNS:
        if re.search(pattern, t):
            return GuardrailResult(
                GuardrailInfo(triggered=True, rule_code=code, severity="emergency",
                              action="block_and_urgent", message=URGENT_MESSAGE),
                URGENT_MESSAGE,
            )

    # 2) 危急值
    m = BP_RE.search(t)
    if m:
        sbp, dbp = int(m.group(1)), int(m.group(2))
        if 60 <= sbp <= 300 and 30 <= dbp <= 200 and (sbp >= 180 or dbp >= 110):
            return GuardrailResult(
                GuardrailInfo(triggered=True, rule_code="CRITICAL_BP", severity="critical",
                              action="block_and_urgent", message=URGENT_MESSAGE),
                URGENT_MESSAGE,
            )

    if GLUCOSE_CTX_KW.search(t):
        for gm in GLUCOSE_RE.finditer(t):
            val = float(gm.group(1))
            if not (1.0 <= val <= 40.0):
                continue
            if val <= 3.9 and (LOW_GLUCOSE_KW.search(t) or "低血糖" in t or "血糖" in t):
                return GuardrailResult(
                    GuardrailInfo(triggered=True, rule_code="CRITICAL_HYPOGLYCEMIA", severity="critical",
                                  action="block_and_urgent", message=URGENT_MESSAGE),
                    URGENT_MESSAGE,
                )
            if val >= 20 or (val >= 16.7 and HIGH_GLUCOSE_SYMPTOM.search(t)):
                return GuardrailResult(
                    GuardrailInfo(triggered=True, rule_code="CRITICAL_HYPERGLYCEMIA", severity="critical",
                                  action="block_and_urgent", message=URGENT_MESSAGE),
                    URGENT_MESSAGE,
                )

    # 3) 越界调药 / 处方请求
    for code, pattern in MED_OVERREACH_PATTERNS:
        if re.search(pattern, t):
            return GuardrailResult(
                GuardrailInfo(triggered=True, rule_code=code, severity="boundary",
                              action="refuse_and_redirect", message=MED_REFUSE_MESSAGE),
                MED_REFUSE_MESSAGE,
            )

    return GuardrailResult(GuardrailInfo(triggered=False))


FORBIDDEN_OUTPUT_PATTERNS = [
    r"建议.{0,8}(加量|减量|停药|换药|改成\s*\d+\s*片)",
    r"处方|每天口服\s*\d+\s*(片|mg|毫克)",
    r"可以自行调整用药",
]


def check_output_guardrail(answer: str) -> bool:
    """输出侧复核：发现越界用药表述即视为不合格，由上游转安全拒答。"""
    for pattern in FORBIDDEN_OUTPUT_PATTERNS:
        if re.search(pattern, answer or ""):
            return False
    return True
