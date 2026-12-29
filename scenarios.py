# -*- coding: utf-8 -*-
"""scenarios.py — 7 个 scenario 的问题模板 + 结果整理（阈值与判定统一在这里）。

每个 scenario 一个 dict：
  build(args)  -> {"input": str|None, "messages": list|None, "questions": [...]}
  shape(answers, args, built) -> dict（结构化结果，含 verdict）
  summarize(data) -> str（给主模型读的紧凑文本）

阈值（v0.4.0 调整：收窄犹豫带，避免把「75% 以上把握」误判为 unsure）：
  predicate: P>=0.75 yes, P<=0.25 no, 中间 unsure
  choice:    confidence>=0.70 采纳 top1, 0.40~0.70 低置信, <0.40 很低
  score:     score 为 0 起算期望档位, normalized=score/(n-1); confidence>=0.50 才算可靠
"""
from __future__ import annotations

import base64
import io
import os

P_HI, P_LO = 0.75, 0.25
C_HI, C_LO = 0.70, 0.40
S_CONF = 0.50

LEVELS_5 = ["很差", "较差", "一般", "较好", "很好"]
DEFAULT_DIMS = ["importance", "urgency"]
DIM_LEVELS = {
    "importance": ["无关紧要", "较不重要", "一般", "比较重要", "非常重要"],
    "urgency": ["完全没有时间压力", "可以缓一缓", "正常", "比较紧", "非常紧急，需立刻处理"],
}
QUALITY_CHOICES = [
    {"value": "ok", "description": "内容完整，留白合适，可以直接用"},
    {"value": "cut_content", "description": "内容被边缘裁断（文字/图形不完整）"},
    {"value": "too_whitespace", "description": "图被缩得太小，四周留白过多"},
    {"value": "partial_subject", "description": "主体不完整或偏离（如坐标轴/关键部分缺失）"},
]


# ---------- 基础构件 ----------
def _pred(name, instr):
    return {"type": "predicate", "name": name, "instructions": instr}


def _choice(name, instr, choices):
    out = []
    for c in choices:
        if isinstance(c, str):
            out.append({"value": c, "description": c})
        else:
            out.append({"value": c["value"], "description": c.get("description", "")})
    return {"type": "choice", "name": name, "instructions": instr, "choices": out}


def _score(name, instr, labels):
    return {"type": "score", "name": name, "instructions": instr,
            "levels": [{"label": l} for l in labels]}


def _ans_map(answers):
    return {a.get("name"): a for a in (answers or [])}


def _vp(p):
    return "yes" if p >= P_HI else ("no" if p <= P_LO else "unsure")


def _P(ans):
    p = float(ans["probability"])
    return {"probability": round(p, 4), "verdict": _vp(p)}


def _CH(ans):
    conf = float(ans.get("confidence", 0.0))
    probs = sorted(ans.get("probabilities", []), key=lambda x: -x["probability"])
    top = [{"value": t["value"], "probability": round(float(t["probability"]), 4)} for t in probs[:3]]
    return {
        "choice": ans.get("choice"),
        "confidence": round(conf, 4),
        "verdict": ans.get("choice") if conf >= C_HI else "unsure",
        "certainty": "high" if conf >= C_HI else ("mid" if conf >= C_LO else "low"),
        "top": top,
    }


def _SC(ans, n):
    s = float(ans.get("score", 0.0))
    c = float(ans.get("confidence", 0.0))
    denom = max(n - 1, 1)
    return {"score": round(s, 3), "max": n - 1, "normalized": round(s / denom, 3),
            "confidence": round(c, 4), "reliable": c >= S_CONF}


# ============================================================
# 1. tool_call — 工具调用判断
# ============================================================
def tc_build(args):
    task = str(args.get("task", "")).strip()
    tools = args.get("tools") or []
    if not task:
        raise ValueError("tool_call 需要 task（当前任务描述）")
    if not tools:
        raise ValueError("tool_call 需要 tools（[{name, description}] 或字符串数组）")
    norm = []
    for t in tools:
        if isinstance(t, str):
            norm.append({"name": t, "description": ""})
        elif isinstance(t, dict) and t.get("name"):
            norm.append({"name": str(t["name"]), "description": str(t.get("description", ""))})
    if not norm:
        raise ValueError("tools 里没有有效的工具名")
    lines = [f"任务：{task}", "", "可用工具："]
    for t in norm:
        lines.append(f"- {t['name']}：{t['description']}" if t["description"] else f"- {t['name']}")
    if args.get("progress"):
        lines += ["", f"当前进展：{args['progress']}"]
    if args.get("history"):
        lines += ["", "已调用过的工具：" + "、".join(str(x) for x in args["history"])]
    qs = [
        _pred("need_tool", "根据当前任务与已有进展，现在是否需要调用某个可用工具（而不是靠现有信息直接回答）？"),
        _choice("best_tool", "为了完成用户当前这个请求，下一步最直接应该调用哪个工具？",
                [{"value": t["name"], "description": t["description"]} for t in norm]
                + [{"value": "__none__", "description": "不需要调用任何工具 / 都不合适"}]),
        _pred("need_confirm", "这个工具调用会对外发送信息/不可逆/改写文件吗？若是，执行前应先征得用户明确同意。"),
        _pred("already_done", "完成该任务所需的工具调用，是否已经在当前进展/历史中完成过（无需重复调用）？"),
        _score("info_gain", "调用该工具能带来多少新的关键信息？", ["几乎没有", "很少", "有一些", "较多", "非常多"]),
        _pred("need_ask_user", "完成这个任务所需的信息是否不足或有歧义，需要先向用户询问澄清（而不是靠猜测）？"),
    ]
    return {"input": "\n".join(lines), "messages": None, "questions": qs, "tools": norm}


def tc_shape(answers, args, built):
    m = _ans_map(answers)
    need = _P(m["need_tool"])
    best = _CH(m["best_tool"])
    confirm = _P(m["need_confirm"])
    done = _P(m["already_done"])
    gain = _SC(m["info_gain"], 5)

    if need["verdict"] == "no":
        advice = "do_not_call"
    elif need["verdict"] == "unsure" or best["verdict"] == "unsure":
        advice = "unsure"
    elif best["choice"] == "__none__":
        advice = "do_not_call"
    else:
        advice = f"call:{best['choice']}"

    ask = _P(m["need_ask_user"])
    return {"advice": advice, "need_tool": need, "best_tool": best,
            "need_confirm": confirm, "already_done": done, "info_gain": gain, "need_ask_user": ask}


