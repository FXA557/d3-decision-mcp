# -*- coding: utf-8 -*-
"""d3_hook.py — WorkBuddy Hooks：让 d3-decision 在该触发时真的被触发。

支持事件（通过 stdin JSON 的 hook_event_name 分发）：
  1) UserPromptSubmit：默认「无条件触发」——每条真实用户消息都注入 additionalContext，
     要求模型自主发起 d3_decide（不等用户点名），重点覆盖工具调用判断 tool_call 与
     结果判断复核 result_review；正则命中场景作为附加建议一并给出。
     内部续跑（is_internal_continuation=True）跳过，避免 Stop 续跑重复叠加。
     设 D3_HOOK_ALWAYS=0 可退回旧的「仅本地正则命中才注入」模式。不调 API，耗时 <10ms。
  2) Stop：检查本轮 transcript——若模型在回复中明确表达了要用 d3/决策模型判断
     （或写出 d3_decide(...) 调用），但本轮实际没有发起 d3_decide 工具调用，
     则以退出码 2 + stderr 反馈给模型，要求它补调（或明确说明为何不调用）。
     防死循环：① stop_hook_active=True 直接放行；② 同一用户轮次最多拦截 1 次；
              ③ 所有异常一律静默放行（fail-open），绝不卡死会话。

环境变量开关：
  D3_HOOK_DISABLE=1        完全停用（立即退出 0）
  D3_HOOK_ALWAYS=0         UserPromptSubmit 退回正则匹配模式（默认 1=无条件注入）
  D3_HOOK_MODE=remind      Stop 只记日志不拦截（默认 enforce）
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import audit  # noqa: E402

# (rule_id, scenario, 正则, 给主模型的参数提示)
TRIGGER_RULES = [
    ("prioritize", "prioritize",
     r"(帮我|给我)?.{0,6}(排个序|排一下序|排优先级|优先级排序|重要程度排序|按重要.{0,4}排|哪个更优先|先做哪个)|\b(prioritize)\b",
     'scenario="prioritize", items=[...]（≤8 条且默认维度时自动走两两比较 pairwise，区分度优于打分）'),
    ("workflow", "workflow",
     r"(步骤|流程|顺序).{0,8}(合理吗|合不合理|对不对|有没有问题|顺不顺|要调整)|拆解.{0,4}(任务|步骤)|这个(计划|流程).{0,6}(合理|靠谱|行不行)",
     'scenario="workflow", goal="...", steps=[...]（自动补查跨步顺序并给 suggested_order）'),
    ("result_review", "result_review",
     r"(结果|答案|结论|计算|代码).{0,5}(对不对|准不准|有没有错|靠不靠谱|有没有问题)|帮我(检查|复核|核对|审查|验证).{0,14}(结果|结论|答案|代码|推导|计算|数据)|有没有算错",
     'scenario="result_review", result="...", task="...", checks=["把参照值写进陈述句的待核查论断", ...]'),
    ("next_step", "next_step",
     r"下一步(该|怎么|做|走)|接下来(该|怎么|做什么|怎么办)|还要不要继续(做|跑|改)|卡住了.{0,8}怎么办",
     'scenario="next_step", goal="...", progress="当前已完成与卡点的具体描述", candidates=[...]'),
    ("tool_call", "tool_call",
     r"(该不该|要不要|是否需要)(调用|用|使用).{0,10}工具|该(用|调)哪个工具",
     'scenario="tool_call", task="...", tools=[...], progress="当前进展与已尝试动作"'),
    ("should_decide", "should_decide",
     r"该不该问(用户|你|我)|要不要问(用户|他|她)|要不要先问清楚|该不该交给(决策模型|d3)|适合用决策模型吗",
     'scenario="should_decide", task="..."（含安全预检；safety_risk=yes/unsure 时 must_ask_user=true）'),
    ("image_check", "image_check",
     r"图.{0,4}(裁|切).{0,6}(对不对|行不行|有没有问题|合适吗|完整吗)|裁剪.{0,4}(问题|质检|检查一下)|重裁",
     'scenario="image_check", images=["本地图片路径"]（判切没切到内容/留白是否过多，不给裁剪坐标）'),
]

INTENT_PATTERNS = [
    re.compile(r"d3_decide\s*\(", re.I),
    re.compile(r"(?:调用|用|让|请|交给|问一下|问问)\s*`?d3(?:[_-]decide)?`?\s*(?:来|去|帮忙)?\s*(?:判|评|审|查|验|看|确认|排|检查|复核)", re.I),
    re.compile(r"(?:交给|让|请)\s*决策模型\s*(?:来|去)?\s*(?:判|评|审|查|确认|排序)"),
]

# 先把否定表达抹掉再匹配意向，避免「这次不用 d3 判」被误判为承诺
NEGATION_PATTERN = re.compile(
    r"(?:未|没|没有|不|无需|不用|不必|别)(?:再|去)?\s*(?:调用|用|使用|交给)\s*`?(?:d3(?:[_-]decide)?|决策模型)`?",
    re.I,
)

GUARD_DIR_NAME = "stop_guard"


def _guard_path(session_id: str) -> str:
    h = hashlib.sha256((session_id or "unknown").encode("utf-8")).hexdigest()[:16]
    return os.path.join(audit.log_dir(), GUARD_DIR_NAME, h + ".json")


def _guard_check_and_bump(session_id: str, turn_key: str) -> bool:
    """返回 True 表示允许拦截（本用户轮次第 1 次）；False 表示已拦过，放行。"""
    try:
        p = _guard_path(session_id)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        state = {}
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                state = json.load(f)
        count = int(state.get("count") or 0) if state.get("turn_key") == turn_key else 0
        if count >= 1:
            return False
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"turn_key": turn_key, "count": count + 1}, f)
        return True
    except Exception:
        # 状态文件读写失败时退化为依赖 stop_hook_active，允许本次拦截
        return True


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("input_text", "output_text", "text"):
                parts.append(str(p.get("text") or ""))
    return "\n".join(parts)


_FENCED_CODE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_CJK_CORNER_QUOTE = re.compile(r"「[^」\n]*」")
_CJK_CURLY_QUOTE = re.compile(r"“[^”\n]*”")


def strip_quoted_code(text: str) -> str:
    """剥离围栏代码块、行内代码与成对中文引号引文，避免『解释/举例』被当成调用承诺。

    覆盖「…」/“…” 是因为讲解钩子规则时常把触发例句放在引号里（实测误报：写「用 d3 判一下」被拦截）。
    只用于 Stop 意向判定，不影响 transcript 中 function_call 的检测。
    """
    t = _FENCED_CODE.sub(" ", text or "")
    t = _INLINE_CODE.sub(" ", t)
    t = _CJK_CORNER_QUOTE.sub(" ", t)
    return _CJK_CURLY_QUOTE.sub(" ", t)


def parse_turn_from_transcript(transcript_path: str):
    """读取 transcript 尾部，返回 (turn_key, 本轮 assistant 输出文本, 本轮是否调过 d3_decide)。"""
    if not transcript_path or not os.path.exists(transcript_path):
        return None, "", False
    size = os.path.getsize(transcript_path)
    with open(transcript_path, "rb") as f:
        if size > 512 * 1024:
            f.seek(-512 * 1024, os.SEEK_END)
        raw = f.read().decode("utf-8", errors="replace")
    lines = raw.splitlines()[1:] if size > 512 * 1024 else raw.splitlines()

    entries = []
    for ln in lines:
        try:
            j = json.loads(ln)
            if isinstance(j, dict):
                entries.append(j)
        except Exception:
            continue

    last_user_idx = -1
    for i, e in enumerate(entries):
        if e.get("type") == "message" and e.get("role") == "user":
            if _extract_text(e.get("content")).strip():
                last_user_idx = i
    slice_ = entries[last_user_idx + 1:] if last_user_idx >= 0 else entries

    if last_user_idx >= 0:
        u = entries[last_user_idx]
        turn_key = str(u.get("id") or u.get("timestamp") or hashlib.md5(_extract_text(u.get("content")).encode("utf-8")).hexdigest())
    else:
        turn_key = "no_user_msg"

    texts, d3_called = [], False
    for e in slice_:
        t = e.get("type")
        if t == "function_call":
            name = str(e.get("name") or "")
            if "d3_decide" in name or "d3-decision" in name:
                d3_called = True
            elif name in ("DeferExecuteTool", "ToolSearch"):
                # 延迟加载工具在 transcript 中记为包装器名，真实 MCP 工具名在 arguments.toolName 里
                raw_args = e.get("arguments")
                try:
                    args_obj = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    args_obj = {}
                inner = str(args_obj.get("toolName") or args_obj.get("tool_name") or "")
                if "d3_decide" in inner or "d3-decision" in inner:
                    d3_called = True
        elif t == "message" and e.get("role") == "assistant":
            txt = _extract_text(e.get("content")).strip()
            if txt:
                texts.append(txt)
    return turn_key, "\n".join(texts), d3_called


def on_user_prompt(payload: dict) -> dict:
    prompt = str(payload.get("prompt") or "")
    if not prompt.strip():
        return {}
    # 内部续跑（工具结果回填自动继续 / Stop 拦截后的续跑）不重复注入，避免每个 agent step 叠加
    if payload.get("is_internal_continuation"):
        return {}

    hits = []
    for rule_id, scenario, pattern, arg_hint in TRIGGER_RULES:
        if re.search(pattern, prompt, re.I):
            hits.append((rule_id, scenario, arg_hint))
        if len(hits) >= 2:
            break

    always = os.environ.get("D3_HOOK_ALWAYS", "1").strip() != "0"
    if not always:
        if not hits:
            return {}
        audit.log("hook", {"event": "UserPromptSubmit", "action": "suggest", "mode": "regex",
                           "rules": [h[0] for h in hits], "scenarios": [h[1] for h in hits]})
        lines = [f"- 若需客观概率/排序依据而非纯直觉，可调用 d3_decide({h[2]})。" for h in hits]
        ctx = ("[d3 触发提示·本地hook自动注入，非用户原话] 本次输入命中场景："
               + "、".join(h[0] for h in hits) + "。\n" + "\n".join(lines)
               + "\n注意：d3 只给概率与选项不给理由；若任务简单/纯生成写作/你正在调试 d3 本身，可直接忽略本提示。")
        return {"continue": True, "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}

    # 无条件模式：不猜用户措辞，直接把「模型自主调用 d3」作为常驻规则注入模型上下文
    audit.log("hook", {"event": "UserPromptSubmit", "action": "suggest", "mode": "always",
                       "rules": [h[0] for h in hits], "scenarios": [h[1] for h in hits]})
    ctx = (
        "[d3 常驻规则·用户 hook 无条件注入，非用户原话] 用户明确要求：遇到判断类问题由你（模型）"
        "自己主动调用 d3_decide，不需要用户点名 d3 或手动触发，也不要只停留在口头/心里判断。\n"
        "重点两类场景优先用上：\n"
        "1. 工具调用判断（tool_call）：该用哪个工具、该不该调某工具、多工具怎么组合/先后顺序拿不准时 → "
        'd3_decide(scenario="tool_call", task="当前任务", tools=[{"name":"工具名","description":"用途"},...], progress="当前进展")。\n'
        "2. 结果判断复核（result_review）：对计算结果、代码逻辑、实验/文献数字、数据一致性或结论是否可靠做判断 → "
        'd3_decide(scenario="result_review", task="原任务", result="待判结果", checks=["含参照值的具体论断句",...])。\n'
        "其它判断按需选：方案/优先级取舍 prioritize、流程合理性 workflow、下一步 next_step、"
        "是否该问用户/安全预检 should_decide、图片裁切 image_check、其它有界判断 custom。"
    )
    if hits:
        ctx += "\n本轮措辞额外命中场景建议：" + "、".join(
            f"{h[1]}（{h[2]}）" for h in hits
        )
    ctx += (
        "\n调用路径：工具列表已有 mcp__d3-decision__d3_decide 就直接调；若未加载，先 ToolSearch 查 d3_decide，"
        "再用 DeferExecuteTool(toolName=..., params=...) 发起真实调用（这两类包装调用 Stop 钩子均计为已调用）。"
        "\n可合理跳过的情况仅限：纯寒暄闲聊、纯生成/润色写作、用户明确说「不用 d3」、正在调试 d3 本身、"
        "或上游返回 UPSTREAM_FAULT（此时按协议由主模型直接判断，不改格式死循环重试）。d3 只给概率与选项，解释由你写。"
    )
    return {"continue": True, "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}


def on_stop(payload: dict) -> dict:
    if payload.get("stop_hook_active"):
        return {}
    turn_key, text, d3_called = parse_turn_from_transcript(payload.get("transcript_path") or "")
    if turn_key is None or d3_called or not text.strip():
        return {}
    cleaned = NEGATION_PATTERN.sub(" ", strip_quoted_code(text))
    matched = None
    for pat in INTENT_PATTERNS:
        m = pat.search(cleaned)
        if m:
            matched = m.group(0)
            break
    if not matched:
        return {}

    mode = os.environ.get("D3_HOOK_MODE", "enforce").strip().lower()
    session_id = str(payload.get("session_id") or "")
    audit.log("hook", {"event": "Stop", "action": "detect_intent_no_call",
                       "matched": matched[:60], "mode": mode})
    if mode == "remind":
        return {}
    if not _guard_check_and_bump(session_id, turn_key):
        return {}
    audit.log("hook", {"event": "Stop", "action": "intercept"})
    reason = (
        f"[d3 Stop-hook] 检测到你本轮提到了要用 d3/决策模型判断（命中片段：{matched[:30]!r}），但本轮 transcript 中没有实际的 d3_decide 工具调用。"
        "请二选一处理，不要再只停留在口头："
        "① 若你刚才确实打算用 d3 做判断，现在调用 d3_decide 工具（若工具列表里没有，先确认 d3-decision MCP 已启用并信任）；"
        "② 若你复核后认为不需要用 d3（例如上游故障、输入太长、或主模型直接判更可靠），请明确向用户说明『不调用 d3 的原因』，把『要用 d3』的表述改成明确结论后结束。"
    )
    return {"_exit2": True, "continue": False, "stopReason": reason}


def main() -> int:
    if os.environ.get("D3_HOOK_DISABLE", "").strip() == "1":
        print("{}")
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    ev = payload.get("hook_event_name")
    try:
        if ev == "UserPromptSubmit":
            out = on_user_prompt(payload)
        elif ev == "Stop":
            out = on_stop(payload)
        else:
            out = {}
    except Exception as e:
        audit.log("hook", {"event": str(ev), "action": "error", "error": f"{type(e).__name__}: {e}"[:200]})
        out = {}

    if out.pop("_exit2", False):
        # 同时输出 stdout JSON 与 stderr 原因，兼容 WorkBuddy/CodeBuddy 两种 Stop 解析路径
        print(json.dumps(out, ensure_ascii=False))
        sys.stderr.write(out.get("stopReason") or "")
        sys.stderr.flush()
        return 2
    print(json.dumps(out, ensure_ascii=False) if out else "{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
