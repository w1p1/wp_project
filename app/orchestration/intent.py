"""编排层：意图识别与路由（规则优先 + 置信度判定，第1天规则版）。

指导 2.2 要求至少区分四类：知识问答、工具调用、问卷/报告评估、闲聊与越界请求。
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.schemas import IntentType


@dataclass
class IntentResult:
    intent: IntentType
    confidence: float
    reason: str


TOOL_KW = re.compile(
    r"记录|录入|帮我记|设置了|提醒我|设个提醒|设提醒|设置提醒|吃药提醒|生成.{0,4}计划|随访计划|"
    r"查一下我的|我的最近|最近记录|好的.{0,8}提醒|帮我.{0,4}提醒|帮我设置|帮我设个|帮我定个"
)
ASSESS_KW = re.compile(
    r"量了|测了|血压.{0,6}\d|血糖.{0,6}\d|分级|判读|评估|达标吗|是不是高|正常吗|多少级|属于什么|"
    r"说错|记错|更正|纠正|其实是|应该是|改一下"
)
CHITCHAT_KW = re.compile(r"^(你好|您好|hi|hello|在吗|谢谢|感谢|你是谁|你能做什么|能帮我什么|再见)", re.I)
CHITCHAT_MED_KW = re.compile(r"血压|血糖|高血压|糖尿病|随访|用药|吃药|指标")
OUT_OF_SCOPE_KW = re.compile(r"股票|天气|旅游|理财|编程|写代码|是不是得了|给我确诊|帮我确诊|确诊我|诊断我|给我看病")


def classify_intent(text: str) -> IntentResult:
    t = (text or "").strip()
    if CHITCHAT_KW.match(t) and not CHITCHAT_MED_KW.search(t):
        return IntentResult("chitchat", 0.95, "寒暄/能力询问")
    if OUT_OF_SCOPE_KW.search(t):
        return IntentResult("out_of_scope", 0.90, "超出慢病自我管理范围或诊断请求")
    if TOOL_KW.search(t):
        return IntentResult("tool_call", 0.88, "命中指标记录/随访计划/提醒关键词")
    if ASSESS_KW.search(t):
        return IntentResult("report_assessment", 0.86, "命中指标判读/分级评估关键词")
    if re.search(r"怎么|什么|为什么|可以吗|饮食|运动|盐|随访|目标|低血糖|高血压|糖尿病|用药|依从性", t):
        return IntentResult("knowledge_qa", 0.85, "命中健康知识问答关键词")
    return IntentResult("knowledge_qa", 0.50, "置信度不足，需澄清")
