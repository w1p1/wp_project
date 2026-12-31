"""编排层：多轮上下文继承、指代消解与指标纠错识别（Day 3）。

设计目标（对应计划第 3 天）：多轮追问 ≥3 轮、指代消解、指标纠错，全部走确定性规则，
不依赖大模型也能工作，方便单元测试与离线演示：

1. 主题继承：本轮出现「血压/高血压」或「血糖/糖尿病」词则取本轮主题；否则回看最近几条
   用户消息，继承最近一次主题（血压 / 血糖）。
2. 指代消解：本轮没有病种词、却带追问线索（「那…」「…呢」「控制目标」「多久一次」等）时，
   把继承到的主题词补回问题开头，得到 effective_question 供意图识别、工具解析与检索使用。
   例：「那控制目标是多少？」（上文空腹血糖）→「空腹血糖 控制目标是多少？」。
3. 指标纠错：本轮出现「说错了 / 其实是 / 更正」等表述时标记 correction，由流水线按更正
   路径更新最近一条指标记录并重新判读。
4. 轮次统计：返回本轮是会话内第几轮用户提问，写入第 1 步轨迹便于演示多轮。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.capabilities.rag import DOMAIN_TERMS
from app.capabilities.tools.metric import parse_metric_from_text

BP_RE = re.compile(r"血压|高血压|收缩压|舒张压|高压|低压|降压")
GLUCOSE_RE = re.compile(r"血糖|空腹|餐后|糖尿病|糖化|低血糖|胰岛素|控糖")

# 承接上文的追问线索（本轮无病种词时用于判断是否属于多轮追问）
FOLLOWUP_CUE_RE = re.compile(
    r"^(那|那么|还有|另外|它|这个|那个|这种|上述|刚才|然后)|呢[？?]?$|"
    r"控制目标|目标是多少|多久随访|随访频率|多久一次|多久复查|注意事项|注意什么|"
    r"怎么办|怎么吃|能吃|可以吃|吃什么|要吃药|复查|转诊|有什么危害|什么原因|会怎样|要不要"
)
# 去掉句首承接词，避免拼接后变成「血压 那控制目标是多少」
LEADING_FILLER_RE = re.compile(r"^(那如果|那么|那它|那|它|这个|那个|这种|上述|刚才|还有|另外|然后|如果)+")

CORRECTION_RE = re.compile(r"说错|记错|写错|填错|更正|纠正|不对|应该是|其实是|改一下|改成|改为")

# 明显不属于慢病话题的句子：不做指代补全，交给护栏/超纲/拒答处理
OFF_TOPIC_RE = re.compile(r"股票|天气|旅游|理财|编程|写代码|食堂|讲个笑话|新闻|电影|音乐")
CHITCHAT_RE = re.compile(r"^(你好|您好|hi|hello|在吗|谢谢|感谢|你是谁|再见)", re.I)

MAX_HISTORY_TURNS = 4


@dataclass
class DialogueContext:
    turn: int = 1
    subject: str = ""               # "bp" | "glucose" | ""
    subject_label: str = ""         # "血压" | "血糖"
    effective_question: str = ""    # 供意图 / 工具 / 检索使用的问题
    rewritten: bool = False
    is_followup: bool = False
    correction: bool = False
    resolved_ref: str = ""          # 指代来源说明，如「第1轮：什么是空腹血糖」
    resolved_index: int = 0         # 承接的历史用户消息序号（1 起）
    last_metric: dict[str, Any] | None = None

    @property
    def summary(self) -> str:
        if self.rewritten:
            return f"第{self.turn}轮，指代消解：'{self.effective_question}'（承接{self.resolved_ref}）"
        if self.is_followup:
            return f"第{self.turn}轮，多轮追问（主题：{self.subject_label}）"
        if self.turn > 1:
            return f"第{self.turn}轮，主题：{self.subject_label or '未识别'}"
        return f"第{self.turn}轮"


def _user_turns(history: list[dict[str, str]]) -> list[str]:
    return [m.get("content", "") for m in history if m.get("role") == "user" and m.get("content")]


def _has_domain_word(text: str) -> bool:
    return any(term in text for term in DOMAIN_TERMS)


def resolve_context(question: str, history: list[dict[str, str]]) -> DialogueContext:
    q = (question or "").strip()
    turns = _user_turns(history)
    ctx = DialogueContext(turn=len(turns) + 1, effective_question=q)

    # 1) 主题判定：本轮明确词优先，否则继承上文最近一次主题
    if BP_RE.search(q):
        ctx.subject, ctx.subject_label = "bp", "血压"
    elif GLUCOSE_RE.search(q):
        ctx.subject, ctx.subject_label = "glucose", "血糖"
    else:
        start = len(turns) - 1
        end = max(-1, len(turns) - 1 - MAX_HISTORY_TURNS)
        for idx in range(start, end, -1):
            t = turns[idx]
            if BP_RE.search(t):
                ctx.subject, ctx.subject_label = "bp", "血压"
                ctx.resolved_ref, ctx.resolved_index = f"第{idx + 1}轮：{t[:24]}", idx + 1
                break
            if GLUCOSE_RE.search(t):
                ctx.subject, ctx.subject_label = "glucose", "血糖"
                ctx.resolved_ref, ctx.resolved_index = f"第{idx + 1}轮：{t[:24]}", idx + 1
                break

    # 2) 纠错识别
    ctx.correction = bool(CORRECTION_RE.search(q))

    # 3) 指代消解
    has_topic_word = bool(BP_RE.search(q))
    has_topic_word = has_topic_word or bool(GLUCOSE_RE.search(q))
    skip = bool(CHITCHAT_RE.search(q) or OFF_TOPIC_RE.search(q))
    if ctx.subject and not has_topic_word and not skip and _user_turns(history):
        cue = bool(FOLLOWUP_CUE_RE.search(q))
        starts_pronoun = bool(re.match(r"^(那它|它|这个|那个|这种|上述|刚才的|上面的)", q))
        starts_continuation = bool(re.match(r"^(那|那么|还有|另外)", q))
        has_domain = _has_domain_word(q)
        # 情况一：带指代词（那它/它/这个）——即使含「随访/饮食」等泛领域词也补回主题；
        # 情况二：承接词或追问句式，且本轮没有命中任何领域词（如「那控制目标是多少？」）；
        # 情况三：指标纠错句但没有带病种词（如「我说错了，其实是 145/90」），补回主题才能解析数值。
        should_rewrite = (
            starts_pronoun
            or ((cue or starts_continuation) and not has_domain)
            or (ctx.correction and not has_topic_word)
        )
        if should_rewrite:
            stem = LEADING_FILLER_RE.sub("", q).strip()
            if stem:
                ctx.effective_question = f"{ctx.subject_label} {stem}"
                ctx.rewritten = True
                ctx.is_followup = True
            else:
                ctx.is_followup = True

    # 4) 上一轮指标槽位（供无新数值的追问复用）
    for t in reversed(turns[-MAX_HISTORY_TURNS:]):
        pm = parse_metric_from_text(t)
        if pm:
            ctx.last_metric = pm
            break
    return ctx
