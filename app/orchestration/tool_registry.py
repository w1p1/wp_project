"""编排层：工具白名单、参数三重校验、超时重试 1 次、调用留痕。

对应需求 6.6：不允许白名单外调用；参数缺失追问不臆造；超时 3 秒重试 1 次；
返回非法值拒绝执行并记日志；单请求最多 6 步、同参同工具连续 2 次中断防死循环。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable

from app.capabilities.rag import RAGService
from app.capabilities.tools.followup import complete_followup, create_followup_plan, followup_rule
from app.capabilities.tools.knowledge_search import knowledge_search
from app.capabilities.tools.metric import check_critical, classify_bp, classify_glucose
from app.capabilities.tools.reminder import (
    checkin_reminder, missed_reminders, save_metric, set_reminder, snooze_reminder,
)
from app.capabilities.tools.trend import trend_summary
from app.config import settings
from app.data.db import get_conn
from app.infra.logging import get_logger

logger = get_logger(__name__)


class ToolValidationError(ValueError):
    pass


def get_reference_range(metric_type: str = "bp") -> dict[str, Any]:
    if metric_type == "bp":
        return {
            "reference": "《国家基层高血压防治管理指南（2020版）》",
            "target": "一般 <140/90 mmHg；合并糖尿病/冠心病/心衰/CKD伴蛋白尿且耐受者 <130/80 mmHg",
            "caution": "家庭自测与诊室诊断标准不同，分级仅供参考",
        }
    return {
        "reference": "《国家基层糖尿病防治管理指南（2022）》",
        "target": "空腹 4.4~7.0 mmol/L；非空腹 <10.0 mmol/L",
        "caution": "单次指尖血糖不能作为诊断依据",
    }


def _check_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """三重校验：必填项、类型、值域。"""
    rules: dict[str, dict[str, Any]] = {
        "knowledge_search": {"required": ["query"], "str": ["query"]},
        "classify_bp": {"required": ["sbp", "dbp"], "num": ["sbp", "dbp"], "range": {"sbp": (50, 300), "dbp": (30, 200)}},
        "classify_glucose": {"required": ["value"], "num": ["value"], "range": {"value": (1, 40)},
                             "enum": {"meal_type": ("fasting", "postprandial")}},
        "check_critical": {"required": ["metric_kind"], "enum": {"metric_kind": ("bp", "fasting_glucose", "postprandial_glucose")}},
        "followup_rule": {"required": ["controlled"], "bool": ["controlled"]},
        "save_metric": {"required": ["user_id", "metric_type"], "int": ["user_id"],
                        "enum": {"metric_type": ("bp", "fasting_glucose", "postprandial_glucose")},
                        "bool": ["corrected"]},
        "set_reminder": {"required": ["user_id", "drug_name"], "int": ["user_id"], "str": ["drug_name"],
                         "enum": {"repeat_mode": ("daily", "once")}},
        "get_reference_range": {"enum": {"metric_type": ("bp", "glucose")}},
        # ===== Day 3：随访与提醒完整生命周期 =====
        "create_followup_plan": {"required": ["user_id", "controlled"], "int": ["user_id"], "bool": ["controlled"]},
        "complete_followup": {"required": ["user_id", "plan_id", "achieved"],
                              "int": ["user_id", "plan_id"], "bool": ["achieved"]},
        "checkin_reminder": {"required": ["user_id", "reminder_id"], "int": ["user_id", "reminder_id"]},
        "snooze_reminder": {"required": ["user_id", "reminder_id"], "int": ["user_id", "reminder_id", "minutes"]},
        "missed_reminders": {"required": ["user_id"], "int": ["user_id", "days"]},
        # ===== Day 4：趋势与达标率统计 =====
        "trend_summary": {"required": ["user_id"], "int": ["user_id", "limit"],
                          "enum": {"metric_type": ("all", "bp", "glucose", "fasting_glucose",
                                                   "postprandial_glucose")}},
    }
    if name not in rules:
        raise ToolValidationError(f"工具 {name} 不在白名单内，拒绝执行")
    spec = rules[name]
    for k in spec.get("required", []):
        if k not in args or args[k] is None or args[k] == "":
            raise ToolValidationError(f"工具 {name} 缺少必填参数 {k}，请追问用户补充，不得臆造")
    for k in spec.get("num", []):
        if k in args:
            try:
                args[k] = float(args[k])
            except (TypeError, ValueError) as exc:
                raise ToolValidationError(f"参数 {k} 必须为数值") from exc
    for k in spec.get("int", []):
        if k in args:
            try:
                args[k] = int(args[k])
            except (TypeError, ValueError) as exc:
                raise ToolValidationError(f"参数 {k} 必须为整数") from exc
    for k in spec.get("str", []):
        if k in args and not isinstance(args[k], str):
            raise ToolValidationError(f"参数 {k} 必须为字符串")
    for k in spec.get("bool", []):
        if k in args and not isinstance(args[k], bool):
            raise ToolValidationError(f"参数 {k} 必须为布尔值")
    for k, (lo, hi) in spec.get("range", {}).items():
        if k in args and not (lo <= float(args[k]) <= hi):
            raise ToolValidationError(f"参数 {k} 超出值域 [{lo}, {hi}]")
    for k, allowed in spec.get("enum", {}).items():
        if k in args and args[k] not in allowed:
            raise ToolValidationError(f"参数 {k} 只允许取值 {allowed}")
    return args


class ToolRegistry:
    def __init__(self, rag: RAGService | None = None):
        self.rag = rag or RAGService()
        self._tools: dict[str, Callable] = {
            "knowledge_search": self._knowledge_search,
            "classify_bp": lambda **kw: classify_bp(kw["sbp"], kw["dbp"]),
            "classify_glucose": lambda **kw: classify_glucose(kw["value"], kw.get("meal_type", "fasting")),
            "check_critical": lambda **kw: check_critical(
                kw["metric_kind"], kw.get("sbp"), kw.get("dbp"), kw.get("value"), kw.get("symptoms", "")
            ),
            "followup_rule": lambda **kw: followup_rule(
                kw["controlled"], kw.get("consecutive_uncontrolled", 0),
                kw.get("recent_med_change", False), kw.get("condition", "高血压")
            ),
            # 异步工具直接挂协程函数，由 call() 走 async 分支 await，不能包 lambda（否则拿到未 await 的协程）
            "save_metric": save_metric,
            "set_reminder": set_reminder,
            "get_reference_range": lambda **kw: get_reference_range(kw.get("metric_type", "bp")),
            "create_followup_plan": create_followup_plan,
            "complete_followup": complete_followup,
            "checkin_reminder": checkin_reminder,
            "snooze_reminder": snooze_reminder,
            "missed_reminders": missed_reminders,
            "trend_summary": trend_summary,
        }

    async def _knowledge_search(self, **kw):
        return await knowledge_search(kw["query"], self.rag)

    @property
    def whitelist(self) -> list[str]:
        return sorted(self._tools.keys())

    async def call(self, name: str, arguments: dict[str, Any], trace_id: str, user_id: int | None = None,
                   step: int = 3) -> dict[str, Any]:
        started = time.perf_counter()
        status = "ok"
        result: Any = None
        try:
            args = _check_args(name, dict(arguments or {}))
            fn = self._tools[name]
            for attempt in range(settings.llm_max_retries + 1):
                try:
                    result = await asyncio.wait_for(
                        fn(**args) if asyncio.iscoroutinefunction(fn) else asyncio.to_thread(fn, **args),
                        timeout=settings.tool_timeout_seconds,
                    )
                    break
                except asyncio.TimeoutError:
                    if attempt == settings.llm_max_retries:
                        status = "degraded"
                        result = {"degraded": True, "message": f"工具 {name} 超时，已降级处理，请稍后重试"}
                    else:
                        logger.warning("tool %s timeout, retry %d", name, attempt + 1)
        except ToolValidationError as exc:
            status = "invalid_args"
            result = {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            status = "error"
            result = {"error": f"工具执行失败：{exc}"}
            logger.exception("tool call failed: %s", name)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await self._log(trace_id, user_id, name, arguments, result, status, elapsed_ms, step)
        return {"tool": name, "arguments": arguments, "result": result, "status": status, "elapsed_ms": elapsed_ms}

    async def _log(self, trace_id, user_id, name, arguments, result, status, elapsed_ms, step):
        async with get_conn() as conn:
            await conn.execute(
                """INSERT INTO tool_call_log (trace_id, user_id, tool_name, arguments_json, result_json, status, elapsed_ms)
                   VALUES (?,?,?,?,?,?,?)""",
                (trace_id, user_id, name, json.dumps(arguments, ensure_ascii=False),
                 json.dumps(result, ensure_ascii=False, default=str), f"step{step}:{status}", elapsed_ms),
            )
            await conn.commit()