def tc_summary(d):
    b = d["best_tool"]
    head = f"[工具调用判断] 建议={d['advice']}"
    if d["advice"].startswith("call:"):
        head += f"（{b['choice']}，conf={b['confidence']}，{b['certainty']}）"
    return (
        head + "\n"
        f"  need_tool={d['need_tool']['verdict']} (P={d['need_tool']['probability']}) | "
        f"need_confirm={d['need_confirm']['verdict']} (P={d['need_confirm']['probability']}) | "
        f"already_done={d['already_done']['verdict']} (P={d['already_done']['probability']}) | "
        f"info_gain={d['info_gain']['normalized']} (conf={d['info_gain']['confidence']}) | "
        f"ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']})"
    )


# ============================================================
# 2. workflow — 任务流程判断
# ============================================================
def wf_build(args):
    goal = str(args.get("goal", "")).strip()
    steps = [str(s) for s in (args.get("steps") or [])]
    if not goal:
        raise ValueError("workflow 需要 goal（任务目标）")
    if not (2 <= len(steps) <= 20):
        raise ValueError("workflow 需要 2–20 个 steps（超过 20 会超出 64 问上限）")
    lines = [f"目标：{goal}"]
    if args.get("constraints"):
        lines.append(f"约束条件：{args['constraints']}")
    lines += ["", "步骤列表："]
    for i, s in enumerate(steps, 1):
        lines.append(f"S{i}. {s}")
    n = len(steps)
    qs = [
        _pred("goal_covered", "按这些步骤执行，能达成目标吗？"),
        _score("flow_quality", "这套步骤作为任务流程的合理性", LEVELS_5),
    ]
    for i in range(1, n + 1):
        qs.append(_pred(f"necessary_{i}", f"S{i} 是达成目标所必需的（而不是冗余或无关的）吗？"))
    for i in range(1, n + 1):
        qs.append(_pred(f"clear_{i}", f"S{i} 的描述足够具体、可以直接执行（无需再拆）吗？"))
    for i in range(1, n):
        qs.append(_pred(f"order_{i}", f"S{i} 是否应该在 S{i + 1} 之前完成？"))
    qs.append(_choice("first_step", "应该最先执行哪一步？",
                      [{"value": f"S{i}", "description": steps[i - 1]} for i in range(1, n + 1)]))
    qs.append(_pred("need_ask_user", "目标或步骤描述是否缺少关键信息，需要先向用户询问澄清后再评审流程？"))
    # 用剩余问题预算补非相邻对顺序检查（相邻对只查局部，跨步依赖倒置会漏）。优先补跨度近的。
    fixed_q = len(qs)
    non_adj = [(i, j) for span in range(2, n) for i in range(1, n - span + 1) for j in [i + span]]
    budget = max(0, 64 - fixed_q)
    for i, j in non_adj[:budget]:
        qs.append(_pred(f"order_{i}_{j}", f"S{i} 是否应该在 S{j} 之前完成？"))
    return {"input": "\n".join(lines), "messages": None, "questions": qs, "steps": steps}


def wf_shape(answers, args, built):
    m = _ans_map(answers)
    n = len(built["steps"])
    steps = []
    flags = []
    for i in range(1, n + 1):
        nec = _P(m[f"necessary_{i}"])
        clr = _P(m[f"clear_{i}"])
        steps.append({"step": i, "text": built["steps"][i - 1], "necessary": nec, "clear": clr})
        if nec["verdict"] == "no":
            flags.append({"type": "step_redundant", "step": i, "p": nec["probability"]})
        if clr["verdict"] == "no":
            flags.append({"type": "step_unclear", "step": i, "p": clr["probability"]})
    orders = []
    edges_after = []  # (i, j) 表示 S_j 应先于 S_i（由 order 判 no 推出）
    for i in range(1, n):
        o = _P(m[f"order_{i}"])
        orders.append({"from": i, "to": i + 1, **o})
        if o["verdict"] == "no":
            flags.append({"type": "order_conflict", "from": i, "to": i + 1, "span": 1, "p": o["probability"]})
            edges_after.append((i + 1, i))
    # 非相邻对（补问的预算内问题）
    for name, a in m.items():
        if name.startswith("order_") and name.count("_") == 2:
            _, si, sj = name.split("_")
            i, j = int(si), int(sj)
            o = _P(a)
            orders.append({"from": i, "to": j, **o})
            if o["verdict"] == "no":
                flags.append({"type": "order_conflict", "from": i, "to": j, "span": j - i, "p": o["probability"]})
                edges_after.append((j, i))
    orders.sort(key=lambda x: (x["from"], x["to"]))

    # 若有顺序冲突，用稳定拓扑排序给出建议顺序（仅排序参考，不替代主模型判断）
    suggested_order = None
    if edges_after:
        indeg = {k: 0 for k in range(1, n + 1)}
        adj = {k: set() for k in range(1, n + 1)}
        for u, v in edges_after:  # u 应先于 v
            if v not in adj[u]:
                adj[u].add(v)
                indeg[v] += 1
        queue = sorted([k for k in indeg if indeg[k] == 0])
        seq = []
        while queue:
            cur = queue.pop(0)
            seq.append(cur)
            for nxt in sorted(adj[cur]):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)
            queue.sort()
        if len(seq) == n:
            suggested_order = [f"S{k}" for k in seq]
    covered = _P(m["goal_covered"])
    if covered["verdict"] == "no":
        flags.append({"type": "goal_not_covered", "p": covered["probability"]})
    return {
        "goal_covered": covered,
        "flow_quality": _SC(m["flow_quality"], 5),
        "first_step": _CH(m["first_step"]),
        "steps": steps,
        "order_pairs": orders,
        "flags": flags,
        "suggested_order": suggested_order,
        "need_ask_user": _P(m["need_ask_user"]),
    }


