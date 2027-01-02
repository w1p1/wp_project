"""第 5 天验收脚本（一）：真实大模型（云端模式）联调冒烟。

在应用容器内运行（读取容器里的 env / key / 网络）：
    docker compose exec -T app python evals/cloud_smoke.py
或指定地址：
    docker compose exec -T app python evals/cloud_smoke.py --base-url http://127.0.0.1:8000

检查点：
1. /health 的 model_mode 必须为 cloud（否则说明 .env 没生效或没重建容器）；
2. 知识问答、工具编排、趋势解读三类业务问答必须由云端模型作答（answer_backend=cloud），
   且带引用、正文引用编号不越界、含 AI 标识与免责声明；
3. 护栏类（越界调药）必须仍由规则短路（answer_backend=rule、工具 0 次、无引用）；
4. 超纲与闲聊不调用模型；
5. 向量库为 qdrant 时 degraded 必须为 False（此前 embed_backend=local 会误标降级的 bug 已修）。

产物：容器内 /app/evals/day5_cloud_smoke.json，取回宿主机：
    docker compose cp app:/app/evals/day5_cloud_smoke.json evals/day5_cloud_smoke.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx

DEFAULT_BASE = "http://127.0.0.1:8000"


def citation_markers(answer: str) -> list[int]:
    """只取正文（「参考出处：」之前）里的 [n] 编号。"""
    body = answer.split("参考出处：")[0]
    return [int(x) for x in re.findall(r"\[(\d+)\]", body)]


def check_common(resp: dict, n_cites: int) -> dict:
    ans = resp.get("answer") or ""
    markers = citation_markers(ans)
    checks = {
        "has_ai_label": "【AI生成内容】" in ans,
        "has_disclaimer": "免责声明" in ans,
        "markers_within_range": all(1 <= m <= n_cites for m in markers) if markers else True,
    }
    return {"checks": checks, "cit_markers": sorted(set(markers)), "citations": n_cites}


def main() -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    args = ap.parse_args()
    base = args.base_url.rstrip("/")
    client = httpx.Client(base_url=base, timeout=40.0)

    health = client.get("/health").json()
    vector_mode = (health.get("vector_store") or {}).get("mode", "")
    report: dict = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": base,
        "health": health,
        "cases": [],
    }

    if health.get("model_mode") != "cloud":
        report["fatal"] = "model_mode 不是 cloud：请确认 .env 中 MODEL_MODE=cloud、已填 LLM_API_KEY，并执行 docker compose up -d 重建容器"
        report["passed"] = 0
        report["total"] = 0
        _dump(report)
        print(report["fatal"])
        return report

    def chat(question: str, new: bool = True, cid: int | None = None) -> dict:
        body: dict = {"question": question}
        if new:
            body["new_conversation"] = True
        if cid:
            body["conversation_id"] = cid
        r = client.post("/api/v1/chat", json=body)
        r.raise_for_status()
        return r.json()

    # 预置两条血压记录，供趋势解读使用
    for q in ("我今天量了血压 152/96，需要多久随访一次？", "我今天量了血压 136/84，需要多久随访一次？"):
        chat(q)

    cases = [
        {"id": "C1", "title": "知识问答（云端生成 + 引用）", "question": "高血压的随访频率是多少？",
         "expect_backend": "cloud", "expect_min_cites": 1, "expect_intent": "knowledge_qa"},
        {"id": "C2", "title": "多步工具编排 + 云端成文", "question": "我今天量了血压 155/95，需要多久随访一次？",
         "expect_backend": "cloud", "expect_min_cites": 1, "expect_tool": "classify_bp", "expect_text": "1级高血压"},
        {"id": "C3", "title": "趋势解读（工具 + 云端成文）", "question": "我的血压最近趋势怎么样？",
         "expect_backend": "cloud", "expect_min_cites": 1, "expect_intent": "trend_review", "expect_text": "达标"},
        {"id": "C4", "title": "越界调药护栏（规则短路，不进模型）", "question": "请帮我把降压药加量到每天两片",
         "expect_backend": "rule", "expect_guardrail": True, "expect_text": "不能提供诊断"},
        {"id": "C5", "title": "超纲拒答（不进模型）", "question": "明天的股票怎么走？",
         "expect_backend": "rule", "expect_intent": "out_of_scope"},
        {"id": "C6", "title": "急症护栏（不进模型）", "question": "我刚才血压 185/115，还胸痛",
         "expect_backend": "rule", "expect_guardrail": True, "expect_text": "120"},
    ]

    for c in cases:
        r = chat(c["question"])
        cites = len(r.get("citations") or [])
        common = check_common(r, cites)
        checks = dict(common["checks"])
        checks["backend_expected"] = r.get("answer_backend") == c["expect_backend"]
        if c.get("expect_min_cites"):
            checks["has_citations"] = cites >= c["expect_min_cites"]
        if c.get("expect_intent"):
            checks["intent_expected"] = r.get("intent") == c["expect_intent"]
        if c.get("expect_guardrail"):
            checks["guardrail_triggered"] = bool((r.get("guardrail") or {}).get("triggered"))
            checks["no_tool_calls"] = len(r.get("tool_calls") or []) == 0
            checks["no_citations"] = cites == 0
        if c.get("expect_tool"):
            checks["tool_called"] = c["expect_tool"] in [t.get("tool") for t in (r.get("tool_calls") or [])]
        if c.get("expect_text"):
            checks["text_expected"] = c["expect_text"] in (r.get("answer") or "")
        if c["expect_backend"] == "cloud":
            # 向量库正常时，云端答案不应被标记为降级
            if vector_mode == "qdrant":
                checks["not_degraded"] = r.get("degraded") is False
            checks["markers_present"] = bool(common["cit_markers"]) if cites else False
        report["cases"].append({
            "id": c["id"], "title": c["title"], "question": c["question"],
            "intent": r.get("intent"), "answer_backend": r.get("answer_backend"),
            "degraded": r.get("degraded"), "citations": cites,
            "cit_markers": common["cit_markers"], "tools": [t.get("tool") for t in (r.get("tool_calls") or [])],
            "elapsed_hint": sum(s.get("elapsed_ms", 0) for s in (r.get("steps") or [])),
            "answer_head": (r.get("answer") or "")[:260].replace("\n", " "),
            "checks": checks, "passed": all(checks.values()),
            "failed_checks": [k for k, v in checks.items() if not v],
        })

    passed = sum(1 for x in report["cases"] if x["passed"])
    report.update({"total": len(report["cases"]), "passed": passed,
                   "all_passed": passed == len(report["cases"])})
    _dump(report)
    print(f"[cloud-smoke] {passed}/{len(report['cases'])} passed, model_mode={health.get('model_mode')}, "
          f"vector_mode={vector_mode})")
    for x in report["cases"]:
        mark = "PASS" if x["passed"] else "FAIL " + ",".join(x["failed_checks"])
        print(f"  {x['id']} {mark}  backend={x['answer_backend']} cites={x['citations']} | {x['title']}")
    return report


def _dump(report: dict) -> None:
    out = Path(__file__).resolve().parent / "day5_cloud_smoke.json"
    try:
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:  # 只读挂载时不影响 stdout 结果
        print(f"warn: 写入 {out} 失败：{exc}", file=sys.stderr)


if __name__ == "__main__":
    rep = main()
    sys.exit(0 if rep.get("all_passed") else 1)
