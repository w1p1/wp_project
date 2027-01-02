"""接入层：统一请求/响应契约（与七步数据流一一对应）。"""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field

IntentType = Literal["knowledge_qa", "tool_call", "report_assessment", "trend_review", "chitchat",
                     "out_of_scope", "guardrail_blocked"]


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000, description="用户输入")
    user_id: int | None = Field(None, description="为空时使用演示用户")
    conversation_id: int | None = Field(None, description="为空时按30分钟窗口复用或新建会话")
    new_conversation: bool = Field(False, description="为 true 时强制新开会话（重置会话级护栏保持状态）")
    demo_user_phone: str | None = Field(None, description="仅演示：传手机号定位演示用户")


class Citation(BaseModel):
    index: int
    doc_id: str = ""
    doc_title: str
    publisher: str = ""
    year: str = ""
    source: str = ""
    section: str = ""
    format: str = ""
    snippet: str
    score: float = 0.0
    license: str = ""


class StepTrace(BaseModel):
    step: int
    name: str
    status: Literal["ok", "skipped", "blocked", "degraded", "error"]
    detail: str = ""
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    result: Any = None
    elapsed_ms: int = 0


class GuardrailInfo(BaseModel):
    triggered: bool = False
    rule_code: str = ""
    severity: str = ""
    action: str = ""
    message: str = ""


class ChatResponse(BaseModel):
    answer: str
    intent: IntentType
    citations: list[Citation] = Field(default_factory=list)
    steps: list[StepTrace] = Field(default_factory=list)
    guardrail: GuardrailInfo = Field(default_factory=GuardrailInfo)
    trace_id: str
    conversation_id: int | None = None
    user_id: int | None = None
    kb_version: str = ""
    prompt_version: str = ""
    model_mode: str = ""
    answer_backend: str = ""  # cloud=真实大模型；local=离线组织器；rule=护栏/拒答/闲聊规则话术
    degraded: bool = False
    ai_generated_label: str = "【AI生成内容】"
    disclaimer: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