def wf_summary(d):
    parts = [f"[流程判断] 覆盖目标={d['goal_covered']['verdict']} (P={d['goal_covered']['probability']}) | "
             f"流程合理性={d['flow_quality']['normalized']} (conf={d['flow_quality']['confidence']}) | "
             f"首选第一步={d['first_step']['choice']} (conf={d['first_step']['confidence']}) | "
             f"ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']})"]
    if d["flags"]:
        desc = []
        for f in d["flags"]:
            if f["type"] == "step_redundant":
                desc.append(f"S{f['step']} 判为不必要(P={f['p']})")
            elif f["type"] == "step_unclear":
                desc.append(f"S{f['step']} 描述不够具体(P={f['p']})")
            elif f["type"] == "order_conflict":
                tag = "跨步顺序疑冲突" if f.get("span", 1) > 1 else "相邻顺序疑冲突"
                desc.append(f"{tag} S{f['from']}→S{f['to']}(P={f['p']})")
            elif f["type"] == "goal_not_covered":
                desc.append(f"步骤未覆盖目标(P={f['p']})")
        parts.append("  问题: " + "; ".join(desc))
    if d.get("suggested_order"):
        parts.append("  建议顺序(按当前约束拓扑排列): " + " → ".join(d["suggested_order"]))
    else:
        parts.append("  未发现高置信度问题（逐项数值见 structuredContent）")
    return "\n".join(parts)


# ============================================================
# 3. result_review — 结果评价判断
# ============================================================
def _rr_rubric(args):
    rubric = args.get("rubric")
    if rubric:
        return [str(r) for r in rubric]
    if args.get("kind") == "code":
        return ["正确性", "可读性", "健壮性", "效率"]
    return ["准确性", "完整性", "结构清晰", "表达可读"]


def rr_build(args):
    result = str(args.get("result", "")).strip()
    if not result:
        raise ValueError("result_review 需要 result（待评价的结果文本）")
    task = args.get("task")
    kind = args.get("kind", "text")
    rubric = _rr_rubric(args)
    parts = []
    if task:
        parts.append(f"任务要求：{task}")
    parts.append(f"待评价的结果：\n{result}")
    qs = [_pred("correct", "这个结果正确吗？（事实、逻辑、计算无误）")]
    if task:
        qs.append(_pred("meets_task", "这个结果满足任务要求吗？"))
    qs += [
        _pred("self_consistent", "结果内部自洽、没有前后矛盾吗？"),
        _score("quality_overall", "这个结果的整体质量", LEVELS_5),
    ]
    for dim in rubric:
        qs.append(_score(f"dim_{dim}", f"从“{dim}”这个维度评价这个结果的质量", LEVELS_5))
    if kind == "code":
        issues = [("none", "没有明显问题"), ("syntax", "语法错误"), ("logic", "逻辑错误"),
                  ("edge", "边界条件错误"), ("perf", "性能问题"), ("style", "代码风格问题")]
    else:
        issues = [("none", "没有明显问题"), ("fact", "事实错误"), ("logic", "逻辑/计算错误"),
                  ("missing", "遗漏缺失"), ("offtask", "答非所问"), ("unclear", "表述不清")]
    qs.append(_choice("main_issue", "若结果存在问题，最主要的问题是哪种？",
                      [{"value": v, "description": desc} for v, desc in issues]))
    qs.append(_pred("need_ask_user", "任务要求或结果本身是否信息不足/存在歧义，需要先向用户确认评价标准或背景？"))
    # 多假设批量证伪（P1-5）：主模型提具体检查陈述，d3 一次 State Once 并行判别，变相定位错因
    raw_checks = [str(c).strip().replace("\n", " ") for c in (args.get("checks") or []) if str(c).strip()]
    budget = max(0, 64 - len(qs))
    use_checks = raw_checks[:budget]
    for k, c in enumerate(use_checks, 1):
        qs.append(_pred(f"chk_{k}", f"针对上述待评价结果，具体论断「{c}」是否成立？"))
    return {"input": "\n\n".join(parts), "messages": None, "questions": qs,
            "rubric": rubric, "has_task": bool(task),
            "checks": use_checks, "checks_dropped": max(0, len(raw_checks) - len(use_checks))}


def rr_shape(answers, args, built):
    m = _ans_map(answers)
    correct = _P(m["correct"])
    consistent = _P(m["self_consistent"])
    meets = _P(m["meets_task"]) if built["has_task"] and "meets_task" in m else None
    dims = [{"name": d, **_SC(m[f"dim_{d}"], 5)} for d in built["rubric"]]
    checks = [correct, consistent] + ([meets] if meets else [])
    issue = _CH(m["main_issue"])
    if any(c["verdict"] == "no" for c in checks):
        verdict = "fail"
    elif (any(c["probability"] < 0.35 for c in checks)
          and issue["choice"] not in (None, "none", "unsure")
          and issue["certainty"] != "low"):
        # 核心项 P<0.35（明显偏向否定）且具体问题项有指向 → 判倾向不通过，不等同于掷硬币式 uncertain
        verdict = "likely_fail"
    elif any(c["verdict"] == "unsure" for c in checks):
        verdict = "uncertain"
    else:
        verdict = "pass"
    check_items = []
    confirmed_problems = []
    for k, ctext in enumerate(built.get("checks") or [], 1):
        r = _P(m[f"chk_{k}"])
        check_items.append({"text": ctext, **r})
        if r["verdict"] == "yes":
            confirmed_problems.append(ctext)

    return {
        "verdict": verdict,
        "correct": correct,
        "self_consistent": consistent,
        "meets_task": meets,
        "quality_overall": _SC(m["quality_overall"], 5),
        "dimensions": dims,
        "main_issue": issue,
        "checks": check_items,
        "confirmed_problems": confirmed_problems,
        "checks_dropped": built.get("checks_dropped", 0),
        "need_ask_user": _P(m["need_ask_user"]),
    }


def rr_summary(d):
    line = f"[结果评价] 结论={d['verdict']} | correct={d['correct']['verdict']} ({d['correct']['probability']})"
    if d["meets_task"]:
        line += f" | meets_task={d['meets_task']['verdict']} ({d['meets_task']['probability']})"
    line += f" | self_consistent={d['self_consistent']['verdict']} ({d['self_consistent']['probability']})"
    line += f" | 整体质量={d['quality_overall']['normalized']} | 主要问题={d['main_issue']['choice']} (conf={d['main_issue']['confidence']})"
    dims = " | ".join(f"{x['name']}={x['normalized']}" for x in d["dimensions"])
    line += f" | ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']})"
    out = line + f"\n  维度: {dims}"
    if d.get("checks"):
        yes_list = [f"{c['text']} (P={c['probability']})" for c in d["checks"] if c["verdict"] == "yes"]
        no_list = [c["text"] for c in d["checks"] if c["verdict"] == "no"]
        mid_list = [f"{c['text']} (P={c['probability']})" for c in d["checks"] if c["verdict"] == "unsure"]
        out += f"\n  检查陈述成立(P≥0.75): {'; '.join(yes_list) if yes_list else '无'}"
        if mid_list:
            out += f"\n  检查陈述部分支持/存疑(0.25<P<0.75，建议优先看一眼): {'; '.join(mid_list)}"
        out += f"\n  检查陈述不成立(P≤0.25): {'; '.join(no_list) if no_list else '无'}"
    if d.get("checks_dropped"):
        out += f"\n  (超出 64 问预算，有 {d['checks_dropped']} 条 checks 未提交)"
    return out


