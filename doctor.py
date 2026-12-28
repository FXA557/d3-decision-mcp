# -*- coding: utf-8 -*-
"""doctor.py — d3-decision 一键体检：环境、key、MCP 注册、hooks 注册、模板、网关连通。

用法：
  python doctor.py            # 离线体检（默认，不打网关、秒级完成）
  python doctor.py --live     # 额外做一次真实网关探测（验证三种题型 + 延迟）
  python doctor.py --json     # 输出 JSON
"""
from __future__ import annotations

import argparse
import json
import os
import py_compile
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import bailian_client as bl  # noqa: E402
import d3_client as d3  # noqa: E402
import scenarios as sc  # noqa: E402
import server  # noqa: E402

DEFAULT_MCP_JSON = os.path.join(os.path.expanduser("~"), ".workbuddy", "mcp.json")
DEFAULT_SETTINGS = os.path.join(os.path.expanduser("~"), ".workbuddy", "settings.json")


def check_all(live: bool = False, live_aliyun: bool = False) -> dict:
    checks = []

    def add(name, status, detail=""):
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. 本地文件与语法
    for fn in ("server.py", "scenarios.py", "d3_client.py", "bailian_client.py", "audit.py", os.path.join("hooks", "d3_hook.py")):
        p = os.path.join(BASE_DIR, fn)
        try:
            py_compile.compile(p, doraise=True)
            add(f"编译 {fn}", "ok", "")
        except Exception as e:
            add(f"编译 {fn}", "fail", str(e))

    # 2. 模板库
    try:
        tpls = sc.load_templates()
        bad = []
        for name, tpl in tpls.items():
            try:
                sc.cu_build({"scenario": "custom", "template": name, "params": {"topic": "x", "paper": "y", "goal": "g", "report": "r", "diff": "d"}})
            except Exception as e:
                bad.append(f"{name}: {e}")
        if bad:
            add("外部模板库 templates.json", "fail", "; ".join(bad))
        else:
            add("外部模板库 templates.json", "ok", f"{len(tpls)} 个模板均可构建：{', '.join(sorted(tpls))}")
    except Exception as e:
        add("外部模板库 templates.json", "fail", str(e))

    # 3. API Key（只报来源变量名，绝不打印 key 值）
    has_ustc = bool(os.environ.get("USTC_API_KEY"))
    has_ustc_llm = bool(os.environ.get("USTC_LLM_API_KEY"))
    if has_ustc or has_ustc_llm:
        src = "USTC_API_KEY" if has_ustc else "USTC_LLM_API_KEY"
        add("API Key 环境变量", "ok", f"来自 {src}（长度 {len(os.environ.get(src))}，未打印明文）")
    else:
        add("API Key 环境变量", "fail", "USTC_API_KEY 与 USTC_LLM_API_KEY 均不在当前进程环境中；若 MCP 能调通则说明它由 WorkBuddy 环境继承")

    # 4. MCP 注册
    try:
        with open(DEFAULT_MCP_JSON, encoding="utf-8") as f:
            mcp_cfg = json.load(f)
        entry = (mcp_cfg.get("mcpServers") or {}).get("d3-decision")
        if not entry:
            add("mcp.json 注册 d3-decision", "fail", "未找到 mcpServers.d3-decision")
        else:
            script = (entry.get("args") or [""])[0]
            ok = os.path.exists(entry.get("command", "")) and os.path.exists(script)
            add("mcp.json 注册 d3-decision", "ok" if ok else "warn",
                f"python 与 server.py 路径{'均存在' if ok else '有缺失（MCP 若已连上可能是路径别名差异）'}：{script}")
    except Exception as e:
        add("mcp.json 注册 d3-decision", "fail", str(e))

    # 5. Hooks 注册
    try:
        with open(DEFAULT_SETTINGS, encoding="utf-8") as f:
            st = json.load(f)
        hooks = st.get("hooks") or {}
        for ev in ("UserPromptSubmit", "Stop"):
            found = sum(1 for grp in (hooks.get(ev) or [])
                        for h in (grp.get("hooks") or [])
                        if "d3_hook.py" in str(h.get("command", "")).replace("\\", "/"))
            add(f"hooks 注册 {ev}", "ok" if found else "warn",
                "已安装" if found else "未安装（工具内触发仍可用；装 hook 可防『想到没调』，运行 python install_hooks.py --install）")
    except Exception as e:
        add("hooks 配置读取", "warn", str(e))

    # 6. 在线探测
    if live:
        try:
            t0 = time.time()
            resp = d3.call("1.5 除以 10 等于 0.15。", None, [
                {"type": "predicate", "name": "ok", "instructions": "这句话计算正确"},
                {"type": "choice", "name": "c", "instructions": "0.15 等于哪个百分比", "choices": [{"value": "15%", "description": "百分之十五"}, {"value": "1.5%", "description": "百分之一点五"}]},
            ])
            ms = int((time.time() - t0) * 1000)
            ans = {a.get("name"): a for a in resp.get("answers", [])}
            good = (ans.get("ok", {}).get("probability", 0) >= 0.5 and ans.get("c", {}).get("choice") == "15%")
            add("网关在线探测（predicate+choice）", "ok" if good else "warn",
                f"model={resp.get('model')}, 耗时 {ms}ms, P(ok)={ans.get('ok', {}).get('probability')}, choice={ans.get('c', {}).get('choice')}")
        except Exception as e:
            add("网关在线探测（predicate+choice）", "fail", str(e))

    # 7. 阿里备用通道配置（只查 Key 是否存在与域名，绝不主动发阿里请求，除非显式传 live_aliyun）
    if bl.has_api_key():
        add("阿里备用 Key（DASHSCOPE_API_KEY / ALIYUN_BAILIAN_API_KEY）", "ok", f"已配置（长度 {len(bl.api_key())}，未打印明文；环境或注册表读取）")
    else:
        add("阿里备用 Key（DASHSCOPE_API_KEY / ALIYUN_BAILIAN_API_KEY）", "warn", "未配置（不影响科大主通道；配置后故障时才可用阿里审批备用）")
    add("阿里备用端点（仅配置检查）", "ok", bl.endpoint_url() + "（授权需每次经用户审批，MCP 绝不自动外发）")

    if live_aliyun:
        # 只有用户自己在命令行显式加 --live-aliyun 才会执行；视为用户本人授权的连通测试
        try:
            t0 = time.time()
            r = bl.call("1.5 除以 10 等于 0.15。", None, [
                {"type": "predicate", "name": "ok", "instructions": "这句话计算正确"},
                {"type": "choice", "name": "c", "instructions": "0.15 等于哪个百分比",
                 "choices": [{"value": "15%", "description": "百分之十五"}, {"value": "1.5%", "description": "百分之一点五"}]},
            ], timeout=30)
            ms = int((time.time() - t0) * 1000)
            am = {a.get("name"): a for a in r.get("answers", [])}
            p_ok = am.get("ok", {}).get("probability")
            c_sel = am.get("c", {}).get("choice")
            good = (p_ok is not None and p_ok >= 0.5 and c_sel == "15%")
            add("阿里在线探测（用户显式 --live-aliyun 授权）", "ok" if good else "warn",
                f"model={r.get('model')}, 耗时 {ms}ms, P(ok)={p_ok}, choice={c_sel}, tokens={r.get('usage', {}).get('input_tokens')}")
        except Exception as e:
            add("阿里在线探测（用户显式 --live-aliyun 授权）", "fail", str(e))

    fails = sum(1 for c in checks if c["status"] == "fail")
    warns = sum(1 for c in checks if c["status"] == "warn")
    return {"version": server.VERSION, "ok": fails == 0, "n_fail": fails, "n_warn": warns, "checks": checks}


def main() -> int:
    ap = argparse.ArgumentParser(description="d3-decision 健康自检")
    ap.add_argument("--live", action="store_true", help="额外做一次科大真实网关调用（不调阿里）")
    ap.add_argument("--live-aliyun", action="store_true", help="用户本人显式授权一次阿里百炼最小连通测试（外发一条 1+1 算术句）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()
    res = check_all(live=args.live, live_aliyun=args.live_aliyun)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"d3-decision 体检 (v{res['version']})：fail={res['n_fail']}, warn={res['n_warn']}")
        tag = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]"}
        for c in res["checks"]:
            print(f"  {tag[c['status']]} {c['name']}" + (f" — {c['detail']}" if c["detail"] else ""))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
