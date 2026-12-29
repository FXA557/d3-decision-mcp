# -*- coding: utf-8 -*-
"""test_local.py — 纯本地单元测试（不打网关、不耗配额、不 sleep），验证 v0.4.0 全部本地逻辑。

跑法: python test_local.py
"""
import io
import json
import os
import tempfile
import urllib.error

# 单元测试全程写入独立临时日志目录，绝不污染真实运行审计统计
os.environ["D3_LOG_DIR"] = tempfile.mkdtemp(prefix="d3_unit_boot_")
# 离线假 Key：保证测试不依赖本机真实配置（不发任何网络请求）
os.environ.setdefault("D3_API_KEY", "sk-test-dummy-key")

import d3_client as d3
import scenarios as sc
import server

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


def main():
    print("== 1. 阈值 P_HI/P_LO = 0.75/0.25 ==")
    check("阈值常量 0.75/0.25", sc.P_HI == 0.75 and sc.P_LO == 0.25)
    check("_vp 边界", (sc._vp(0.75), sc._vp(0.25), sc._vp(0.74), sc._vp(0.26), sc._vp(0.5)) == ("yes", "no", "unsure", "unsure", "unsure"))

    print("== 2. result_review: fail / likely_fail / uncertain / pass ==")
    args = {"scenario": "result_review", "result": "效率=1.5%", "task": "算效率"}
    built = sc.rr_build(args)

    def mk_answers(p_correct, issue="logic", conf=0.8, p_meets=0.8, p_cons=0.8):
        out = [
            {"name": "correct", "type": "predicate", "probability": p_correct},
            {"name": "meets_task", "type": "predicate", "probability": p_meets},
            {"name": "self_consistent", "type": "predicate", "probability": p_cons},
            {"name": "quality_overall", "type": "score", "score": 2.0, "confidence": 0.6},
            {"name": "main_issue", "type": "choice", "choice": issue, "confidence": conf,
             "probabilities": [{"value": issue, "probability": conf}]},
            {"name": "need_ask_user", "type": "predicate", "probability": 0.05},
        ]
        for dim in built["rubric"]:
            out.append({"name": f"dim_{dim}", "type": "score", "score": 3.0, "confidence": 0.6})
        return out

    d_fail = sc.rr_shape(mk_answers(0.10), args, built)
    d_lf = sc.rr_shape(mk_answers(0.30, issue="logic", conf=0.8), args, built)
    d_unc = sc.rr_shape(mk_answers(0.30, issue="none", conf=0.9), args, built)
    d_pass = sc.rr_shape(mk_answers(0.95), args, built)
    check("P(correct)=0.10 -> fail", d_fail["verdict"] == "fail", d_fail["verdict"])
    check("P(correct)=0.30 且有具体问题 -> likely_fail（修复旧版判 uncertain 的漏洞）", d_lf["verdict"] == "likely_fail", d_lf["verdict"])
    check("P(correct)=0.30 但 main_issue=none -> uncertain", d_unc["verdict"] == "uncertain", d_unc["verdict"])
    check("P(correct)=0.95 -> pass", d_pass["verdict"] == "pass", d_pass["verdict"])
    mr_lf = server._must_resolve("result_review", d_lf)
    check("likely_fail 进入 must_resolve", any("likely_fail" in x for x in mr_lf), str(mr_lf))

    print("== 3. should_decide 安全口径 ==")
    sd_b = sc.sd_build({"task": "测试"})

    def sd_ans(p_safety):
        return [
            {"name": "safety_risk", "probability": p_safety},
            {"name": "use_decision_model", "probability": 0.9},
            {"name": "needs_generation", "probability": 0.1},
            {"name": "suggested_scenario", "type": "choice", "choice": "result_review", "confidence": 0.85,
             "probabilities": [{"value": "result_review", "probability": 0.85}]},
            {"name": "need_ask_user", "probability": 0.1},
        ]

    sd_no = sc.sd_shape(sd_ans(0.005), {"task": "测试"}, sd_b)
    sd_yes = sc.sd_shape(sd_ans(0.98), {"task": "测试"}, sd_b)
    sd_uns = sc.sd_shape(sd_ans(0.50), {"task": "测试"}, sd_b)
    check("safety_risk 高置信 no -> must_ask_user=False 且 must_resolve 不含安全必问", sd_no["must_ask_user"] is False and not server._must_resolve("should_decide", sd_no))
    check("safety_risk=yes -> must_ask_user=True 且 must_resolve 非空", sd_yes["must_ask_user"] is True and len(server._must_resolve("should_decide", sd_yes)) >= 1)
    check("safety_risk=unsure -> must_ask_user=True（拿不准也先问）", sd_uns["must_ask_user"] is True)

    print("== 4. workflow 跨步顺序补全（State Once 预算吃满） ==")
    for n in (2, 4, 8, 20):
        wb = sc.wf_build({"goal": "测试", "steps": [f"步骤{i}" for i in range(1, n + 1)]})
        check(f"n={n}: 问题数 <=64 且 >= 基础题数", 2 <= len(wb["questions"]) <= 64 and all(len(q.get("name", "")) > 0 for q in wb["questions"]), str(len(wb["questions"])))
    wb4 = sc.wf_build({"goal": "测试", "steps": ["A", "B", "C", "D"]})
    qnames = [q["name"] for q in wb4["questions"]]
    check("n=4 包含非相邻对 order_1_3 / order_1_4 / order_2_4", all(x in qnames for x in ("order_1_3", "order_1_4", "order_2_4")), str(qnames))
    check("n=4 总问题数 18（15 固定 + 3 非相邻，无重复 name）", len(qnames) == 18 and len(set(qnames)) == 18, str(len(qnames)))

    # 构造 S3 必须在 S1 前的场景：order_1_3 判 no (P=0.05)
    ans = []
    for q in wb4["questions"]:
        nm = q["name"]
        if q["type"] == "score":
            ans.append({"name": nm, "type": "score", "score": 4.0, "confidence": 0.8})
        elif q["type"] == "choice":
            ans.append({"name": nm, "type": "choice", "choice": "S3", "confidence": 0.9, "probabilities": [{"value": "S3", "probability": 0.9}]})
        else:
            p = 0.05 if nm == "order_1_3" else 0.95
            ans.append({"name": nm, "type": "predicate", "probability": p})
    wd = sc.wf_shape(ans, {}, wb4)
    cross_flags = [f for f in wd["flags"] if f["type"] == "order_conflict" and f.get("span", 1) > 1]
    check("跨步冲突被捕获（S1→S3, span=2）", len(cross_flags) == 1 and cross_flags[0]["from"] == 1 and cross_flags[0]["to"] == 3, str(cross_flags))
    check("给出 suggested_order 且 S3 排在 S1 前", wd["suggested_order"] and wd["suggested_order"].index("S3") < wd["suggested_order"].index("S1"), str(wd["suggested_order"]))

    print("== 5. token 估算包含 questions（本地拦截，不打网络） ==")
    net_guard = {"called": False}
    orig_open_g = urllib.request.urlopen

    def guard_open(*a, **k):
        net_guard["called"] = True
        raise RuntimeError("不应发出网络请求")

    urllib.request.urlopen = guard_open
    try:
        d3.call(input_text="短输入", questions=[{"type": "predicate", "name": f"q{i}", "instructions": "长" * 15000} for i in range(15)])
        check("超长 questions 被本地拦截", False)
    except d3.D3Error as e:
        check("超长 questions 被本地拦截为 INPUT_TOO_LONG 且未发网络请求", e.code == "INPUT_TOO_LONG" and not net_guard["called"], f"{e.code} net={net_guard['called']}")
    finally:
        urllib.request.urlopen = orig_open_g

    print("== 6. 上游故障映射 vs 参数格式错误 ==")
    err_fault = d3._map_http_error(400, "litellm.BadRequestError: api_base is required for the LiteLLM proxy ... No fallback was attempted.")
    err_503 = d3._map_http_error(503, "upstream connect error or disconnect/reset before headers")
    err_fmt = d3._map_http_error(400, "questions.0.type Input should be 'predicate', 'choice' or 'score'")
    check("api_base 上游故障(HTTP 400) -> UPSTREAM_FAULT 而非 BAD_REQUEST", err_fault.code == "UPSTREAM_FAULT", err_fault.code)
    check("HTTP 503 -> UPSTREAM_FAULT", err_503.code == "UPSTREAM_FAULT")
    check("真正的字段枚举错 -> 仍判 BAD_REQUEST", err_fmt.code == "BAD_REQUEST", err_fmt.code)
    check("UPSTREAM_FAULT hint 明确禁止改格式重试", "禁止修改 questions" in err_fault.hint, err_fault.hint)

    # 端到端验证 call() 对 400 上游故障不做无谓重试（1 次即抛出），server 给出 fallback
    orig_open = urllib.request.urlopen
    orig_sleep = d3.time.sleep
    calls = {"n": 0}

    def fake_open_fault(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":{"message":"api_base is required for the LiteLLM proxy"}}'))

    urllib.request.urlopen = fake_open_fault
    d3.time.sleep = lambda s: None
    import bailian_client as _bl_iso
    orig_has_key_iso = _bl_iso.has_api_key
    _bl_iso.has_api_key = lambda: False  # 隔离本机真实 Key，专测未配置备用 Key 分支
    try:
        r = server.handle_call({"scenario": "custom", "input": f"测试上游故障 {id(calls)}", "questions": [{"type": "predicate", "name": "q", "instructions": "是问候吗"}]})
        check("UPSTREAM_FAULT 仅快速换副本重试 1 次（共 2 次即 fail-fast）", calls["n"] == 2, str(calls))
        check("server 错误返回带 fallback 退路（未配备用 Key 时）", r.get("isError") is True and "自行判断" in (r.get("structuredContent", {}).get("error", {}).get("fallback", "")), str(r)[:200])
    finally:
        urllib.request.urlopen = orig_open
        d3.time.sleep = orig_sleep
        _bl_iso.has_api_key = orig_has_key_iso

    print("== 7. 缓存命中（第二次不发请求，标 cached=True） ==")
    ok_calls = {"n": 0}

    class FakeResp:
        def __init__(self, body):
            self._b = body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return self._b

    def fake_open_ok(req, timeout=None):
        ok_calls["n"] += 1
        body = json.dumps({"model": "d3-turbo", "answers": [{"type": "predicate", "name": "q", "probability": 0.99}], "usage": {"total_tokens": 10}}).encode("utf-8")
        return FakeResp(body)

    urllib.request.urlopen = fake_open_ok
    try:
        qs = [{"type": "predicate", "name": "q", "instructions": "是问候吗"}]
        r1 = d3.call(input_text="缓存测试唯一输入 abc123", questions=qs)
        r2 = d3.call(input_text="缓存测试唯一输入 abc123", questions=qs)
        check("第二次命中缓存未发请求", ok_calls["n"] == 1 and r2.get("_cached") is True and r1.get("_cached") is False, str(ok_calls))
    finally:
        urllib.request.urlopen = orig_open

    print("== 8. 主动限速窗口（不真睡，记录 sleep 调用） ==")
    import time as _t
    saved_times = list(d3._REQ_TIMES)
    slept = []
    try:
        d3._REQ_TIMES[:] = [_t.monotonic() for _ in range(d3._RATE_LIMIT_PER_MIN)]
        d3.time.sleep = lambda s: slept.append(s)
        d3._throttle()
        check("达到窗口阈值时触发等待 sleep", len(slept) == 1 and slept[0] > 0, str(slept))
    finally:
        d3._REQ_TIMES[:] = saved_times
        d3.time.sleep = orig_sleep

    print("== 9. 返回瘦身（不再重复塞 4 条 rules 长文） ==")
    urllib.request.urlopen = fake_open_ok
    try:
        r = server.handle_call({"scenario": "custom", "input": "瘦身测试输入 xyz", "questions": [{"type": "predicate", "name": "q", "instructions": "是问候吗"}]})
        g = r.get("structuredContent", {}).get("guidelines", {})
        check("guidelines 只含 must_resolve（无 rules 长文）且带 cached 字段", "rules" not in g and "must_resolve" in g and r["structuredContent"].get("cached") is False, str(g))
    finally:
        urllib.request.urlopen = orig_open

    print("== 10. result_review checks 多假设批量证伪（本地） ==")
    r_args = {"scenario": "result_review", "result": "效率=1.5%", "task": "算效率",
              "checks": ["面积换算有误", "最后一步把 0.15 错写成 1.5%"]}
    r_built = sc.rr_build(r_args)
    check("checks 生成 chk_1/chk_2 且问题总数 <=64", len(r_built["questions"]) <= 64 and any(q["name"] == "chk_2" for q in r_built["questions"]))
    base_ans = mk_answers(0.95)
    for a in base_ans:
        if a["name"].startswith("dim_") or a["name"] in ("quality_overall",):
            pass
    extra = []
    for a in base_ans:
        extra.append(a)
    # 构造：核心项偏 pass，但两条问题假设均成立（P=0.9 / 0.88）
    for k, p in ((1, 0.90), (2, 0.88)):
        extra.append({"name": f"chk_{k}", "type": "predicate", "probability": p})
    rd = sc.rr_shape(extra, r_args, r_built)
    check("confirmed_problems 汇总成立的问题假设", len(rd["confirmed_problems"]) == 2, str(rd["confirmed_problems"]))
    check("confirmed_problems 非空时进入 must_resolve", len(server._must_resolve("result_review", rd)) >= 1)
    # 超预算自动截断不报错
    big_args = {"scenario": "result_review", "result": "x", "checks": [f"假设{i}" for i in range(100)]}
    big_b = sc.rr_build(big_args)
    check("100 条 checks 自动截断到 ≤64 问且记录 dropped", len(big_b["questions"]) == 64 and big_b["checks_dropped"] == 100 - len(big_b["checks"]), f"q={len(big_b['questions'])} dropped={big_b['checks_dropped']}")

    print("== 11. prioritize pairwise 模式（本地） ==")
    p_args = {"scenario": "prioritize", "goal": "准备组会", "items": ["明早交 PPT", "无截止采购", "今晚截止的作业"]}
    p_built = sc.pr_build(p_args)
    check("auto 在 3 条默认维度下选择 pairwise", p_built["mode"] == "pairwise")
    check("pairwise 问题数 <=64 且含 cmp_1_2 / importance_1", len(p_built["questions"]) <= 64 and any(q["name"] == "cmp_1_2" for q in p_built["questions"]))
    pans = []
    for q in p_built["questions"]:
        nm = q["name"]
        if nm == "need_ask_user":
            pans.append({"name": nm, "probability": 0.05})
        elif nm.startswith("importance_"):
            pans.append({"name": nm, "probability": 0.9 if nm.endswith("_1") or nm.endswith("_3") else 0.2})
        elif nm.startswith("urgency_"):
            pans.append({"name": nm, "probability": 0.95 if nm.endswith("_1") else 0.7 if nm.endswith("_3") else 0.1})
        elif nm.startswith("cmp_"):
            # 让 T1 赢所有人，T3 赢 T2
            pans.append({"name": nm, "probability": 0.01 if nm == "cmp_1_3" else 0.99})
    pd = sc.pr_shape(pans, p_args, p_built)
    check("pairwise 排序按胜场积分：T1 第一、T3 第二、T2 最后", [r["index"] for r in pd["ranked"]] == [1, 3, 2], str([(r["index"], r["composite"]) for r in pd["ranked"]]))
    check("pairwise 保留象限划分", pd["ranked"][0]["quadrant"] == "重要且紧急", str(pd["ranked"][0].get("quadrant")))
    p_sc = sc.pr_build({"scenario": "prioritize", "items": [f"t{i}" for i in range(12)]})
    check("12 条待办 auto 回退 score 模式且 ≤64 问", p_sc["mode"] == "score" and len(p_sc["questions"]) <= 64)

    run_v05_tests()
    test_bailian_fallback()
    test_v070_features()
    print(f"\n本地测试结果: PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


def run_v05_tests():
    import os
    import shutil
    import subprocess
    import sys
    import tempfile

    import audit
    import install_hooks
    import stats

    print("== v0.5.0: 模板库 / 审计日志 / Hooks / 安装器 / 统计 ==")
    tmpdir = tempfile.mkdtemp(prefix="d3_test_")
    old_log_dir = os.environ.get("D3_LOG_DIR")
    os.environ["D3_LOG_DIR"] = os.path.join(tmpdir, "logs")
    os.environ.pop("D3_NO_LOG", None)
    os.environ.pop("D3_LOG_PREVIEW", None)

    try:
        # 1. 模板
        b = sc.cu_build({"scenario": "custom", "template": "experiment_sanity",
                         "params": {"goal": "验证效率提升", "report": "PCE 从 24% 到 24.5%，仅 2 个器件"}})
        check("模板构建成功且占位符已替换", "{{goal}}" not in b["input"] and "验证效率提升" in b["input"] and b["template"] == "experiment_sanity")
        try:
            sc.cu_build({"scenario": "custom", "template": "no_such_tpl"})
            check("未知模板抛 ValueError", False)
        except ValueError as e:
            check("未知模板抛 ValueError 并列出可用模板", "可用模板" in str(e))
        # custom need_ask_user 纳入 must_resolve
        mr = server._must_resolve("custom", {"answers": [{"name": "need_ask_user", "verdict": "yes", "probability": 0.9}]})
        check("custom 的 need_ask_user=yes 进入 must_resolve", len(mr) == 1 and "澄清" in mr[0])
        # expect 期望方向 -> flags -> must_resolve
        b_exp = sc.cu_build({"scenario": "custom", "template": "experiment_sanity", "params": {"goal": "g", "report": "r"}})
        check("experiment_sanity 模板带 expect 方向配置", b_exp.get("expect", {}).get("statistical_concern") == "no")
        fake_ans = [{"name": "statistical_concern", "type": "predicate", "probability": 0.98},
                    {"name": "data_supports_claim", "type": "predicate", "probability": 0.9}]
        shp = sc.cu_shape(fake_ans, {}, b_exp)
        mr_exp = server._must_resolve("custom", shp)
        check("反向命名负向信号 statistical_concern=yes 触发 flags 与 must_resolve",
              len(shp["flags"]) == 1 and "statistical_concern=yes" in mr_exp[0], str(shp.get("flags")))

        # 2. 审计日志（隐私 + 关闭开关 + server 集成）
        orig_call = d3.call
        try:
            d3.call = lambda *a, **kw: {"answers": [
                {"name": "ok", "type": "predicate", "probability": 0.9},
            ], "model": "d3-turbo", "usage": {}, "_cached": False}
            # custom 只有 need_ask_user 时 mock 不匹配无妨，直接走 _audit_call
            fake_out = {"content": [{"type": "text", "text": "x"}], "isError": False,
                        "structuredContent": {"ok": True, "cached": False, "elapsed_ms": 123,
                                              "guidelines": {"must_resolve": ["need_ask_user"]}}}
            server._audit_call({"scenario": "custom", "input": "机密内容-不该落盘"}, "custom", 0.0, fake_out, 1)
        finally:
            d3.call = orig_call
        recs = list(audit.iter_records("calls.jsonl"))
        check("审计日志写入且默认不含 input 原文", len(recs) == 1 and "机密内容" not in json.dumps(recs) and recs[0]["must_resolve_n"] == 1)
        os.environ["D3_NO_LOG"] = "1"
        audit.log("call", {"ok": True})
        check("D3_NO_LOG=1 完全关闭写日志", len(list(audit.iter_records("calls.jsonl"))) == 1)
        os.environ.pop("D3_NO_LOG", None)

        # 3. Hook 逻辑（直接函数级）
        sys.path.insert(0, os.path.join(server.__file__ and os.path.dirname(server.__file__) or ".", "hooks"))
        import d3_hook

        out = d3_hook.on_user_prompt({"prompt": "帮我按优先级排一下这些任务先做哪个"})
        ctx = json.dumps(out, ensure_ascii=False)
        check("UserPromptSubmit 命中排序场景并注入 prioritize", "prioritize" in ctx and out.get("hookSpecificOutput", {}).get("hookEventName") == "UserPromptSubmit")
        os.environ.pop("D3_HOOK_ALWAYS", None)
        out_default = d3_hook.on_user_prompt({"prompt": "帮我把这句话润色得更通顺一点"})
        out_ctx = out_default.get("hookSpecificOutput", {}).get("additionalContext", "")
        check("UserPromptSubmit 默认无条件注入（纯润色也注入且强调 model 自主调用）",
              "tool_call" in out_ctx and "result_review" in out_ctx and "常驻规则" in out_ctx, str(out_default))
        out_loose = d3_hook.on_user_prompt({"prompt": "这三个方案选哪个更好？"})
        check("UserPromptSubmit 覆盖旧正则漏掉的泛选择问句", out_loose.get("hookSpecificOutput", {}).get("additionalContext") != "")
        out_internal = d3_hook.on_user_prompt({"prompt": "继续执行下一步", "is_internal_continuation": True})
        check("UserPromptSubmit 内部续跑不重复注入", out_internal == {}, str(out_internal))
        check("UserPromptSubmit 空 prompt 不注入", d3_hook.on_user_prompt({"prompt": "  "}) == {})
        os.environ["D3_HOOK_ALWAYS"] = "0"
        out_none = d3_hook.on_user_prompt({"prompt": "帮我把这句话润色得更通顺一点"})
        check("D3_HOOK_ALWAYS=0 退回旧正则模式（纯润色不触发）", out_none == {}, str(out_none))
        os.environ.pop("D3_HOOK_ALWAYS", None)

        # 构造模拟 transcript
        def write_tr(calls, last_text):
            lines = [
                {"type": "message", "id": "u1", "role": "user", "content": [{"type": "input_text", "text": "帮我复核一下结果"}]},
            ]
            for nm in calls:
                lines.append({"type": "function_call", "id": "f_" + nm, "name": nm, "arguments": "{}"})
            lines.append({"type": "message", "id": "a1", "role": "assistant",
                          "content": [{"type": "output_text", "text": last_text}]})
            p = os.path.join(tmpdir, "tr.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                for x in lines:
                    f.write(json.dumps(x, ensure_ascii=False) + "\n")
            return p

        p1 = write_tr(["Bash"], "我先让 d3 判一下这个结果对不对。")
        s1 = {"session_id": "sess_test_1", "hook_event_name": "Stop", "transcript_path": p1, "stop_hook_active": False}
        r1 = d3_hook.on_stop(s1)
        check("Stop 拦截『说到用 d3 但没调』", r1.get("_exit2") is True and "d3_decide" in r1.get("stopReason", ""), str(r1))
        r2 = d3_hook.on_stop(s1)
        check("Stop 同一轮次第二次不再重复拦截（防死循环）", r2 == {}, str(r2))

        s2 = dict(s1, session_id="sess_test_2", stop_hook_active=True)
        check("stop_hook_active=True 直接放行", d3_hook.on_stop(s2) == {})

        p3 = write_tr(["mcp__d3-decision__d3_decide"], "让 d3 判完了，结论是通过。")
        check("本轮真调过 d3_decide（MCP 前缀名）不误拦", d3_hook.on_stop({"session_id": "s3", "transcript_path": p3}) == {})

        p4 = write_tr([], "这个结果很明确，不用 d3 判，我直接给结论：通过。")
        check("否定表达『不用 d3 判』不误拦", d3_hook.on_stop({"session_id": "s4", "transcript_path": p4}) == {})

        p4b = write_tr([], "Stop 保留硬拦截：模型只要嘴上说了「用 d3 判一下」却没真调，仍会被打回补调。另外“用 d3 判”也算示例。")
        check("元讨论引号内示例句『「用 d3 判一下」』不误拦（实测误报复现句）",
              d3_hook.on_stop({"session_id": "s4b", "transcript_path": p4b}) == {})
        p4c = write_tr([], "解释完规则了，这一轮我真要让 d3 判一下结论对不对。")
        check("剥离引号后，引号外的真实调用承诺仍会被拦截",
              d3_hook.on_stop({"session_id": "s4c", "transcript_path": p4c}).get("_exit2") is True)

        # 子进程端到端：exit code = 2 且 stderr 非空、stdout 为合法 JSON
        p5 = write_tr([], "我接下来用 d3_decide 检查一下。")
        proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(server.__file__), "hooks", "d3_hook.py")],
                              input=json.dumps({"session_id": "s_proc", "hook_event_name": "Stop", "transcript_path": p5}),
                              capture_output=True, text=True, encoding="utf-8", timeout=10)
        ok_json = False
        try:
            json.loads(proc.stdout)
            ok_json = True
        except Exception:
            pass
        check("hook 子进程拦截返回 exit=2、stdout 合法 JSON、stderr 带原因",
              proc.returncode == 2 and ok_json and "d3_decide" in proc.stderr, f"rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}")

        # 4. install_hooks 幂等、保留已有 hooks、卸载干净
        sfile = os.path.join(tmpdir, "settings.json")
        base_cfg = {"sandbox": {"enabled": True}, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "my-other-hook.sh"}]}]}}
        with open(sfile, "w", encoding="utf-8") as f:
            json.dump(base_cfg, f)
        install_hooks.main(["--install", "--settings", sfile])
        install_hooks.main(["--install", "--settings", sfile])  # 连装两次
        with open(sfile, encoding="utf-8") as f:
            after2 = json.load(f)
        check("install_hooks 幂等（连装两次条目仍各为 1）", install_hooks.current_status(after2) == {"UserPromptSubmit": 1, "Stop": 1})
        check("install_hooks 保留其他已有 hooks 与顶层字段", len(after2["hooks"]["PreToolUse"]) == 1 and after2["sandbox"] == {"enabled": True})
        backups = [x for x in os.listdir(tmpdir) if os.path.basename(x).startswith("settings.json.bak-d3-")]
        check("install_hooks 写前生成备份", len(backups) >= 1)
        install_hooks.main(["--uninstall", "--settings", sfile])
        with open(sfile, encoding="utf-8") as f:
            after_un = json.load(f)
        check("install_hooks 卸载后不残留 d3 hook", "UserPromptSubmit" not in after_un.get("hooks", {}) and len(after_un.get("hooks", {}).get("PreToolUse", [])) == 1)

        # 5. stats 聚合（上面测试已产生若干 hook/call 记录）
        s = stats.compute(days=1)
        check("stats 统计出 Stop 拦截与 hook 提醒数", s["stop_intercepts"] >= 2 and s["hook_prompt_suggestions"] >= 1, str(s["stop_intercepts"]))
    finally:
        if old_log_dir is None:
            os.environ.pop("D3_LOG_DIR", None)
        else:
            os.environ["D3_LOG_DIR"] = old_log_dir
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_bailian_fallback():
    """v0.6.0：阿里百炼备用通道转换层 + 强制审批闸（全程 mock，不触外网）。"""
    import base64
    import time
    import urllib.error
    import bailian_client as bl

    # 1) 题型转换与返回归一化（直接验证 scenarios._P/_CH/_SC 能消费）
    q_pred = {"type": "predicate", "name": "p1", "instructions": "是否正确"}
    q_ch = {"type": "choice", "name": "c1", "instructions": "选哪个",
            "choices": [{"value": "a", "description": "甲"}, {"value": "b", "description": "乙"}]}
    q_sc = {"type": "score", "name": "s1", "instructions": "打几分", "levels": [{"label": "低"}, {"label": "中"}, {"label": "高"}]}
    bq = bl._to_bailian_question(q_pred, "q0")
    check("阿里 predicate 转为 noul 且不带 choices", bq == {"type": "noul", "instructions": "是否正确"})
    bc = bl._to_bailian_question(q_ch, "q1")
    check("阿里 choice criteria 为 value->desc 字典", bc["type"] == "choice" and bc["criteria"] == {"a": "甲", "b": "乙"})
    bs = bl._to_bailian_question(q_sc, "q2")
    check("阿里 score criteria 为从低到高 label 列表", bs["type"] == "score" and bs["criteria"] == ["低", "中", "高"])

    n_pred = bl._norm_bailian_answer("q0", q_pred, {"type": "noul", "noul": 0.81})
    n_ch = bl._norm_bailian_answer("q1", q_ch, {"type": "choice", "choice": "b", "confidence": 0.66,
                                               "probabilities": {"b": 0.75, "a": 0.25}})
    n_sc = bl._norm_bailian_answer("q2", q_sc, {"type": "score", "score": 1.6, "confidence": 0.9})
    sc_mod = server.sc
    check("noul 概率转成 _P 可读结构且阈值判 yes", sc_mod._P(n_pred)["verdict"] == "yes")
    ch_shape = sc_mod._CH(n_ch)
    check("choice 概率字典转 _CH 列表结构并按概率降序", ch_shape["top"][0]["value"] == "b" and ch_shape["certainty"] == "mid")
    check("score 转成 _SC 可读结构", sc_mod._SC(n_sc, 3)["normalized"] == 0.8)

    # 2) 纯文本 >16 题自动分片合并、input_tokens 累加
    calls_made = []

    def fake_post_text(payload, timeout=60):
        calls_made.append(payload)
        assert "image" not in payload and "images" not in payload and "assets" not in payload
        ans = {}
        for k, v in payload["questions"].items():
            if v["type"] == "noul":
                ans[k] = {"type": "noul", "noul": 0.9}
            elif v["type"] == "choice":
                ans[k] = {"type": "choice", "choice": next(iter(v["criteria"])), "confidence": 0.8,
                          "probabilities": {kk: 1.0 / len(v["criteria"]) for kk in v["criteria"]}}
            else:
                ans[k] = {"type": "score", "score": 1.0, "confidence": 0.8}
        return {"model": "decision-model", "answers": ans, "usage": {"input_tokens": 100}, "latency_ms": 40}

    orig_post = bl._post_once
    orig_bl_call = bl.call
    orig_has_key = bl.has_api_key
    orig_ext_full = bl._extract_images_and_state
    orig_key_env = os.environ.get("D3_FALLBACK_API_KEY")
    os.environ["D3_FALLBACK_API_KEY"] = "sk-test-dummy-key"
    os.environ["D3_NO_CACHE"] = "1"
    try:
        bl._post_once = fake_post_text
        many_qs = [{"type": "predicate", "name": f"p{i}", "instructions": f"判断第{i}条"} for i in range(40)]
        r = bl.call(input_text="材料文本", questions=many_qs)
        check("40 题拆成 16+16+8 共 3 个阿里请求", len(calls_made) == 3 and [len(c["questions"]) for c in calls_made] == [16, 16, 8])
        check("多批合并后 answers 顺序与长度完整", len(r["answers"]) == 40 and r["answers"][39]["name"] == "p39")
        check("input_tokens 跨批累加正确", r["usage"]["input_tokens"] == 300)

        # 3) 多图 assets 按题绑定：全量模拟阿里校验规则（整串引用、ASSET_UNREFERENCED、<=16 asset/单题<=4 图）
        calls_made.clear()
        tiny_png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 64).decode()
        # 直接 mock _extract_images_and_state 以跳过 base64 校验（后面单独测真实 data URL）
        orig_ext = bl._extract_images_and_state
        bl._extract_images_and_state = lambda i, m: ("测试多张图", [tiny_png] * 20)

        def fake_post_assets(payload, timeout=60):
            calls_made.append(payload)
            assert sum(1 for k in ("image", "images", "assets") if k in payload) <= 1, "媒体字段互斥"
            qs = payload["questions"]
            assert len(qs) <= 16, "单请求题数超 16"
            assets = payload.get("assets") or {}
            assert len(assets) <= 16, f"单请求 assets 超 16: {len(assets)}"
            used_all = set()
            for q in qs.values():
                ins = q["instructions"]
                vals = []
                if isinstance(ins, str):
                    vals = [ins]
                elif isinstance(ins, dict):
                    vals = [str(v) for v in ins.values()]
                refs = [v for v in vals if v in assets]  # 整串相等才算引用
                assert len(refs) <= 4, f"单题图片超 4: {refs}"
                used_all.update(refs)
            missing = set(assets.keys()) - used_all
            assert not missing, f"存在未引用 asset（会触发 ASSET_UNREFERENCED）: {missing}"
            ans = {k: {"type": "noul", "noul": 0.2} for k in qs}
            return {"model": "decision-model", "answers": ans, "usage": {"input_tokens": 200}}

        bl._post_once = fake_post_assets
        # 20 张图，每图 1 个带编号问题 -> 全部按题绑定、不跨批丢图
        q20 = [{"type": "predicate", "name": f"q{i}", "instructions": f"第{i}张图是否合格"} for i in range(1, 21)]
        calls_made.clear()
        msg20 = [{"role": "user", "content": [{"type": "input_image", "image_url": tiny_png} for _ in range(20)]}]
        r20 = bl.call(messages=msg20, questions=q20)
        # 验证每条答案都拿到了且每个请求内引用完整
        check("20 图按题绑定多批合并完整且无未引用 asset", len(r20["answers"]) == 20 and len(calls_made) >= 2)
        # 验证 s4_overlap 这类命名只绑定第 4 张图，而不是所有图
        calls_made.clear()
        msg5 = [{"role": "user", "content": [{"type": "input_image", "image_url": tiny_png} for _ in range(5)]}]
        qs5 = [{"type": "predicate", "name": f"s{k}_overlap", "instructions": f"第 {k} 页有重叠吗"} for k in range(1, 6)]
        # s1 指令含“第 1 页”，name s1_overlap 也能定位
        bl._extract_images_and_state = orig_ext
        # 用可控 5 图（避免 tiny_png 校验）
        bl._extract_images_and_state = lambda i, m: ("5页图", [tiny_png] * 5)
        bl.call(messages=msg5, questions=qs5)
        first_assets = set(calls_made[0]["assets"].keys())
        s1_ins = calls_made[0]["questions"]["q0"]["instructions"]
        ref_imgs_s1 = [v for k, v in s1_ins.items() if k.startswith("image_") and v in first_assets]
        check("第 1 页的问题在 assets 模式下只绑定 1 张对应图", len(ref_imgs_s1) == 1, str(s1_ins))
        bl._extract_images_and_state = orig_ext

        # 4) 阿里错误码映射
        e_auth = bl._map_error(401, '{"code":"InvalidApiKey","message":"bad key"}')
        e_asset = bl._map_error(400, '{"code":"InvalidParameter","error_code":"ASSET_UNREFERENCED","message":"Asset x has no matching full-string reference.","details":{"field":"/assets/x"}}')
        e_timeout = bl._map_error(400, '{"code":"InvalidParameter","error_code":"IMAGE_DOWNLOAD_TIMEOUT","message":"download timeout"}')
        check("阿里 401 映射为 AUTH", e_auth.code == "AUTH")
        check("ASSET_UNREFERENCED 映射为 BAD_REQUEST 且带 error_code", e_asset.code == "BAD_REQUEST" and "ASSET_UNREFERENCED" in e_asset.message)
        check("IMAGE_DOWNLOAD_TIMEOUT 属可重试源站故障而非参数死错", e_timeout.code == "UPSTREAM_FAULT")

        # 5) server 审批闸：不批不发、审批单绑定参数、一次性、过期作废
        orig_d3_call = d3.call
        bl_calls = []
        def fake_bl_call(i, m, qs, timeout=None, deadline=None):
            bl_calls.append((i, qs))
            return {"model": "decision-model", "provider": "aliyun-bailian",
                    "answers": [{"name": a["name"], "type": "predicate", "probability": 0.95} for a in qs],
                    "usage": {"input_tokens": 88}, "bailian_requests": 1, "_cached": False}

        try:
            server.bl.call = fake_bl_call
            server.bl.has_api_key = lambda: True
            server._APPROVALS.clear()
            d3.call = lambda *a, **kw: (_ for _ in ()).throw(d3.D3Error("UPSTREAM_FAULT", "科大 404 故障", "自行判断"))
            base_args = {"scenario": "custom", "input": "1+1=2", "questions": [{"type": "predicate", "name": "ok", "instructions": "等式正确"}]}

            # A. 科大故障时默认返回审批要求，阿里 0 调用
            r1 = server.handle_call(dict(base_args))
            check("科大 UPSTREAM_FAULT 时返回 FALLBACK_APPROVAL_REQUIRED 且不自动发阿里",
                  r1["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_REQUIRED" and len(bl_calls) == 0)
            aid = r1["structuredContent"]["error"]["fallback_offer"]["approval_id"]

            # B. 带 aid 但无同意原话 -> 拒绝且不调用阿里（注意：该单已被消费）
            bad_args = dict(base_args, fallback_approval_id=aid, user_consent_quote="")
            rb = server.handle_call(bad_args)
            check("缺 user_consent_quote 审批拒绝且阿里 0 调用",
                  rb["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID" and len(bl_calls) == 0)

            # 重新拿一张审批单，测试参数被篡改时作废
            r2 = server.handle_call(dict(base_args))
            aid2 = r2["structuredContent"]["error"]["fallback_offer"]["approval_id"]
            tampered = dict(base_args, input="1+1=3（改过的内容）", fallback_approval_id=aid2, user_consent_quote="同意用阿里")
            rt = server.handle_call(tampered)
            check("审批后改动输入内容，哈希校验拦截", rt["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID" and len(bl_calls) == 0)

            # C. 合法审批通过 -> 调阿里成功且标注 provider 与来源
            r3 = server.handle_call(dict(base_args))
            aid3 = r3["structuredContent"]["error"]["fallback_offer"]["approval_id"]
            ok_args = dict(base_args, fallback_approval_id=aid3, user_consent_quote="可以，换阿里跑吧")
            rok = server.handle_call(ok_args)
            check("审批通过后成功走阿里并返回结果", rok["structuredContent"]["ok"] is True and len(bl_calls) == 1)
            check("返回结果明确标注 provider 与阿里来源提示",
                  rok["structuredContent"]["provider"] == "aliyun-bailian" and "阿里云百炼" in rok["content"][0]["text"] and "decision-model" in rok["content"][0]["text"])

            # D. 复用同一审批单 -> 拒绝
            reuse = server.handle_call(ok_args)
            check("同一审批单复用第二次被拒绝（一次性）", reuse["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID" and len(bl_calls) == 1)

            # E. 过期审批单 -> 拒绝
            r4 = server.handle_call(dict(base_args))
            aid4 = r4["structuredContent"]["error"]["fallback_offer"]["approval_id"]
            server._APPROVALS[aid4]["expires_at"] = time.time() - 1
            rexp = server.handle_call(dict(base_args, fallback_approval_id=aid4, user_consent_quote="同意"))
            check("过期审批单被拒绝", rexp["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID" and len(bl_calls) == 1)

            # F. request_aliyun=true 主动请求也需审批，且不会先白调一次科大
            ustc_calls = []
            d3.call = lambda *a, **kw: ustc_calls.append(1)
            ral = server.handle_call(dict(base_args, request_aliyun=True))
            check("request_aliyun=true 也需用户审批、不白调科大也不发阿里",
                  ral["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_REQUIRED" and len(ustc_calls) == 0 and len(bl_calls) == 1)

            # G. 科大 BAD_REQUEST（参数格式错）不提供阿里备用，直接报错
            d3.call = lambda *a, **kw: (_ for _ in ()).throw(d3.D3Error("BAD_REQUEST", "格式错", "改格式"))
            rbr = server.handle_call(dict(base_args))
            check("科大 BAD_REQUEST 不触发阿里备用", rbr["structuredContent"]["error"]["code"] == "BAD_REQUEST" and len(bl_calls) == 1)
        finally:
            d3.call = orig_d3_call
    finally:
        bl._post_once = orig_post
        bl.call = orig_bl_call
        bl.has_api_key = orig_has_key
        bl._extract_images_and_state = orig_ext_full
        if orig_key_env is None:
            os.environ.pop("D3_FALLBACK_API_KEY", None)
        else:
            os.environ["D3_FALLBACK_API_KEY"] = orig_key_env
        os.environ.pop("D3_NO_CACHE", None)


def test_v070_features():
    """v0.7.0：第一组图片安全/可控压缩/custom图号 + 第二组阿里绑图与预览 + 第三组审批容错与动态截止时间。

    全程本地临时目录与 mock，不发出任何真实网络请求。
    """
    import base64
    import shutil
    import time
    import urllib.request
    from PIL import Image
    import bailian_client as bl

    print("== v0.7.0 G1: 图片魔数白名单 / 模型可选压缩 / custom 图k 标签 ==")
    tmp = tempfile.mkdtemp(prefix="d3_v070_img_")
    p_small = os.path.join(tmp, "small.png")
    p_big = os.path.join(tmp, "big.png")
    p_fake_png = os.path.join(tmp, "evil.png")
    p_json = os.path.join(tmp, "conf.json")
    p_pdf = os.path.join(tmp, "doc.pdf")
    Image.new("RGB", (400, 300), (200, 40, 40)).save(p_small, format="PNG")
    # 随机噪声大图：保证体积 >10MB 且边长 >2048
    noise_bytes = os.urandom(2500 * 1700 * 3)
    Image.frombytes("RGB", (2500, 1700), noise_bytes).save(p_big, format="PNG")
    with open(p_fake_png, "wb") as f:
        f.write(b'{"not":"an image, extension lies"}')
    with open(p_json, "w", encoding="utf-8") as f:
        f.write('{"secret_token": "should-never-be-sent"}')
    with open(p_pdf, "wb") as f:
        f.write(b"%PDF-1.4 fake pdf bytes")

    for label, path in [(".png 后缀但非图片魔数被拒", p_fake_png), (".json 配置拒绝", p_json), ("PDF 拒绝直传", p_pdf)]:
        try:
            sc._data_url(path)
            check("G1 " + label, False, "未抛异常")
        except ValueError as e:
            check("G1 " + label, "魔数" in str(e) or "图片" in str(e), str(e)[:80])

    url_orig, meta_orig = sc._prepare_image(p_small, mode="original")
    raw_small = open(p_small, "rb").read()
    decoded_b64 = base64.b64decode(url_orig.split(",", 1)[1])
    check("G1 original 模式原图字节逐位不变（不压缩）", meta_orig["action"] == "original" and decoded_b64 == raw_small)

    url_c, meta_c = sc._prepare_image(p_small, mode="compress", max_side=256)
    check("G1 compress 模式按 image_max_side=256 缩放压缩且体积变小",
          max(meta_c["size"]) == 256 and meta_c["out_bytes"] < meta_c["orig_bytes"] and meta_c["action"] == "resized_compressed",
          str(meta_c))

    url_a_small, meta_a_small = sc._prepare_image(p_small, mode="auto")
    check("G1 auto 模式对正常小图原样直传不压缩", meta_a_small["action"] == "original" and base64.b64decode(url_a_small.split(",", 1)[1]) == raw_small)

    url_a_big, meta_a_big = sc._prepare_image(p_big, mode="auto")
    check("G1 auto 模式对超大超边限图自动缩压到 max_side 内且明显变小",
          max(meta_a_big["size"]) <= sc.DEFAULT_IMAGE_MAX_SIDE and meta_a_big["out_bytes"] < meta_a_big["orig_bytes"],
          str(meta_a_big))

    try:
        sc._prepare_image(p_big, mode="original")
        check("G1 original 模式拒绝 >10MB 大图直传", False, "未拒绝")
    except ValueError as e:
        check("G1 original 模式拒绝 >10MB 大图直传并提示压缩", "10MB" in str(e) and "compress" in str(e), str(e))

    cb = sc.cu_build({"input": "比较两页", "images": [p_small, p_small],
                      "questions": [{"type": "predicate", "name": "q1", "instructions": "图1 和图2 哪个更好"}]})
    parts = cb["messages"][0]["content"]
    seq = [(p["type"], p.get("text", "")) for p in parts]
    check("G1 custom 多图插入 图1：/图2： 标签且顺序正确",
          seq[1] == ("input_text", "图1：") and parts[2]["type"] == "input_image"
          and seq[3] == ("input_text", "图2：") and parts[4]["type"] == "input_image"
          and "图1至图2" in seq[0][1], str(seq))

    # server 层图片拒绝时绝不进入 d3.call，压缩时输出 image_info 与摘要回执
    orig_d3_call = d3.call
    try:
        net_calls = []
        d3.call = lambda *a, **kw: net_calls.append(1)
        r_bad_img = server.handle_call({"scenario": "custom", "input": "测试", "images": [p_fake_png],
                                        "questions": [{"type": "predicate", "name": "q", "instructions": "ok?"}]})
        check("G1 server 拦截伪装图片时返回 BAD_REQUEST 且上游零调用",
              r_bad_img["structuredContent"]["error"]["code"] == "BAD_REQUEST" and not net_calls)

        d3.call = lambda *a, **kw: {"answers": [{"name": "q", "type": "predicate", "probability": 0.9}],
                                    "model": "d3-turbo", "usage": {}, "_cached": False}
        r_comp = server.handle_call({"scenario": "custom", "images": [p_small], "image_mode": "compress", "image_max_side": 256,
                                     "questions": [{"type": "predicate", "name": "q", "instructions": "图1 红吗"}]})
        env_c = r_comp["structuredContent"]
        check("G1 server 返回图片压缩透明回执（摘要 + image_info）",
              env_c["ok"] and "图片预处理" in r_comp["content"][0]["text"] and len(env_c.get("image_info") or []) == 1
              and env_c["image_info"][0]["out_bytes"] < env_c["image_info"][0]["orig_bytes"])
    finally:
        d3.call = orig_d3_call

    print("== v0.7.0 G2: 阿里图号正则 / 孤儿图与混合题分批 / 预览按题分支估算 ==")
    for bad_instr in ["第 2 个步骤是否早于第 3 个步骤？", "对比第 1 组和第 2 组实验条件", "第 10 个指标是否达标？", "第 3 种方案优于第 4 种吗"]:
        got = bl._asset_ids_for_question(0, {"name": "check_logic", "instructions": bad_instr}, 16)
        check(f"G2 非图序号不误绑图片：{bad_instr}", got == [], str(got))
    pos_cases = [
        ("第1页排版是否清晰", [1]),
        ("图 3 与图 5 是否一致", [3, 5]),
        ("第 12 张图有无裁切", [12]),
        ("page 4 layout ok?", [4]),
        ("图1~图3 哪页最密", [1, 2, 3]),
    ]
    for instr, exp_ids in pos_cases:
        got = bl._asset_ids_for_question(0, {"name": "q_gen", "instructions": instr}, 16)
        check(f"G2 明确图号正确识别：{instr}", got == exp_ids, f"{got} != {exp_ids}")

    # 4 张图但只点名图1与图2：孤儿 img_3/img_4 绝不塞进 assets 请求
    tiny = "data:image/png;base64,iVBORw0KGgo="
    m4 = [{"role": "user", "content": [{"type": "input_image", "image_url": tiny} for _ in range(4)]}]
    qs2 = [{"type": "predicate", "name": "a1", "instructions": "图1 是否清晰"},
           {"type": "predicate", "name": "a2", "instructions": "图2 是否清晰"}]
    plan_orph = bl._plan_requests(None, m4, qs2)
    all_assets_keys = set()
    for st in plan_orph:
        all_assets_keys.update((st.get("media_value") or {}).keys() if st["media_field"] == "assets" else [])
    check("G2 未被点名的孤儿图不进入 assets 请求、不硬塞给无关题", all_assets_keys == {"img_1", "img_2"}, str(all_assets_keys))

    # 混合题：1 题明确图1、1 题未指图 -> 前者走 assets 只含 img_1，后者单独走共享 images 看到全部图，且答案索引不错位
    qs_mix = [{"type": "predicate", "name": "only_first", "instructions": "图1 是否有字"},
              {"type": "predicate", "name": "overall", "instructions": "整体哪一页最清楚"}]
    m2 = [{"role": "user", "content": [{"type": "input_image", "image_url": tiny}, {"type": "input_image", "image_url": tiny}]}]
    plan_mix = bl._plan_requests(None, m2, qs_mix)
    asset_chunks = [s for s in plan_mix if s["media_field"] == "assets"]
    img_chunks = [s for s in plan_mix if s["media_field"] == "images"]
    check("G2 混合指图/未指图问题分流：明确题走 assets、未指题走共享 images 全图",
          len(asset_chunks) == 1 and len(img_chunks) == 1
          and set(asset_chunks[0]["media_value"].keys()) == {"img_1"}
          and asset_chunks[0]["orig"] == [0] and img_chunks[0]["orig"] == [1]
          and len(img_chunks[0]["media_value"]) == 2, str([(s["media_field"], s["orig"]) for s in plan_mix]))

    orig_post_once = bl._post_once
    orig_no_cache = os.environ.get("D3_NO_CACHE")
    try:
        os.environ["D3_NO_CACHE"] = "1"
        # mock 阿里回传：name 含 only_first 的给 0.91，overall 给 0.22，验证跨批映射回原索引
        def fake_mixed_post(payload, timeout=60, deadline=None):
            ans = {}
            for k, v in payload["questions"].items():
                ins = v["instructions"]
                ins_s = ins.get("question", "") if isinstance(ins, dict) else str(ins)
                ans[k] = {"type": "noul", "noul": 0.91 if "图1" in ins_s else 0.22}
            return {"model": "decision-model", "answers": ans, "usage": {"input_tokens": 123}, "latency_ms": 30}
        bl._post_once = fake_mixed_post
        rmix = bl.call(messages=m2, questions=qs_mix)
        check("G2 分流分批合并后答案仍严格对应原问题索引",
              abs(rmix["answers"][0]["probability"] - 0.91) < 1e-6 and abs(rmix["answers"][1]["probability"] - 0.22) < 1e-6,
              str(rmix["answers"]))

        # 预览估算：同一段 state，1 题与 16 题（未超 16 题 HTTP 批上限）对比
        state_text = "界面钝化与载流子输运机制分析。" * 300  # 4800 字
        def mk_qs(n):
            return [{"type": "predicate", "name": f"c{k}", "instructions": f"第{k}项机理陈述是否与数据一致"} for k in range(n)]
        o1 = bl.preview_offer(state_text, None, mk_qs(1))
        o16 = bl.preview_offer(state_text, None, mk_qs(16))
        check("G2 预览按「每题分支各背一份 state」估算而非只乘 HTTP 批数（16题1批，token 远超 1 题）",
              o16["bailian_http_requests"] == 1 and o16["est_input_tokens_total"] > 8 * o1["est_input_tokens_total"]
              and o16["est_input_tokens_total"] < 25 * o1["est_input_tokens_total"],
              f"o1={o1['est_input_tokens_total']} o16={o16['est_input_tokens_total']}")
        # 含图片预览：HTTP 批次数与真实 _plan_requests 一致，且图片 token 计入总估算
        m20 = [{"role": "user", "content": [{"type": "input_text", "text": "20页"}] + [{"type": "input_image", "image_url": tiny} for _ in range(20)]}]
        q20p = [{"type": "predicate", "name": f"p{i}", "instructions": f"第{i}张图合格吗"} for i in range(1, 21)]
        o_img = bl.preview_offer(None, m20, q20p)
        n_real_plan = len(bl._plan_requests(None, m20, q20p))
        check("G2 含图预览的 HTTP 批次数与真实分批计划精确一致且图片 token 纳入总额",
              o_img["bailian_http_requests"] == n_real_plan and n_real_plan >= 2
              and o_img["est_image_tokens_branch_billed"] > 0
              and o_img["est_input_tokens_total"] > o_img["est_input_tokens_text_only"],
              str(o_img))
    finally:
        bl._post_once = orig_post_once
        if orig_no_cache is None:
            os.environ.pop("D3_NO_CACHE", None)
        else:
            os.environ["D3_NO_CACHE"] = orig_no_cache

    print("== v0.7.0 G3: 审批容错持久化（成功才消费）与模型动态 timeout_budget_s ==")
    log_dir_old = os.environ.get("D3_LOG_DIR")
    tmp_logs = tempfile.mkdtemp(prefix="d3_v070_appr_")
    os.environ["D3_LOG_DIR"] = tmp_logs
    server._APPROVAL_STORE_PATH = None
    server._load_approvals(force=True)
    orig_d3_call2 = d3.call
    orig_bl_call2 = server.bl.call
    orig_has_key2 = server.bl.has_api_key
    secret_input = "机密演讲稿未公开段落 XYZ987"
    base_qs = [{"type": "predicate", "name": "ok", "instructions": "是否成立"}]
    base_args = {"scenario": "custom", "input": secret_input, "questions": base_qs}

    def fake_ustc_down(*a, **kw):
        raise d3.D3Error("UPSTREAM_FAULT", "科大网关故障模拟", "自行判断")

    def fake_ali_ok(i, m, qs, timeout=None, deadline=None):
        return {"model": "decision-model", "provider": "aliyun-bailian",
                "answers": [{"name": q["name"], "type": "predicate", "probability": 0.88} for q in qs],
                "usage": {"input_tokens": 100}, "bailian_requests": 1, "_cached": False}

    try:
        d3.call = fake_ustc_down
        server.bl.has_api_key = lambda: True
        server.bl.call = fake_ali_ok
        os.environ.pop("D3_NO_CACHE", None)

        # 1. 缺 quote / 改参数被拒均不销毁审批单，原参数带合法 quote 仍可成功
        r_iss = server.handle_call(dict(base_args, request_aliyun=True))
        aid1 = r_iss["structuredContent"]["error"]["fallback_offer"]["approval_id"]
        rb_noq = server.handle_call(dict(base_args, fallback_approval_id=aid1, user_consent_quote=""))
        check("G3 缺同意原话拒绝但未销毁审批单", rb_noq["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID")
        rb_tamp = server.handle_call(dict(base_args, input=secret_input + "篡改", fallback_approval_id=aid1, user_consent_quote="批准"))
        check("G3 参数篡改拒绝但未销毁审批单", rb_tamp["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID")
        rok1 = server.handle_call(dict(base_args, fallback_approval_id=aid1, user_consent_quote="批准走阿里"))
        check("G3 同一张审批单在补正 quote/恢复原参数后无需重批即可成功", rok1["structuredContent"]["ok"] is True)
        # 成功后立即作废
        rre = server.handle_call(dict(base_args, fallback_approval_id=aid1, user_consent_quote="批准走阿里"))
        check("G3 成功消费后审批单立即作废不可复用", rre["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID")

        # 2. 网络失败不消耗审批单，可在原有效期内直接重试，且允许调大 timeout_budget_s（不入指纹）
        n_bl_calls = [0]
        def fail_once_then_ok(i, m, qs, timeout=None, deadline=None):
            n_bl_calls[0] += 1
            if n_bl_calls[0] == 1:
                raise d3.D3Error("UPSTREAM_FAULT", "阿里网络超时模拟", "稍后重试")
            # 校验 server 确实传了 deadline 与按预算收敛的 timeout
            assert deadline is not None and timeout is not None and timeout <= 90
            return fake_ali_ok(i, m, qs, timeout=timeout, deadline=deadline)
        server.bl.call = fail_once_then_ok
        r2_iss = server.handle_call(dict(base_args, request_aliyun=True, timeout_budget_s=30))
        aid2 = r2_iss["structuredContent"]["error"]["fallback_offer"]["approval_id"]
        r2_fail = server.handle_call(dict(base_args, fallback_approval_id=aid2, user_consent_quote="批准换阿里", timeout_budget_s=30))
        e2 = r2_fail["structuredContent"]["error"]
        check("G3 阿里网络失败返回 approval_retryable=True 且不消耗审批单",
              r2_fail["structuredContent"]["ok"] is False and e2.get("approval_retryable") is True and e2.get("approval_attempts_left") == 2)
        r2_retry = server.handle_call(dict(base_args, fallback_approval_id=aid2, user_consent_quote="批准换阿里", timeout_budget_s=120))
        check("G3 沿用原审批单+原同意原话仅调大 timeout_budget_s 重试成功",
              r2_retry["structuredContent"]["ok"] is True and n_bl_calls[0] == 2
              and r2_retry["structuredContent"].get("timeout_budget_s") == 120.0, str(r2_retry["structuredContent"]))

        # 3. 重启持久化：清内存强制从磁盘恢复，且磁盘文件不含输入原文/同意原话，恢复后仍可用
        server.bl.call = fake_ali_ok
        r3_iss = server.handle_call(dict(base_args, request_aliyun=True))
        aid3 = r3_iss["structuredContent"]["error"]["fallback_offer"]["approval_id"]
        store_path = os.path.join(tmp_logs, "aliyun_approvals.json")
        raw_store = open(store_path, encoding="utf-8").read()
        check("G3 审批单持久化文件存在且不含判断原文与同意原话",
              os.path.isfile(store_path) and secret_input not in raw_store and "批准走阿里" not in raw_store and "user_consent_quote" not in raw_store)
        server._APPROVALS.clear()
        server._APPROVAL_STORE_PATH = None  # 模拟 MCP 进程重启后内存清空
        r3_after_restart = server.handle_call(dict(base_args, fallback_approval_id=aid3, user_consent_quote="重启前用户已批准的原话"))
        check("G3 模拟进程重启后从磁盘恢复审批单并正常执行成功", r3_after_restart["structuredContent"]["ok"] is True)

        # 4. 最大尝试次数封顶防无限重发：持续网络失败最多调阿里 MAX_APPROVAL_ATTEMPTS 次，第 4 次直接拒在本地
        always_fail_n = [0]
        def always_net_fail(i, m, qs, timeout=None, deadline=None):
            always_fail_n[0] += 1
            raise d3.D3Error("UPSTREAM_FAULT", "持续网络失败", "稍后重试")
        server.bl.call = always_net_fail
        r4_iss = server.handle_call(dict(base_args, request_aliyun=True))
        aid4 = r4_iss["structuredContent"]["error"]["fallback_offer"]["approval_id"]
        a4_args = dict(base_args, fallback_approval_id=aid4, user_consent_quote="批准一次")
        outs4 = [server.handle_call(dict(a4_args)) for _ in range(4)]
        check("G3 同一审批单最大尝试 3 次封顶、第 4 次不再外发阿里",
              always_fail_n[0] == server.MAX_APPROVAL_ATTEMPTS
              and outs4[0]["structuredContent"]["error"].get("approval_retryable") is True
              and outs4[2]["structuredContent"]["error"].get("approval_retryable") is False
              and outs4[3]["structuredContent"]["error"]["code"] == "FALLBACK_APPROVAL_INVALID",
              f"bl_calls={always_fail_n[0]}")

        # 5. timeout_budget_s 参数校验与 d3_client 硬截止行为
        d3.call = fake_ali_ok
        check("G3 timeout_budget_s 越界（3s / 999s）在本地 BAD_REQUEST 拦截",
              server.handle_call(dict(base_args, timeout_budget_s=3))["structuredContent"]["error"]["code"] == "BAD_REQUEST"
              and server.handle_call(dict(base_args, timeout_budget_s=999))["structuredContent"]["error"]["code"] == "BAD_REQUEST")
        seen_kw = {}
        def cap_d3(i, m, qs, timeout=None, deadline=None):
            seen_kw.update(timeout=timeout, deadline=deadline)
            return fake_ali_ok(i, m, qs, timeout=timeout, deadline=deadline)
        d3.call = cap_d3
        r_b45 = server.handle_call(dict(base_args, timeout_budget_s=45))
        check("G3 server 将模型传入的 45s 预算换算成 deadline 与单次 timeout 传给客户端",
              r_b45["structuredContent"]["ok"] and seen_kw["timeout"] == 45
              and 38.0 < (seen_kw["deadline"] - time.monotonic()) <= 45.5, str(seen_kw))

        # d3_client 直连单测：urlopen 每次慢超时但 budget 只有 0.5s -> 不得跑满 90s*3，须迅速抛 TIMEOUT_BUDGET
        orig_urlopen = urllib.request.urlopen
        orig_req_times = list(d3._REQ_TIMES)
        orig_env_no_cache = os.environ.get("D3_NO_CACHE")
        os.environ["D3_NO_CACHE"] = "1"
        orig_ustc_env = os.environ.get("D3_API_KEY")
        os.environ["D3_API_KEY"] = "sk-test-dummy-key"
        try:
            d3._REQ_TIMES.clear()
            def slow_timeout(req, timeout=None):
                time.sleep(0.15)
                raise TimeoutError("simulated socket timeout")
            urllib.request.urlopen = slow_timeout
            t_s = time.monotonic()
            try:
                orig_d3_call2(input_text="截止时间单测", questions=[{"type": "predicate", "name": "q", "instructions": "ok"}],
                        timeout=90, deadline=time.monotonic() + 0.5)
                check("G3 d3_client 超预算快速抛 TIMEOUT_BUDGET", False, "未抛异常")
            except d3.D3Error as e:
                el = time.monotonic() - t_s
                check("G3 d3_client 超预算快速抛 TIMEOUT_BUDGET（远小于旧版 334s）",
                      e.code == "TIMEOUT_BUDGET" and el < 1.5, f"code={e.code} elapsed={el:.2f}s")

            # 限流器长等待同样受 deadline 约束，不睡满 60s
            d3._REQ_TIMES[:] = [time.monotonic()] * d3._RATE_LIMIT_PER_MIN
            t_t = time.monotonic()
            try:
                d3._throttle(deadline=time.monotonic() + 5.0)
                check("G3 限流器等待超出剩余预算时立即抛 TIMEOUT_BUDGET", False)
            except d3.D3Error as e:
                check("G3 限流器等待超出剩余预算时立即抛 TIMEOUT_BUDGET（<0.2s）",
                      e.code == "TIMEOUT_BUDGET" and (time.monotonic() - t_t) < 0.2)
        finally:
            urllib.request.urlopen = orig_urlopen
            d3._REQ_TIMES[:] = orig_req_times
            if orig_env_no_cache is None:
                os.environ.pop("D3_NO_CACHE", None)
            else:
                os.environ["D3_NO_CACHE"] = orig_env_no_cache
            if orig_ustc_env is None:
                os.environ.pop("D3_API_KEY", None)
            else:
                os.environ["D3_API_KEY"] = orig_ustc_env
    finally:
        d3.call = orig_d3_call2
        server.bl.call = orig_bl_call2
        server.bl.has_api_key = orig_has_key2
        if log_dir_old is None:
            os.environ.pop("D3_LOG_DIR", None)
        else:
            os.environ["D3_LOG_DIR"] = log_dir_old
        server._APPROVAL_STORE_PATH = None
        server._load_approvals(force=True)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp_logs, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