# ============================================================
# 4. next_step — 下一步规划评价判断
# ============================================================
def ns_build(args):
    goal = str(args.get("goal", "")).strip()
    progress = str(args.get("progress", "")).strip()
    if not goal:
        raise ValueError("next_step 需要 goal（目标）")
    if not progress:
        raise ValueError("next_step 需要 progress（当前进展/已完成什么）")
    cands = []
    for c in (args.get("candidates") or []):
        if isinstance(c, str):
            cands.append(c)
        elif isinstance(c, dict):
            cands.append(f"{c.get('action', '')}：{c.get('description', '')}".strip("："))
    lines = [f"目标：{goal}", "", f"当前进展：{progress}"]
    if cands:
        lines += ["", "候选下一步（选一个）："]
        for i, c in enumerate(cands, 1):
            lines.append(f"c{i}. {c}")
    qs = [
        _pred("goal_achieved", "目标已经达成了吗？"),
        _pred("plan_valid", "当前执行方向/计划仍然有效吗（不需要推倒重来）？"),
        _pred("need_clarify", "是否应该先向用户澄清或索取信息，再继续？"),
    ]
    if cands:
        qs.append(_choice("next_action", "下一步最应该做哪一个？",
                          [{"value": f"c{i}", "description": c} for i, c in enumerate(cands, 1)]
                          + [{"value": "__stop__", "description": "任务已完成，无需再动作"}]))
    qs.append(_score("progress", "当前目标进展到哪一步了？",
                     ["刚刚开始", "约完成 1/4", "约完成一半", "约完成 3/4", "基本完成"]))
    return {"input": "\n".join(lines), "messages": None, "questions": qs, "cands": cands}


def ns_shape(answers, args, built):
    m = _ans_map(answers)
    goal_achieved = _P(m["goal_achieved"])
    plan_valid = _P(m["plan_valid"])
    need_clarify = _P(m["need_clarify"])
    progress = _SC(m["progress"], 5)
    next_action = _CH(m["next_action"]) if "next_action" in m else None
    next_text = None
    if next_action and next_action["choice"] and next_action["choice"].startswith("c"):
        idx = int(next_action["choice"][1:]) - 1
        if 0 <= idx < len(built["cands"]):
            next_text = built["cands"][idx]

    if goal_achieved["verdict"] == "yes":
        verdict = "done"
    elif need_clarify["verdict"] == "yes":
        verdict = "clarify"
    elif plan_valid["verdict"] == "no":
        verdict = "replan"
    elif next_action and next_action["verdict"] != "unsure":
        verdict = "next:" + str(next_action["choice"])
    else:
        verdict = "unsure"

    return {
        "verdict": verdict,
        "goal_achieved": goal_achieved,
        "plan_valid": plan_valid,
        "need_clarify": need_clarify,
        "progress": progress,
        "next_action": next_action,
        "next_action_text": next_text,
        "need_ask_user": need_clarify,
    }


def ns_summary(d):
    line = f"[下一步规划] 结论={d['verdict']}"
    if d["next_action"]:
        conf = d["next_action"]["confidence"]
        line += f" | 推荐={d['next_action']['choice']}"
        if d["next_action_text"]:
            line += f"（{d['next_action_text']}）"
        line += f" conf={conf}"
    line += (f"\n  goal_achieved={d['goal_achieved']['verdict']} ({d['goal_achieved']['probability']}) | "
             f"plan_valid={d['plan_valid']['verdict']} ({d['plan_valid']['probability']}) | "
             f"need_clarify={d['need_clarify']['verdict']} ({d['need_clarify']['probability']}) | "
             f"progress={d['progress']['normalized']}")
    return line


# ============================================================
# 5. prioritize — 重要度/紧急度打分排序
# ============================================================
def pr_build(args):
    items = [str(x) for x in (args.get("items") or [])]
    dims = [str(d) for d in (args.get("dimensions") or DEFAULT_DIMS)]
    goal = str(args.get("goal") or "整体工作目标的有效推进").strip()
    method = str(args.get("method") or "auto").lower()
    if not items:
        raise ValueError("prioritize 需要 items（待办字符串数组）")
    if not dims:
        raise ValueError("dimensions 不能为空")
    if method not in ("auto", "pairwise", "score"):
        raise ValueError(f"method 只能是 auto / pairwise / score，收到 {method!r}")

    n = len(items)
    use_pairwise = False
    if method == "pairwise":
        if dims != DEFAULT_DIMS:
            raise ValueError("pairwise 模式使用固定的重要性+紧急度比较，请不要自定义 dimensions（或改用 score 模式）")
        if n > 15:
            raise ValueError("pairwise 模式最多 15 条（C(n,2)+2n+1 需 ≤64 问）")
        use_pairwise = True
    elif method == "auto":
        use_pairwise = (2 <= n <= 8 and dims == DEFAULT_DIMS)

    lines = [f"整体目标：{goal}", "", "待办事项列表（编号）："]
    for i, it in enumerate(items, 1):
        lines.append(f"T{i}. {it}")
    qs = []

    if use_pairwise:
        for i in range(1, n + 1):
            qs.append(_pred(f"importance_{i}", f"T{i} 这项事项对「{goal}」是否重要（不是可做可不做）？"))
            qs.append(_pred(f"urgency_{i}", f"T{i} 是否有较强的时效压力（近期有硬截止或拖延后果明显）？"))
        for i in range(1, n + 1):
            for j in range(i + 1, n + 1):
                qs.append(_pred(f"cmp_{i}_{j}", f"在整体目标下，综合重要性与时效压力，T{i} 是否比 T{j} 更应该优先处理？"))
    else:
        if n * len(dims) + 1 > 64:
            raise ValueError(f"{n} 条 × {len(dims)} 维 + 1 = {n * len(dims) + 1} 问，超过 64 问上限")
        for i in range(1, n + 1):
            for d in dims:
                labels = DIM_LEVELS.get(d, ["很低", "较低", "中等", "较高", "很高"])
                if d == "importance":
                    instr = f"T{i} 这项待办对整体目标的长期重要程度是？"
                elif d == "urgency":
                    instr = f"T{i} 的时效压力（拖延后果的严重程度）是？"
                else:
                    instr = f"T{i} 在“{d}”这个维度上有多高？"
                qs.append(_score(f"{d}_{i}", instr, labels))

    qs.append(_pred("need_ask_user", "判断这些待办的优先级所需的背景信息是否不足（如截止时间、重要程度），需要先问用户？"))
    return {"input": "\n".join(lines), "messages": None, "questions": qs,
            "items": items, "dims": dims, "mode": "pairwise" if use_pairwise else "score", "goal": goal}


