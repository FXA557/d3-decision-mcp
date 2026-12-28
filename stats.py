# -*- coding: utf-8 -*-
"""stats.py — 读取本地审计日志，统计触发、漏触发拦截与调用质量。

用法：
  python stats.py             # 最近 7 天统计
  python stats.py --days 30   # 最近 30 天（--days 0 表示全部）
  python stats.py --json      # 输出 JSON
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit  # noqa: E402


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * q))))
    return sorted_vals[idx]


def compute(days: float = 7.0) -> dict:
    since = time.time() - days * 86400 if days > 0 else 0.0
    calls = list(audit.iter_records("calls.jsonl", since_ts=since))
    hooks = list(audit.iter_records("hooks.jsonl", since_ts=since))

    # “等你审批”不是工具失败，不计入成功率分母
    real_calls = [c for c in calls if c.get("error_code") != "FALLBACK_APPROVAL_REQUIRED"]
    total = len(real_calls)
    ok_n = sum(1 for c in real_calls if c.get("ok"))
    cached_n = sum(1 for c in real_calls if c.get("cached"))
    err_codes = collections.Counter(c.get("error_code") or "UNKNOWN" for c in real_calls if not c.get("ok"))
    sc_stats = {}
    for c in real_calls:
        s = c.get("scenario") or "unknown"
        d = sc_stats.setdefault(s, {"n": 0, "must_resolve_n": 0})
        d["n"] += 1
        if c.get("must_resolve_n", 0) > 0:
            d["must_resolve_n"] += 1

    lat = sorted(c["elapsed_ms"] for c in real_calls if not c.get("cached") and isinstance(c.get("elapsed_ms"), (int, float)))
    suggest_hooks = [h for h in hooks if h.get("event") == "UserPromptSubmit" and h.get("action") == "suggest"]
    intercepts = [h for h in hooks if h.get("event") == "Stop" and h.get("action") == "intercept"]
    intent_detects = [h for h in hooks if h.get("event") == "Stop" and h.get("action") == "detect_intent_no_call"]

    # 拦截后 120s 内是否有真实 MCP 调用（衡量 Stop 拦截的补救成功率）
    call_ts = sorted(float(c.get("ts") or 0) for c in calls)
    rescued = 0
    for h in intercepts:
        t = float(h.get("ts") or 0)
        if any(t <= ct <= t + 120 for ct in call_ts):
            rescued += 1

    rule_counts = collections.Counter(r for h in suggest_hooks for r in (h.get("rules") or []))
    by_provider = collections.Counter(c.get("provider") or "ustc-d3" for c in calls)
    approvals_granted = sum(1 for h in hooks if h.get("event") == "aliyun_fallback_approved")
    return {
        "window_days": days or "all",
        "calls_total": total,
        "by_provider": dict(by_provider.most_common()),
        "aliyun_fallback_offers": err_codes.get("FALLBACK_APPROVAL_REQUIRED", 0),
        "aliyun_approvals_granted": approvals_granted,
        "ok_rate": round(ok_n / total, 4) if total else None,
        "cache_hit_rate": round(cached_n / total, 4) if total else None,
        "latency_ms_uncached": {"p50": _percentile(lat, 0.5), "p95": _percentile(lat, 0.95), "n": len(lat)},
        "error_codes": dict(err_codes.most_common()),
        "by_scenario": sc_stats,
        "hook_prompt_suggestions": len(suggest_hooks),
        "hook_rule_hits": dict(rule_counts.most_common()),
        "stop_intent_detected": len(intent_detects),
        "stop_intercepts": len(intercepts),
        "stop_rescued_within_120s": rescued,
        "stop_rescue_rate": round(rescued / len(intercepts), 4) if intercepts else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="d3-decision 触发与调用统计")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    s = compute(args.days)
    if args.json:
        print(json.dumps(s, ensure_ascii=False, indent=2))
        return 0
    print(f"== d3-decision 统计（窗口：{s['window_days']} 天）==")
    print(f"工具调用：{s['calls_total']} 次，成功率 {s['ok_rate']}，缓存命中率 {s['cache_hit_rate']}")
    print(f"非缓存延迟(ms)：P50={s['latency_ms_uncached']['p50']}，P95={s['latency_ms_uncached']['p95']}（样本 {s['latency_ms_uncached']['n']}）")
    print(f"错误码分布：{s['error_codes'] or '无'}")
    print(f"按后端通道分布：{s['by_provider']}；阿里审批单签发 {s['aliyun_fallback_offers']} 次，经用户同意后执行 {s['aliyun_approvals_granted']} 次")
    print("分场景（次数 / 触发必须处理占比）：")
    for k, v in sorted(s["by_scenario"].items(), key=lambda kv: -kv[1]["n"]):
        print(f"  {k:15s} n={v['n']:<4d} must_resolve={v['must_resolve_n']} ({round(v['must_resolve_n']/v['n'], 2)})")
    print(f"UserPromptSubmit 场景提醒：{s['hook_prompt_suggestions']} 次，命中分布 {s['hook_rule_hits']}")
    print(f"Stop 发现『提到要用 d3 但没调』：{s['stop_intent_detected']} 次；实际拦截 {s['stop_intercepts']} 次；拦截后 120s 内补调率：{s['stop_rescue_rate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
