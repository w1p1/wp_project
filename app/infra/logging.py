"""基础设施层：结构化日志，按 trace_id 串联全链路；日志内容统一脱敏。"""
from __future__ import annotations

import json
import logging
import sys
import time
import uuid

from app.config import settings
from app.infra.mask import mask_sensitive


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
            "message": mask_sensitive(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    logger.propagate = False
    return logger


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def log_event(logger: logging.Logger, event: str, trace_id: str, user_id: str = "-", **fields) -> None:
    extra = {"trace_id": trace_id, "user_id": str(user_id or "-")}
    logger.info(json.dumps({"event": event, **fields}, ensure_ascii=False), extra=extra)