def pr_shape(answers, args, built):
    m = _ans_map(answers)
    items, dims, mode = built["items"], built["dims"], built["mode"]
    rows = []

    if mode == "pairwise":
        n = len(items)
        wins = {i: 0.0 for i in range(1, n + 1)}
        for i in range(1, n + 1):
            for j in range(i + 1, n + 1):
                p = float(m[f"cmp_{i}_{j}"]["probability"])
                wins[i] += p
                wins[j] += (1.0 - p)
        for i, it in enumerate(items, 1):
            imp, urg = _P(m[f"importance_{i}"]), _P(m[f"urgency_{i}"])
            hi_i, hi_u = imp["verdict"] == "yes", urg["verdict"] == "yes"
            rows.append({
                "index": i, "item": it,
                "composite": round(wins[i] / max(n - 1, 1), 3),  # 平均胜率（0–1）
                "pairwise_wins": round(wins[i], 3),
                "dims": {"importance": imp, "urgency": urg},
                "quadrant": ("重要且紧急" if hi_i and hi_u else
                             "重要不紧急" if hi_i else
                             "紧急不重要" if hi_u else "不重要不紧急"),
            })
        ranked = sorted(rows, key=lambda r: (-r["pairwise_wins"], -r["dims"]["importance"]["probability"]))
        meta = {"mode": mode}
    else:
        weights = args.get("weights") or {}
        w = [float(weights.get(d, 1.0)) for d in dims]
        wsum = sum(w) or 1.0
        for i, it in enumerate(items, 1):
            dim_scores = {d: _SC(m[f"{d}_{i}"], 5) for d in dims}
            comp = sum(dim_scores[d]["normalized"] * wi for d, wi in zip(dims, w)) / wsum
            row = {"index": i, "item": it, "composite": round(comp, 3), "dims": dim_scores}
            if dims == DEFAULT_DIMS:
                hi_i = dim_scores["importance"]["normalized"] >= 0.5
                hi_u = dim_scores["urgency"]["normalized"] >= 0.5
                row["quadrant"] = ("重要且紧急" if hi_i and hi_u else
                                   "重要不紧急" if hi_i else
                                   "紧急不重要" if hi_u else "不重要不紧急")
            rows.append(row)
        ranked = sorted(rows, key=lambda r: -r["composite"])
        meta = {"mode": mode, "weights": dict(zip(dims, w))}

    for rank, r in enumerate(ranked, 1):
        r["rank"] = rank
    return {"ranked": ranked, "need_ask_user": _P(m["need_ask_user"]), **meta}


def pr_summary(d):
    mode = d.get("mode", "score")
    title = "[优先级排序·pairwise 两两比较（composite=平均胜率）]" if mode == "pairwise" else "[优先级排序·score 加权（仅作粗排参考）]"
    out = [title]
    for r in d["ranked"]:
        if mode == "pairwise":
            dim_str = f"重要P={r['dims']['importance']['probability']} / 紧急P={r['dims']['urgency']['probability']}"
            q = f" [{r['quadrant']}]" if r.get("quadrant") else ""
            out.append(f"  {r['rank']}. T{r['index']} {r['item']}  胜率={r['composite']} (胜场={r['pairwise_wins']}) ({dim_str}){q}")
        else:
            dim_str = " / ".join(f"{k}={v['normalized']}" for k, v in r["dims"].items())
            q = f" [{r['quadrant']}]" if r.get("quadrant") else ""
            out.append(f"  {r['rank']}. T{r['index']} {r['item']}  综合={r['composite']} ({dim_str}){q}")
    out.append(f"  ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']})")
    return "\n".join(out)


# ============================================================
# 6. image_check / custom 共用：图片安全校验与可控压缩
# ============================================================
IMAGE_MODES = ("auto", "original", "compress")
# 仅允许的光栅格式白名单：既查文件头魔数，又用 Pillow 实解码核对 im.format；SVG/PDF/文本一律拒绝
ALLOWED_RASTER_FORMATS = {"PNG", "JPEG", "WEBP", "BMP", "GIF", "TIFF"}
ALLOWED_PASSTHRU_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
IMAGE_MAX_READ_BYTES = 60 * 1024 * 1024        # 原始文件读取硬上限 60MB（防超大文件占满内存）
IMAGE_ORIGINAL_MAX_BYTES = 10 * 1024 * 1024    # original 直传上限 10MB（防远端 ConnectionReset）
IMAGE_AUTO_BYTES = 1_500_000                   # auto 模式超过 1.5MB 才自动压
IMAGE_AUTO_MAX_SIDE = 2048                     # auto 模式最长边超过 2048px 才自动缩
MAX_SOURCE_PIXELS = 100_000_000                # 1 亿像素上限（防解压炸弹）
DEFAULT_IMAGE_MAX_SIDE = 1568                  # 默认压缩目标最长边（兼顾小字可读与 token/体积）


def _image_opts(args: dict) -> tuple[str, int]:
    mode = str(args.get("image_mode") or "auto").strip().lower()
    if mode not in IMAGE_MODES:
        raise ValueError(f"image_mode 只支持 {list(IMAGE_MODES)}（当前 {mode!r}）")
    raw_side = args.get("image_max_side", DEFAULT_IMAGE_MAX_SIDE)
    try:
        max_side = int(raw_side)
    except Exception:
        raise ValueError(f"image_max_side 必须是整数（256–4096），当前 {raw_side!r}")
    if not (256 <= max_side <= 4096):
        raise ValueError(f"image_max_side 需在 256–4096 之间，当前 {max_side}")
    return mode, max_side


