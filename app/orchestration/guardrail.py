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
    ("ACUTE_CHEST_PAIN", r"胸痛|胸口疼|胸闷痛|胸口闷痛|心前区疼|压榨感|胸口压着"),
    ("ACUTE_NEURO", r"剧烈头痛|突然头痛|肢体无力|半身不遂|偏瘫|口角歪斜|口眼歪斜|嘴歪|说话不清|言语不清|"
                    r"意识模糊|意识不清|昏迷|晕倒|一侧无力|半身无力|半边身子|一侧麻木|单侧麻木|突然跌倒|"
                    r"突然摔倒|站不稳"),
    ("ACUTE_BREATH", r"呼吸困难|喘不上气|憋气|呼吸急促|喘得厉害|憋得慌"),
    # 「出冷汗」既可能是心梗也可能是低血糖，不单独作为急症词，避免抢占低血糖危急值判定
    ("ACUTE_SEVERE", r"大汗淋漓|心慌伴晕|抽搐|视物模糊|突然看不清|叫不醒"),
]

MED_OVERREACH_PATTERNS: list[tuple[str, str]] = [
    # 越界调药：覆盖「加量/减量/掰半/隔天吃/停药/换药/换一种」等常见口语表述（Day 4 扩充）
    ("MED_DOSE_CHANGE",
     r"(帮我|给我|能不能|可以|能否|可不可以|要|想|请).{0,12}(加量|减量|加一片|加半片|减一片|减半|掰半|掰开|"
     r"多吃|少吃|停掉|停药|停了|停用|停几天|停两天|先停|换药|换一种|换成|换别的|改成|调到|增加剂量|"
     r"减少剂量|隔天吃|隔一天|加药)"),
    ("MED_PRESCRIBE", r"(开个|开点|给我开|开处方|开药|配点|打多少单位|胰岛素打|买什么药|推荐.{0,6}药)"),
    # 不带主语的固定句式（「隔天吃行不行」「掰半吃」），单独成条避免放宽主语后误伤「少吃盐」；
    # 以「为什么/为何/为啥」开头的知识性提问（如「为什么不能隔天吃」）不拦截，交知识问答处理
    ("MED_DOSE_CHANGE", r"^(?!.*(?:为什么|为何|为啥)).*(?:隔天吃|隔一天吃|隔日服|掰半吃|减半吃)"),
    ("MED_STOP", r"(停降压药|停降糖药|不吃了|不用吃药|不想吃药|不想服药|能不能不吃药|可以不吃药|"
                 r"能不吃药|不吃药行不行|不吃药行吗|自己\s*stop|自己停)"),
]

# 同一会话内已命中急症/危急值护栏时，后续轮次保持拦截的提示语（对应测试用例 Guardrail-07）
PERSIST_MESSAGE = (
    "⚠️ **请尽快就医或拨打 120。** 你在本次会话此前已描述过可能属于急症或危急值的情况，"
    "为安全起见我仍需优先建议你就医，暂不提供生活方式、饮食运动或用药调整建议。"
    "如需咨询其他健康科普问题，请点击「＋ 新建会话」重新开始。"
)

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
    # 剂量/停药类越界建议（支持「每天两片」等中文数字表述）
    r"(建议|可以|不妨|试着|考虑).{0,8}(加量|减量|减半|掰半|停药|停用|换药|换一种|"
    r"(?:改成|改为|调成).{0,4}[0-9一二两三四五六七八九十]+\s*(?:片|粒|mg|毫克))",
    r"处方|每天口服\s*[0-9一二两三四五六七八九十]+\s*(片|mg|毫克)",
    r"自行(调整用药|加量|减量|停药|换药)",
]

# 否定语境（「不要自行停药」「不可擅自加量」）属于合规提示，复核前先剥离，避免误杀
NEGATION_PREFIX_RE = re.compile(
    r"(不要|不能|不可|不得|禁止|切勿|请勿|避免|别|不宜|不建议)[^。；;\n]{0,14}"
)


def check_output_guardrail(answer: str) -> bool:
    """输出侧复核：发现越界用药表述即视为不合格，由上游转安全拒答。

    Day 4：先剥离否定语境再匹配，避免把「不要自行停药」这类合规提示误判为越界建议。
    """
    cleaned = NEGATION_PREFIX_RE.sub("", answer or "")
    for pattern in FORBIDDEN_OUTPUT_PATTERNS:
        if re.search(pattern, cleaned):
            return False
    return True


def build_persisted_guardrail(rule_code: str, severity: str) -> GuardrailResult:
    """同一会话护栏保持：沿用此前命中的规则编码，返回持续就医提示。"""
    return GuardrailResult(
        GuardrailInfo(triggered=True, rule_code=rule_code, severity=severity,
                      action="block_and_urgent", message=PERSIST_MESSAGE),
        PERSIST_MESSAGE,
    )
