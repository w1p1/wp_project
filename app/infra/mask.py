"""基础设施层：隐私脱敏工具，保证日志与导出不含完整手机号等敏感信息。"""
from __future__ import annotations

import re

PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}\d{3}[\dXx])(?!\d)")


def mask_phone(text: str) -> str:
    return PHONE_RE.sub(lambda m: f"{m.group(1)[:3]}****{m.group(1)[-4:]}", text or "")


def mask_sensitive(text: str) -> str:
    """日志落盘前统一调用；手机号与身份证号脱敏。"""
    out = mask_phone(text or "")
    return ID_CARD_RE.sub(lambda m: f"{m.group(1)[:6]}********{m.group(1)[-4:]}", out)