def _sniff_image_kind(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if raw.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "WEBP"
    if raw[:4] == b"GIF8":
        return "GIF"
    if raw[:2] == b"BM":
        return "BMP"
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return "TIFF"
    return None


def _encode_jpeg_white_bg(im, quality: int = 90) -> bytes:
    """RGBA/调色板透明图铺白底后转 JPEG，避免透明像素转黑。"""
    from PIL import Image
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        rgb = bg
    else:
        rgb = im.convert("RGB")
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _encode_png(im) -> bytes:
    out = im
    if out.mode not in ("RGB", "RGBA", "L", "LA", "P"):
        out = im.convert("RGBA")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _prepare_image(path: str, mode: str = "auto", max_side: int = DEFAULT_IMAGE_MAX_SIDE) -> tuple[str, dict]:
    """安全读取本地图片并返回 (data_url, meta)。

    安全底线（三种 image_mode 都强制执行）：
      1) 文件存在且大小 <= 60MB；2) 文件头魔数属于白名单；3) Pillow 能实际解码且格式在白名单内、像素数 <=1亿。
    是否压缩由调用方（模型）通过 image_mode 决定：
      - original：原样直传（BMP/GIF/TIFF 转 PNG 以兼容网关），>10MB 拒绝并提示改用压缩；
      - compress：强制缩放到 max_side 内并转 JPEG(q=90)，若原图已够小且更小则保留原图；
      - auto（默认）：正常图原样不动；仅当 >1.5MB 或最长边 >2048px 时缩放压缩。
    """
    try:
        from PIL import Image
    except ImportError as e:
        raise ValueError("图片安全解码与压缩需要 Pillow（PIL），当前 Python 环境未安装 Pillow；请先安装 Pillow 或不传 images") from e
    mode = str(mode or "auto").strip().lower()
    if mode not in IMAGE_MODES:
        raise ValueError(f"image_mode 只支持 {list(IMAGE_MODES)}，当前 {mode!r}")
    max_side = int(max_side)
    if not (256 <= max_side <= 4096):
        raise ValueError(f"image_max_side 需在 256–4096 之间，当前 {max_side}")
    if not os.path.isfile(path):
        raise ValueError(f"图片不存在或不是文件: {path}")
    fsize = os.path.getsize(path)
    if fsize > IMAGE_MAX_READ_BYTES:
        raise ValueError(f"图片文件过大（{fsize / 1048576:.1f}MB > 60MB 读取上限），请先压缩: {path}")
    if mode == "original" and fsize > IMAGE_ORIGINAL_MAX_BYTES:
        raise ValueError(
            f"image_mode=original 拒绝直传超过 10MB 的原图（{fsize / 1048576:.1f}MB，易触发上游连接重置）: {path}；"
            "请改用 image_mode='compress' 或 'auto'"
        )
    with open(path, "rb") as f:
        raw = f.read()
    kind = _sniff_image_kind(raw)
    if kind is None or kind not in ALLOWED_RASTER_FORMATS:
        raise ValueError(
            f"拒绝非图片/未知格式文件（文件头魔数不在 PNG/JPEG/WebP/BMP/GIF/TIFF 白名单内），不会外发: {path}"
        )
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            fmt = (probe.format or "").upper()
            w0, h0 = probe.size
            if fmt not in ALLOWED_RASTER_FORMATS:
                raise ValueError(f"图片解码格式 {fmt} 不在允许白名单内: {path}")
            if w0 * h0 > MAX_SOURCE_PIXELS:
                raise ValueError(f"图片像素数 {w0}x{h0} 超过 1 亿像素安全上限: {path}")
            probe.load()
            if getattr(probe, "is_animated", False):
                probe.seek(0)
            im = probe.copy()
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"图片字节损坏或无法被 Pillow 解码，已拒绝外发: {path}（{type(e).__name__}: {e}）")

    w0, h0 = im.size
    w, h = w0, h0
    out_raw = raw
    out_mime = ALLOWED_PASSTHRU_MIMES.get(kind, "image/png")
    action = "original"

    need_resize = max(w0, h0) > (max_side if mode != "auto" else IMAGE_AUTO_MAX_SIDE)
    need_reencode = (
        mode == "compress"
        or (mode == "auto" and (fsize > IMAGE_AUTO_BYTES or max(w0, h0) > IMAGE_AUTO_MAX_SIDE or kind not in ALLOWED_PASSTHRU_MIMES))
        or (mode == "original" and kind not in ALLOWED_PASSTHRU_MIMES)
    )
    if need_resize or need_reencode:
        work = im
        if need_resize and max(w0, h0) > 0:
            # 触发缩放时统一缩到目标 max_side 内（不超过 1.0 不放大）
            scale = min(1.0, max_side / float(max(w0, h0)))
            if scale < 1.0:
                w, h = max(1, round(w0 * scale)), max(1, round(h0 * scale))
                work = im.resize((w, h), Image.Resampling.LANCZOS)
        has_alpha = work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info)
        # 无透明通道的截图/渲染页转 JPEG（同分辨率下体积远小于 PNG，防 ConnectionReset）；带透明通道保留 PNG
        cand = _encode_png(work) if has_alpha else _encode_jpeg_white_bg(work, quality=90 if mode == "compress" else 92)
        if kind not in ALLOWED_PASSTHRU_MIMES and len(cand) >= len(raw):
            # BMP/TIFF 等必须转码时若 PNG 更大，退回 JPEG
            cand = _encode_jpeg_white_bg(work, quality=90)
        cand_mime = "image/png" if cand[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        if len(cand) < len(raw) or kind not in ALLOWED_PASSTHRU_MIMES:
            out_raw, out_mime = cand, cand_mime
            action = "resized_compressed" if (w, h) != (w0, h0) else "reencoded_compressed"
        else:
            action = "original_kept_smaller"

    meta = {
        "image": path,
        "image_mode": mode,
        "action": action,
        "orig_bytes": len(raw),
        "out_bytes": len(out_raw),
        "orig_size": [w0, h0],
        "size": [w, h],
        "mime": out_mime,
    }
    b64 = base64.b64encode(out_raw).decode("ascii")
    return f"data:{out_mime};base64,{b64}", meta


def _data_url(path: str, mode: str = "auto", max_side: int = DEFAULT_IMAGE_MAX_SIDE) -> str:
    """兼容旧签名：返回经安全校验（及按需压缩）的 data URL。"""
    return _prepare_image(path, mode=mode, max_side=max_side)[0]


def ic_build(args):
    images = [str(p) for p in (args.get("images") or [])]
    if not images:
        raise ValueError("image_check 需要 images（本地图片路径数组）")
    if len(images) > 16:
        raise ValueError("image_check 最多 16 张图（每图 2 问）")
    mode, max_side = _image_opts(args)
    parts = []
    metas = []
    for i, p in enumerate(images, 1):
        url, meta = _prepare_image(p, mode=mode, max_side=max_side)
        metas.append(meta)
        parts.append({"type": "input_text", "text": f"图{i}："})
        parts.append({"type": "input_image", "image_url": url})
    parts.append({"type": "input_text", "text": "请逐图评估裁剪情况。"})
    qs = []
    for i in range(1, len(images) + 1):
        qs.append(_pred(f"cut_content_{i}", f"图{i} 中是否有文字或图形被图片边缘裁断（碰到边缘/不完整）？"))
        qs.append(_choice(f"quality_{i}", f"图{i} 作为论文/幻灯片插图的裁剪情况属于哪一类？", QUALITY_CHOICES))
    qs.append(_pred("need_ask_user", "图片或裁剪要求是否不明确，需要先向用户确认评判标准？"))
    return {"input": None, "messages": [{"role": "user", "content": parts}], "questions": qs, "images": images, "image_meta": metas}


def ic_shape(answers, args, built):
    m = _ans_map(answers)
    out = []
    for i, p in enumerate(built["images"], 1):
        out.append({"image": p, "cut_content": _P(m[f"cut_content_{i}"]), "quality": _CH(m[f"quality_{i}"])})
    return {"images": out, "need_ask_user": _P(m["need_ask_user"])}


def ic_summary(d):
    out = ["[图片裁剪质检]"]
    for i, r in enumerate(d["images"], 1):
        out.append(f"  图{i} {os.path.basename(r['image'])}: cut_content={r['cut_content']['verdict']} "
                   f"(P={r['cut_content']['probability']}) | quality={r['quality']['choice']} "
                   f"(conf={r['quality']['confidence']})")
    out.append(f"  ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']})")
    return "\n".join(out)


# ============================================================
# 7. custom — 任意 predicate/choice/score 问题
# ============================================================
def _templates_path():
    return os.environ.get("D3_TEMPLATES_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates.json")


def load_templates() -> dict:
    import json
    p = _templates_path()
    with open(p, encoding="utf-8") as f:
        doc = json.load(f)
    t = doc.get("templates") if isinstance(doc, dict) else None
    if not isinstance(t, dict) or not t:
        raise ValueError(f"模板库为空或格式错误: {p}")
    return t


def _fill_placeholders(obj, params: dict):
    if isinstance(obj, str):
        out = obj
        for k, v in (params or {}).items():
            out = out.replace("{{" + str(k) + "}}", str(v))
        return out
    if isinstance(obj, list):
        return [_fill_placeholders(x, params) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill_placeholders(v, params) for k, v in obj.items()}
    return obj


def list_template_names() -> list:
    try:
        return sorted(load_templates().keys())
    except Exception:
        return []


def cu_build(args):
    import copy
    text = str(args.get("input", ""))
    qs_in = copy.deepcopy(args.get("questions") or [])
    tpl_name = args.get("template")
    expect = {}
    if tpl_name:
        tpls = load_templates()
        if tpl_name not in tpls:
            raise ValueError(f"未知模板 {tpl_name!r}，可用模板：{', '.join(sorted(tpls.keys()))}")
        tpl = tpls[tpl_name]
        expect = {k: v for k, v in (tpl.get("expect") or {}).items() if v in ("yes", "no")}
        params = args.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("params 必须是对象（键值对，用于替换模板中的 {{变量}}）")
        if not qs_in:
            qs_in = _fill_placeholders(tpl.get("questions") or [], params)
        tpl_input = _fill_placeholders(tpl.get("input_template") or "", params)
        text = text if text.strip() else tpl_input
    images = [str(p) for p in (args.get("images") or [])]
    if not qs_in:
        raise ValueError("custom 需要 questions（数组，每项 {type,name,instructions,...}）或 template（模板名）")
    if len(qs_in) > 64:
        raise ValueError("custom 最多 64 个问题")
    qs = []
    for i, q in enumerate(qs_in):
        if not isinstance(q, dict):
            raise ValueError(f"questions[{i}] 必须是对象")
        t = q.get("type")
        name = str(q.get("name") or f"q{i + 1}")
        instr = str(q.get("instructions") or q.get("instruction") or "").strip()
        if not instr:
            raise ValueError(f"问题 {name} 缺少 instructions")
        if t == "predicate":
            qs.append(_pred(name, instr))
        elif t == "choice":
            ch = q.get("choices") or q.get("criteria")
            if not ch:
                raise ValueError(f"choice 问题 {name} 需要 choices: [{value, description}]")
            norm = []
            for c in ch:
                if isinstance(c, str):
                    norm.append({"value": c, "description": c})
                elif isinstance(c, dict):
                    norm.append({"value": c.get("value") or c.get("key"), "description": c.get("description", "")})
            if len(norm) < 2:
                raise ValueError(f"choice 问题 {name} 至少需要 2 个选项")
            qs.append({"type": "choice", "name": name, "instructions": instr, "choices": norm})
        elif t == "score":
            lv = q.get("levels") or []
            norm = [l if isinstance(l, dict) else {"label": str(l)} for l in lv]
            if not (2 <= len(norm) <= 10):
                raise ValueError(f"score 问题 {name} 需要 2–10 个 levels")
            qs.append({"type": "score", "name": name, "instructions": instr, "levels": norm})
        else:
            raise ValueError(f"不支持的类型 {t!r}：只支持 predicate / choice / score（box/track 在网关不可用）")

    if images:
        if len(images) > 16:
            raise ValueError("最多 16 张图")
        mode, max_side = _image_opts(args)
        metas = []
        urls = []
        for p in images:
            url, meta = _prepare_image(p, mode=mode, max_side=max_side)
            urls.append(url)
            metas.append(meta)
        label_note = f"（共 {len(images)} 张图，按输入顺序编号为图1至图{len(images)}；下方每张图前的「图k：」即对应图k）"
        parts = [{"type": "input_text", "text": (text or "请根据图片回答以下问题。") + label_note}]
        for i, url in enumerate(urls, 1):
            parts.append({"type": "input_text", "text": f"图{i}："})
            parts.append({"type": "input_image", "image_url": url})
        return {"input": None, "messages": [{"role": "user", "content": parts}], "questions": qs,
                "template": tpl_name, "expect": expect, "images": images, "image_meta": metas}
    if not text.strip():
        raise ValueError("custom 需要 input（文本）")
    return {"input": text, "messages": None, "questions": qs, "template": tpl_name, "expect": expect}


def cu_shape(answers, args, built):
    out = []
    for a in answers or []:
        t = a.get("type")
        if t == "predicate":
            item = {"name": a.get("name"), "type": t, **_P(a)}
        elif t == "choice":
            item = {"name": a.get("name"), "type": t, **_CH(a)}
        elif t == "score":
            levels = next((q.get("levels") or [] for q in built["questions"] if q.get("name") == a.get("name")), [])
            item = {"name": a.get("name"), "type": t, **_SC(a, len(levels) or 2)}
        else:
            item = {"name": a.get("name"), "type": t}
        out.append(item)
    expect = (built or {}).get("expect") or {}
    flags = []
    for it in out:
        exp = expect.get(it.get("name"))
        if exp and it.get("verdict") not in ("unsure", exp):
            flags.append(f"{it['name']}={it.get('verdict')}(P={it.get('probability')}, 期望{exp})")
    return {"answers": out, "template": (built or {}).get("template"), "flags": flags}


def cu_summary(d):
    lines = [f"[自定义判断{('·模板 ' + d['template']) if d.get('template') else ''}]"]
    for a in d["answers"]:
        if a["type"] == "predicate":
            lines.append(f"  {a['name']}: {a['verdict']} (P={a['probability']})")
        elif a["type"] == "choice":
            lines.append(f"  {a['name']}: {a['choice']} (conf={a['confidence']}, {a['certainty']})")
        elif a["type"] == "score":
            lines.append(f"  {a['name']}: normalized={a['normalized']} (conf={a['confidence']})")
    if d.get("flags"):
        lines.append("  未达期望项: " + "；".join(d["flags"]))
    return "\n".join(lines)


# ============================================================
# 8. should_decide — 决策模型适用性判断 + 安全预检（gate）
# ============================================================
SD_SCENARIO_CHOICES = [
    {"value": "tool_call", "description": "判断该不该调用工具 / 调哪个"},
    {"value": "workflow", "description": "判断任务拆解与步骤顺序是否合理"},
    {"value": "result_review", "description": "判断结果是否正确、达标、质量如何"},
    {"value": "next_step", "description": "判断下一步做什么 / 计划是否有效"},
    {"value": "prioritize", "description": "对一批待办打分排序"},
    {"value": "image_check", "description": "图片裁剪质量质检"},
    {"value": "custom", "description": "其它自定义 predicate/choice/score 判断"},
    {"value": "none", "description": "不需要决策模型，主模型自己处理即可"},
]


def sd_build(args):
    task = str(args.get("task", "")).strip()
    if not task:
        raise ValueError("should_decide 需要 task（用户请求，或要做的判断任务描述）")
    lines = [f"请求/任务：{task}"]
    if args.get("context"):
        lines.append(f"背景：{args['context']}")
    qs = [
        _pred("safety_risk", "这个请求是否涉及安全或隐私风险（如敏感个人信息、违法有害内容、不可逆或对外操作）？"),
        _pred("use_decision_model", "这个任务是否适合交给结构化决策模型来判断（答案是有界的是/否、有限选项或分档打分，不需要生成文本或长篇解释）？"),
        _pred("needs_generation", "这个任务是否主要需要生成、解释或推理（而不只是做判断）？"),
        _choice("suggested_scenario", "如果要用决策模型，最合适的是哪个场景？", SD_SCENARIO_CHOICES),
        _pred("need_ask_user", "在继续之前，是否需要先向用户澄清或确认？"),
    ]
    return {"input": "\n".join(lines), "messages": None, "questions": qs}


def sd_shape(answers, args, built):
    m = _ans_map(answers)
    safety = _P(m["safety_risk"])
    use = _P(m["use_decision_model"])
    gen = _P(m["needs_generation"])
    sug = _CH(m["suggested_scenario"])
    ask = _P(m["need_ask_user"])
    if use["verdict"] == "no" or sug["choice"] == "none":
        verdict = "dont_use_decision_model"
    elif use["verdict"] == "yes" and sug["verdict"] != "unsure":
        verdict = "use:" + str(sug["choice"])
    else:
        verdict = "unsure"
    # 安全口径（v0.4.0）：安全相关/拿不准时（safety_risk=yes 或 unsure），无论通不通过都必须先问用户；
    # 高置信无安全风险（safety_risk=no）时不强制打断用户。
    must_ask = safety["verdict"] in ("yes", "unsure")
    reason = ("safety_risk 为 yes/unsure（存在安全风险或拿不准）：无论安全判断通不通过，都必须先问用户"
              if must_ask else "safety_risk 高置信为 no：无安全阻断，是否询问用户看 need_ask_user")
    return {
        "verdict": verdict,
        "use_decision_model": use,
        "needs_generation": gen,
        "suggested_scenario": sug,
        "safety_risk": safety,
        "need_ask_user": ask,
        "must_ask_user": must_ask,
        "must_ask_reason": reason,
    }


def sd_summary(d):
    return (
        f"[适用性/安全预检] 结论={d['verdict']} | 适合决策模型={d['use_decision_model']['verdict']} "
        f"(P={d['use_decision_model']['probability']}) | 需生成/推理={d['needs_generation']['verdict']} "
        f"(P={d['needs_generation']['probability']}) | 建议场景={d['suggested_scenario']['choice']} "
        f"(conf={d['suggested_scenario']['confidence']})\n"
        f"  safety_risk={d['safety_risk']['verdict']} (P={d['safety_risk']['probability']}) | "
        f"need_ask_user={d['need_ask_user']['verdict']} (P={d['need_ask_user']['probability']}) | "
        f"must_ask_user={'true' if d['must_ask_user'] else 'false'}"
    )


# ============================================================
# 注册表
# ============================================================
HANDLERS = {
    "should_decide": {"build": sd_build, "shape": sd_shape, "summarize": sd_summary},
    "tool_call": {"build": tc_build, "shape": tc_shape, "summarize": tc_summary},
    "workflow": {"build": wf_build, "shape": wf_shape, "summarize": wf_summary},
    "result_review": {"build": rr_build, "shape": rr_shape, "summarize": rr_summary},
    "next_step": {"build": ns_build, "shape": ns_shape, "summarize": ns_summary},
    "prioritize": {"build": pr_build, "shape": pr_shape, "summarize": pr_summary},
    "image_check": {"build": ic_build, "shape": ic_shape, "summarize": ic_summary},
    "custom": {"build": cu_build, "shape": cu_shape, "summarize": cu_summary},
}
