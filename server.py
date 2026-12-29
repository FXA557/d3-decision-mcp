# -*- coding: utf-8 -*-
"""server.py — d3-decision MCP server（stdio / JSON-RPC 2.0，仅标准库，零依赖）

对外只暴露 1 个工具 d3_decide(scenario=...)，8 个 scenario 见 scenarios.py。
启动: python server.py   （由 ~/.workbuddy/mcp.json 的 mcpServers.d3-decision 拉起）
"""
from __future__ import annotations

import json
import sys
import time

import os
import secrets
import threading

import audit
import bailian_client as bl
import d3_client as d3
import scenarios as sc

TOOL_NAME = "d3_decide"
VERSION = "0.7.0"
SCENARIO_NAMES = ["should_decide", "tool_call", "workflow", "result_review", "next_step", "prioritize", "image_check", "custom"]

TOOL_DESCRIPTION = """d3-turbo 结构化决策判断（只输出概率与选项，不生成文本；解释与后续动作由你完成）。用 scenario 选判断类型：
- should_decide（预检门）：这个判断该不该由决策模型做 + 安全预检（必填 task；可选 context）。返回 use_decision_model、needs_generation、suggested_scenario、safety_risk、need_ask_user、must_ask_user（安全规则：safety_risk=yes/unsure 时恒 true——安全相关判断无论通不通过都必须先问用户；safety_risk 高置信 no 时不强制打断用户）
- tool_call：该不该调用工具 / 调哪个 / 要不要先问用户（必填 task, tools；建议给 progress、history）
- workflow：任务拆解与步骤顺序是否合理（必填 goal, steps 2–20 条；自动用满 ≤64 问预算补查跨步顺序）
- result_review：结论/答案/代码是否正确、达标、质量如何（必填 result；建议给 task、kind=text|code；强烈推荐传 checks：你列出的 3–30 条具体论断陈述句。技巧——把正确参照值/计算结果直接写进陈述句（如「1.5÷10=0.15 即 15%，结果错写成了 1.5%」），比让模型自己心算准得多；一次请求并行判别，返回各条成立与否及 confirmed_problems，解决「d3 不给理由」的错因定位）
- next_step：下一步做什么 / 计划是否仍有效 / 是否该停或澄清（必填 goal, progress；建议给 candidates）
- prioritize：一批待办按重要度/紧急度排序（必填 items；可选 goal、method=auto|pairwise|score、dimensions、weights。默认 auto：≤8 条且默认维度时自动用两两比较 pairwise——实测概率区分度远好于 score；>8 条或自定义维度用 score 加权）
- image_check：图片裁剪质检（必填 images 本地路径数组 ≤16；每图 2 问）
- custom：任意 predicate / choice / score 自定义问题，或加载外部模板库 templates.json 的领域模板（传 input+questions，或 template=模板名 + params={...}；templates.json 可直接增改模板而无需改代码）。custom 传多图时会自动插入「图k：」编号标签，题目里可直接写「图1」「图2」对应第几张

何时调用（由你模型主动发起，不需要用户点名 d3；不要只在心里想到）：① 工具调用判断（选哪个工具/该不该调某工具/工具组合顺序 → tool_call）与结果判断复核（算得对不对/结论可不可靠/代码或数据有没有错 → result_review 配 checks）优先主动用上；用户说「这三个选哪个」「排优先级/先做哪个」「步骤顺序合理吗/拆解任务」「结果/答案/代码对不对、帮我复核」「下一步做什么/还要不要继续」「该不该问用户」「图裁得有没有问题」时，对应优先用 prioritize / workflow / result_review / next_step / should_decide / image_check；② 答案空间有界（是/否、有限选项、分档）且需要概率/置信度而非文字意见；③ 同一材料 ≥3 个判断或同构对象 ≥3 条 → 合并一次调用；④ 交付重要结论/代码前的自检闸门（result_review + checks）；⑤ 涉及安全/隐私/不可逆操作 → should_decide 预检。想到要用就当场发起工具调用，不要只写「可以用 d3 判一下」然后自己略过。
何时不调用：要生成/解释/写作/改代码；图像定位框选、视频；外部事实核查（模型只看 input 里给的东西，须先把证据放进 input）；算术/多步推导（先算再判，可用 result_review 复核算完的结果）；输入估算 >6 万 tokens（先分段）；显而易见的判断。
怎么读：predicate 看 verdict（yes≥0.75 / no≤0.25 / 中间 unsure）；choice 看 confidence（≥0.70 采纳 top1，0.40–0.70 看 top2）；score 看 normalized（0–1），confidence<0.50 仅参考排序。result_review 的 verdict：pass 通过 / likely_fail 倾向不通过（先核对 main_issue 并验证修正）/ fail 明确不通过（必须改）/ uncertain 拿不准（复核关键点，非判错）。所有内置 scenario（除 custom）都带 need_ask_user；should_decide 的 must_ask_user 仅在安全相关或拿不准时为 true。
故障与降级：若返回 UPSTREAM_FAULT / RATE_LIMIT / 网络错误（上游故障、限流），不要修改 questions 格式反复重试——直接由你（主模型）自行判断完成任务，或稍后最多再试 1 次。
图片处理与超时预算（均由你模型按需选择，不需用户点名）：① 传 images 时可选 image_mode=auto|original|compress（默认 auto：正常图原样不动、>1.5MB 或 >2048px 才自动压；original：原图直传但 >10MB 拒绝；compress：强制缩到 image_max_side 内转 JPEG，默认 image_max_side=1568）。三种模式都强制图片魔数白名单与解码安全校验，非图片文件一律拒发。② 可选 timeout_budget_s（总墙钟截止时间预算，秒，5–600，默认总上限 180s）：请按本次任务量动态预估合适的值——纯文本少题建议 15–30s、常规复核 30–60s、多图或多题分批（如 pairwise 大排序/多图 custom）建议 60–120s；超时返回 TIMEOUT_BUDGET（不自动触发备用外发），可调大预算再试 1 次或由你直接判断。
阿里百炼备用通道（严格审批制）：默认只用科大接口。科大出现 UPSTREAM_FAULT / RATE_LIMIT / INPUT_TOO_LONG 时，若已配置备用通道密钥变量（D3_FALLBACK_API_KEY），本工具会返回 FALLBACK_APPROVAL_REQUIRED 和审批单 fallback_approval_id（绝不自动切换、绝不外发数据）。此时你必须向用户说明：① 科大接口当前故障原因；② 拟改发阿里云百炼 decision-model（北京地域）执行本次判断，将外发多少字文本/几张图及预估费用（费用按阿里「每题分支分别评估完整 state」真实计费机制估算并含图片 token）；③ 征求用户明确同意。只有用户在对话中明确同意后，才能把原参数原样带上，并附加 fallback_approval_id + user_consent_quote（用户同意原话）重新调用；审批单 10 分钟有效、绑定本次输入哈希、成功后立即作废（一次性），网络超时/限流/上游故障等未成功失败不会作废审批单，可在有效期内直接沿用原审批单重试（同内容最多尝试 3 次，审批单仅持久化哈希与元数据、不落盘原文，重启后仍在有效期内可用）。严禁未经用户同意自行填写或伪造同意原话。若用户主动要求直接用阿里百炼判断，传 request_aliyun=true 触发同样的审批确认。注意：阿里通道结果来自 decision-model 而非 d3-turbo，confidence 口径为阿里返回值，答案摘要会明确标注来源。
使用协议：① d3 判否定（fail / likely_fail / dont_use_decision_model / do_not_call / flags / safety_risk=yes / cut_content=yes）时必须处理（修正或说明为何不采纳），不得静默忽略；② d3 判肯定/推荐（pass / use:xxx / call:xxx / next:cN）时，只要符合任务要求、逻辑自洽即可采纳，不要过度思考可行与合理，多思考其他可行的角度并补充理由；③ d3 不生成理由（只给概率与选项），解释理由由你写，不得说成「d3 因为…」；④ 置信度是概率不是正确率，高置信可采信、unsure 要复核或问用户；最终决定权在你。"""

TOOL_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "scenario": {
            "type": "string", "enum": SCENARIO_NAMES,
            "description": "判断类型：should_decide | tool_call | workflow | result_review | next_step | prioritize | image_check | custom",
        },
        "task": {"type": "string", "description": "tool_call / should_decide 必填：当前任务或用户请求的描述"},
        "tools": {
            "type": "array",
            "description": "tool_call 必填：可用工具数组，元素为 {name, description}（或仅工具名字符串）",
            "items": {"type": "object", "properties": {"name": {"type": "string"}, "description": {"type": "string"}}, "required": ["name"]},
        },
        "progress": {"type": "string", "description": "tool_call 建议给 / next_step 必填：当前进展、已完成什么、还缺什么"},
        "context": {"type": "string", "description": "should_decide 可选：背景信息"},
        "history": {"type": "array", "items": {"type": "string"}, "description": "tool_call 可选：已调用过的工具名"},
        "steps": {"type": "array", "items": {"type": "string"}, "description": "workflow 必填：步骤列表（2–20 条）"},
        "constraints": {"type": "string", "description": "workflow 可选：约束条件"},
        "result": {"type": "string", "description": "result_review 必填：待评价的结果文本（答案/代码/文档）"},
        "kind": {"type": "string", "enum": ["text", "code"], "description": "result_review 可选：text 默认 / code"},
        "rubric": {"type": "array", "items": {"type": "string"}, "description": "result_review 可选：评价维度（默认 4 维）"},
        "checks": {
            "type": "array", "items": {"type": "string"},
            "description": "result_review 强烈推荐：具体论断陈述句数组（建议把参照值/算好的正确值写进去，如「1.5÷10=0.15=15%，结果错写成了 1.5%」）。每条独立返回 P 与 verdict（P≥0.75 成立 / ≤0.25 不成立 / 中间部分支持）；写问题假设时 confirmed_problems 即确认的错因清单",
        },
        "method": {"type": "string", "enum": ["auto", "pairwise", "score"], "description": "prioritize 可选：排序方式，默认 auto（≤8 条默认维度自动 pairwise）"},
        "goal": {"type": "string", "description": "workflow / next_step 必填（prioritize 可选，提供整体目标让排序更准）：任务目标"},
        "candidates": {"type": "array", "items": {"type": "string"}, "description": "next_step 可选：候选下一步（字符串）"},
        "items": {"type": "array", "items": {"type": "string"}, "description": "prioritize 必填：待办数组（≤30 条）"},
        "dimensions": {"type": "array", "items": {"type": "string"}, "description": "prioritize 可选：默认 [importance, urgency]"},
        "weights": {"type": "object", "description": "prioritize 可选：{维度: 权重}，默认等权"},
        "images": {"type": "array", "items": {"type": "string"}, "description": "image_check 必填 / custom 可选：本地图片路径数组（≤16；仅允许真实图片文件，魔数白名单校验）"},
        "image_mode": {
            "type": "string", "enum": ["auto", "original", "compress"],
            "description": "传 images 时可选：是否压缩由你模型决定——auto（默认，正常图原样不动，>1.5MB 或 >2048px 才缩压）/ original（原图直传，>10MB 拒传）/ compress（强制缩到 image_max_side 内并压缩）；三种模式都做魔数与安全解码校验",
        },
        "image_max_side": {
            "type": "integer", "minimum": 256, "maximum": 4096,
            "description": "传 images 时可选：压缩/缩放目标最长边像素（256–4096，默认 1568；图中小字密集时可调大到 2048 并配 image_mode=compress）",
        },
        "timeout_budget_s": {
            "type": "number", "minimum": 5, "maximum": 600,
            "description": "可选：本次调用的总墙钟截止时间预算（秒，5–600，默认上限 180）。由你按题数/图片数/文本量动态预估：少题纯文本 15–30、常规复核 30–60、多图/多题分批 60–120；截止后返回 TIMEOUT_BUDGET",
        },
        "input": {"type": "string", "description": "custom 必填（用 template 且模板自带 input_template 时可省）：文本输入"},
        "template": {"type": "string", "description": "custom 可选：templates.json 中的模板名（如 literature_screen / experiment_sanity / code_change_risk / ppt_page_review）；省略则用 questions 自定义"},
        "params": {"type": "object", "description": "custom 可选：配合 template 使用的占位参数，替换模板中的 {{变量名}}"},
        "questions": {
            "type": "array", "description": "custom 必填：[{type: predicate|choice|score, name, instructions, choices?|levels?}]",
            "items": {"type": "object", "required": ["type", "instructions"]},
        },
        "request_aliyun": {"type": "boolean", "description": "用户主动要求改用阿里云百炼备用模型判断时传 true；仍需走用户审批确认流程"},
        "fallback_approval_id": {"type": "string", "description": "FALLBACK_APPROVAL_REQUIRED 返回的一次性审批单号；获得用户同意后凭此调用阿里备用通道"},
        "user_consent_quote": {"type": "string", "description": "用户在对话中同意切换到阿里云百炼的原话（必填且非空才能通过审批校验）"},
    },
    "required": ["scenario"],
}

TOOL = {
    "name": TOOL_NAME,
    "description": TOOL_DESCRIPTION,
    "inputSchema": TOOL_INPUT_SCHEMA,
}


def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _tool_error(code, message, hint, scenario):
    fallback = ""
    if code in ("UPSTREAM_FAULT", "UPSTREAM", "RATE_LIMIT"):
        fallback = "本次决策模型不可用（服务侧问题）：禁止修改 questions 格式反复重试；请直接由你（主模型）自行判断完成，或稍后最多重试 1 次。"
    env = {"ok": False, "tool": TOOL_NAME, "scenario": scenario,
           "error": {"code": code, "message": message,
                     **({"hint": hint} if hint else {}),
                     **({"fallback": fallback} if fallback else {})}}
    text = f"[{code}] {message}" + (f"\n提示：{hint}" if hint else "")
    if fallback:
        text += f"\n退路：{fallback}"
    return {"content": [{"type": "text", "text": text}], "structuredContent": env, "isError": True}


RULES = [
    "否定必处理：d3 判否定/有问题（verdict=fail/likely_fail、dont_use_decision_model、advice=do_not_call、flags、safety_risk=yes、cut_content=yes 等）时，必须解决：执行修正，或明确说明为何不采纳，不得静默忽略。",
    "不过度纠结可行/合理：d3 判肯定/推荐（pass、use:xxx、advice=call:xxx、next:cN）时，只要结论本身符合任务要求、逻辑自洽即可采纳，不要在可行性和合理性上反复怀疑、过度思考；你的精力应放在多思考其他可行的角度（替代方案、补充视角）和补充理由上（若与明确事实或工具结果直接冲突，仍以事实为准）。",
    "理由归你：d3 不生成理由（output_tokens 恒为 0），只给概率与选项。解释与理由由你撰写，不得写成「d3 认为……因为……」；可写成「d3 判为 X（p=…）/ conf=…，我的判断是……」。",
    "信任但有边界：置信度是概率不是正确率。高置信（predicate P>=0.75、choice conf>=0.70）可当作依据采信；verdict=unsure 必须复核或问用户；最终决定权始终在你。",
]


def _flag_text(f):
    t = f.get("type")
    if t == "step_redundant":
        return f"S{f.get('step')} 不必要(P={f.get('p')})"
    if t == "step_unclear":
        return f"S{f.get('step')} 描述不够具体(P={f.get('p')})"
    if t == "order_conflict":
        tag = "跨步顺序冲突" if (f.get("span") or 1) > 1 else "相邻顺序冲突"
        return f"{tag} S{f.get('from')}→S{f.get('to')}(P={f.get('p')})"
    if t == "goal_not_covered":
        return f"步骤未覆盖目标(P={f.get('p')})"
    return str(f)


def _must_resolve(scenario, data):
    """从结果里抽出所有否定/待处理项（确定性规则，不依赖模型）。"""
    out = []
    if scenario == "should_decide":
        sr = data.get("safety_risk") or {}
        if data.get("must_ask_user"):
            out.append(f"安全规则：safety_risk={sr.get('verdict')} (P={sr.get('probability')})，安全相关判断无论通不通过都必须先问用户（先确认再继续）")
        if sr.get("verdict") == "yes":
            out.append("safety_risk=yes：按安全风险处理并向用户说明风险")
        v = str(data.get("verdict", ""))
        if v.startswith("dont_use"):
            out.append("d3 不建议使用决策模型：改由主模型直接处理或问用户")
        elif v == "unsure":
            out.append("适用性 unsure：复核 / 问用户")
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "tool_call":
        adv = data.get("advice")
        if adv == "do_not_call":
            out.append("advice=do_not_call：不要调用工具，直接处理")
        if adv == "unsure":
            out.append("advice=unsure：复核后再决定")
        if (data.get("need_confirm") or {}).get("verdict") == "yes":
            out.append("need_confirm=yes：调用前先征得用户同意")
        if (data.get("already_done") or {}).get("verdict") == "yes":
            out.append("already_done=yes：不要重复调用")
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "workflow":
        for f in data.get("flags") or []:
            out.append("流程问题：" + _flag_text(f))
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "result_review":
        v = data.get("verdict")
        mi = (data.get("main_issue") or {}).get("choice")
        if v == "fail":
            out.append(f"结论=fail（主要问题={mi}）：必须修正后再使用/交付")
        elif v == "likely_fail":
            out.append(f"结论=likely_fail（倾向不通过，主要问题={mi}）：先核对 main_issue 指出的问题并修正/验证")
        elif v == "uncertain":
            out.append("结论=uncertain（拿不准，非明确判错）：复核核心存疑点")
        cp = data.get("confirmed_problems") or []
        if cp:
            out.append(f"{len(cp)} 条检查论断被确认成立（若你写的是问题假设即为确认错因，须处理）：" + "；".join(cp[:5]))
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "next_step":
        v = str(data.get("verdict"))
        if v == "replan":
            out.append("verdict=replan：当前计划需重新规划")
        elif v == "clarify":
            out.append("verdict=clarify：先向用户澄清")
        elif v == "done":
            out.append("verdict=done：目标已达成，停止")
        elif v == "unsure":
            out.append("verdict=unsure：复核")
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "image_check":
        for im in data.get("images") or []:
            cut = (im.get("cut_content") or {}).get("verdict")
            q = (im.get("quality") or {}).get("choice")
            if cut == "yes" or (q and q != "ok"):
                name = str(im.get("image", "")).replace("\\", "/").split("/")[-1]
                out.append(f"{name}：裁剪有问题（cut={cut}, quality={q}），需重裁")
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "prioritize":
        if (data.get("need_ask_user") or {}).get("verdict") == "yes":
            out.append("need_ask_user=yes：先向用户澄清")
    elif scenario == "custom":
        if data.get("flags"):
            out.append("模板未达期望项（需复核/处理或说明不采纳理由）：" + "；".join(data["flags"]))
        for a in data.get("answers") or []:
            if a.get("name") == "need_ask_user" and a.get("verdict") == "yes":
                out.append("need_ask_user=yes：先向用户澄清")
    return out


def _audit_call(arguments, scenario, t0, result, questions_n=None, provider=None):
    try:
        env = result.get("structuredContent") or {}
        err = env.get("error") or {}
        audit.log("call", {
            "server_version": VERSION,
            "provider": provider or env.get("provider") or "ustc-d3",
            "scenario": scenario,
            "ok": bool(env.get("ok", result.get("isError") is False)),
            "error_code": err.get("code"),
            "cached": bool(env.get("cached")),
            "elapsed_ms": env.get("elapsed_ms") if env.get("elapsed_ms") is not None else int((time.time() - t0) * 1000),
            "questions_n": questions_n,
            "input_chars": sum(len(str(arguments.get(k) or "")) for k in ("task", "result", "input", "context", "progress")),
            "req_hash": audit.digest(json.dumps({k: arguments.get(k) for k in ("input", "task", "result", "template") if arguments.get(k) is not None}, ensure_ascii=False, default=str)),
            "must_resolve_n": len(((env.get("guidelines") or {}).get("must_resolve")) or []),
            "timeout_budget_s": env.get("timeout_budget_s"),
            **({"preview": audit.preview(arguments.get("input") or arguments.get("task") or "")} if audit.preview(arguments.get("input") or arguments.get("task") or "") else {}),
        })
    except Exception:
        pass


# ---------------- 阿里备用通道：服务端强制审批单（成功才消费 + 哈希落盘持久化） ----------------
# 安全不变量（不因容错放松）：
#   1) 审批单仍绑定 (scenario, 完整请求内容哈希)，参数改一个字符即拒绝；quote 仍须非空真实同意原话；
#   2) 只有阿里调用真正成功返回后才标记 consumed（不可再用）；未发出/网络失败/超时可沿用在有效期内重试；
#   3) 为防无限重发，同一审批单最多尝试 MAX_APPROVAL_ATTEMPTS 次（默认 3），且仍在 10 分钟 TTL 内；
#   4) 落盘文件（<log_dir>/aliyun_approvals.json）只写哈希/状态/时间戳，绝不写判断原文、图片或同意原话；
#   5) 进程重启后加载未过期审批单，并把上次遗留的 inflight=True 复位为可重试（防进程崩溃锁死）。
_APPROVALS: dict[str, dict] = {}
_APPROVAL_LOCK = threading.RLock()
_APPROVAL_STORE_PATH: str | None = None
APPROVAL_TTL_SEC = 600
MAX_APPROVAL_ATTEMPTS = 3


def _approval_store_file() -> str:
    return os.path.join(audit.log_dir(), "aliyun_approvals.json")


def _save_approvals_locked():
    global _APPROVAL_STORE_PATH
    path = _approval_store_file()
    _APPROVAL_STORE_PATH = path
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        now = time.time()
        payload = {k: v for k, v in _APPROVALS.items() if float(v.get("expires_at") or 0) > now}
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass  # 持久化失败不阻断内存审批流程


def _load_approvals(force: bool = False):
    global _APPROVAL_STORE_PATH
    path = _approval_store_file()
    with _APPROVAL_LOCK:
        if not force and _APPROVAL_STORE_PATH == path:
            return
        _APPROVALS.clear()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            now = time.time()
            if isinstance(data, dict):
                for aid, rec in data.items():
                    if isinstance(rec, dict) and float(rec.get("expires_at") or 0) > now:
                        rec = dict(rec)
                        rec["inflight"] = False  # 上次进程若中途退出，重启后恢复为可重试
                        _APPROVALS[str(aid)] = rec
        except Exception:
            pass
        _APPROVAL_STORE_PATH = path


def _built_fingerprint(scenario: str, built: dict) -> str:
    raw = json.dumps({
        "s": scenario,
        "i": built.get("input"),
        "m": built.get("messages"),
        "q": built.get("questions"),
    }, ensure_ascii=False, sort_keys=True)
    return audit.digest(raw)


def _cleanup_approvals():
    _load_approvals()
    now = time.time()
    with _APPROVAL_LOCK:
        expired = [k for k, v in _APPROVALS.items() if float(v.get("expires_at") or 0) < now]
        for k in expired:
            _APPROVALS.pop(k, None)
        if expired:
            _save_approvals_locked()


def _issue_approval(scenario: str, built: dict, reason: str) -> str:
    _cleanup_approvals()
    aid = "ap_" + secrets.token_hex(12)
    with _APPROVAL_LOCK:
        _APPROVALS[aid] = {
            "hash": _built_fingerprint(scenario, built),
            "scenario": scenario,
            "reason": reason,
            "expires_at": time.time() + APPROVAL_TTL_SEC,
            "attempts": 0,
            "consumed": False,
            "inflight": False,
        }
        _save_approvals_locked()
    return aid


def _validate_approval_for_attempt(aid: str, scenario: str, built: dict, quote: str) -> tuple[bool, str, str]:
    """校验审批并登记一次执行尝试；不销毁审批单。返回 (ok, error_msg, specific_hint)。"""
    _cleanup_approvals()
    with _APPROVAL_LOCK:
        rec = _APPROVALS.get(aid)
        if rec is None:
            return False, "approval_id 不存在或已过期（10 分钟有效期），请重新发起以获取新审批单", "如仍需切换阿里备用，请重新向用户说明并获得同意后发起新请求"
        if rec.get("consumed"):
            return False, "审批单已在阿里调用成功后消费作废（一次性），不可复用", "若需对新材料再次使用阿里备用，请重新走 FALLBACK_APPROVAL_REQUIRED 申请新审批单"
        if rec.get("inflight"):
            return False, "该审批单正在执行中，禁止并发重复提交同一审批单", "请等待当前调用返回；网络失败会释放执行锁供后续重试"
        if int(rec.get("attempts") or 0) >= MAX_APPROVAL_ATTEMPTS:
            return False, f"该审批单已达到最大尝试次数（{MAX_APPROVAL_ATTEMPTS} 次）", "为防止同一批准被无限重发，已达尝试上限；如确需再试须重新征得用户同意申请新审批单"
        if rec.get("scenario") != scenario or rec.get("hash") != _built_fingerprint(scenario, built):
            return False, "审批单与当前判断内容不一致（scenario 或输入参数被改动过），审批无效", "审批严格绑定原始业务参数；请恢复原参数调用，或对新内容重新申请审批"
        q = (quote or "").strip()
        if len(q) < 2 or q.lower() in ("yes", "true", "ok"):
            return False, "user_consent_quote 必须填写用户在对话中真实同意切换的原话（非空且不能只是布尔占位）", f"本次未销毁审批单、未向阿里发送任何数据；补传真实 user_consent_quote 后仍可用同一 fallback_approval_id={aid} 重试"
        rec["inflight"] = True
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        _save_approvals_locked()
    audit.log("hook", {
        "event": "aliyun_fallback_approved",
        "approval_id": aid,
        "scenario": scenario,
        "consent_quote": q[:120],
    })
    return True, "", ""


def _finish_approval_attempt(aid: str, success: bool) -> dict:
    _load_approvals()
    with _APPROVAL_LOCK:
        rec = _APPROVALS.get(aid)
        if rec is not None:
            rec["inflight"] = False
            if success:
                rec["consumed"] = True
                rec["used_at"] = time.time()
            _save_approvals_locked()
            return {
                "attempts": int(rec.get("attempts") or 0),
                "attempts_left": max(0, MAX_APPROVAL_ATTEMPTS - int(rec.get("attempts") or 0)),
                "expires_in_sec": max(0, int(float(rec.get("expires_at") or 0) - time.time())),
                "consumed": bool(rec.get("consumed")),
            }
    return {"attempts": MAX_APPROVAL_ATTEMPTS, "attempts_left": 0, "expires_in_sec": 0, "consumed": False}


def _parse_timeout_budget(arguments: dict) -> float:
    raw = arguments.get("timeout_budget_s")
    if raw is None or raw == "":
        return float(d3.DEFAULT_TOTAL_BUDGET_SEC)
    try:
        v = float(raw)
    except Exception:
        raise ValueError(f"timeout_budget_s 必须是数字（秒，{d3.MIN_BUDGET_SEC}–{d3.MAX_BUDGET_SEC}），当前 {raw!r}")
    if v != v or not (d3.MIN_BUDGET_SEC <= v <= d3.MAX_BUDGET_SEC):
        raise ValueError(f"timeout_budget_s 需在 {d3.MIN_BUDGET_SEC}–{d3.MAX_BUDGET_SEC} 秒之间，当前 {raw!r}")
    return v


def _approval_required_result(scenario: str, arguments: dict, built: dict, reason_code: str, reason_msg: str, t0: float, direct: bool = False) -> dict:
    offer = bl.preview_offer(built.get("input"), built.get("messages"), built.get("questions") or [])
    aid = _issue_approval(scenario, built, reason_code)
    offer["approval_id"] = aid
    offer["expires_in_sec"] = APPROVAL_TTL_SEC
    trigger_desc = "用户主动请求使用阿里百炼" if direct else f"科大接口不可用（{reason_code}）"
    msg = f"{trigger_desc}：已生成审批单 {aid}（绑定内容哈希、10 分钟有效、成功用一次即作废），但按规则必须先告知用户并获得批准，尚未向阿里云发送任何数据。"
    hint = (
        "请现在向用户说明三点并征求明确同意："
        f"① 原因：{reason_msg}；"
        f"② 外发范围与费用：将把上述判断材料（文本约 {offer['text_chars']} 字、图片 {offer['image_count']} 张、问题 {offer['question_count']} 个）发送至阿里云百炼 decision-model（北京地域，域名 {offer['endpoint_host']}），"
        f"图片内容可能包含未公开信息；按阿里「每题分支分别评估完整 state」计费机制估算（含图片 token），总输入约 {offer['est_input_tokens_total']} tokens"
        f"（纯文本与题目约 {offer['est_text_tokens_branch_billed']} + 图片约 {offer['est_image_tokens_branch_billed']}，拆为 {offer['bailian_http_requests']} 个 HTTP 批次），"
        f"原价合计约 ¥{offer['est_cost_cny_total']}（经验校准估算非账单承诺，官方原价 {bl.PRICE_CNY_PER_M_INPUT_TOKENS} 元/百万输入 token）。"
        "③ 同时告知用户也可以选择由你（主模型）直接自行判断、不经过任何外部备用模型。"
        "获得用户明确同意后：保持本次 scenario 及全部业务参数完全不变（一个字符都不要改），并额外传 "
        f"fallback_approval_id=「{aid}」 与 user_consent_quote=「<用户同意原话>」（实际传参时不带书名号）重新调用本工具。"
        "严禁未经用户明确同意自行调用。"
    )
    env = {
        "ok": False, "tool": TOOL_NAME, "scenario": scenario,
        "error": {
            "code": "FALLBACK_APPROVAL_REQUIRED",
            "message": msg,
            "hint": hint,
            "fallback_offer": offer,
            "fallback": "未经用户明确同意，禁止切换到阿里云百炼，也禁止向阿里发送任何判断材料。",
        },
    }
    text = f"[FALLBACK_APPROVAL_REQUIRED] {msg}" + "\n下一步指引：" + hint
    r = {"content": [{"type": "text", "text": text}], "structuredContent": env, "isError": True}
    _audit_call(arguments, scenario, t0, r, len(built.get("questions") or []), provider="aliyun-bailian(pending)")
    return r


def handle_call(arguments: dict) -> dict:
    scenario = arguments.get("scenario")
    t0 = time.time()

    if scenario not in sc.HANDLERS:
        r = _tool_error("BAD_REQUEST", f"未知 scenario: {scenario!r}",
                        "可选：" + " / ".join(SCENARIO_NAMES), str(scenario))
        _audit_call(arguments, str(scenario), t0, r)
        return r

    h = sc.HANDLERS[scenario]
    questions_n = None
    try:
        budget_s = _parse_timeout_budget(arguments)
        built = h["build"](arguments)
        questions_n = len(built.get("questions") or [])
    except ValueError as e:
        r = _tool_error("BAD_REQUEST", str(e), "检查该 scenario 的必填字段与取值范围（含 image_mode / image_max_side / timeout_budget_s）", scenario)
        _audit_call(arguments, scenario, t0, r, questions_n)
        return r

    provider = "ustc-d3"
    consent_quote = ""

    # 分支 A：凭审批单走阿里备用通道
    ap_id = str(arguments.get("fallback_approval_id") or "").strip()
    if ap_id:
        ok_ap, ap_err, ap_hint = _validate_approval_for_attempt(ap_id, scenario, built, str(arguments.get("user_consent_quote") or ""))
        if not ok_ap:
            r = _tool_error("FALLBACK_APPROVAL_INVALID", ap_err, ap_hint, scenario)
            _audit_call(arguments, scenario, t0, r, questions_n, provider="aliyun-bailian(rejected)")
            return r
        provider = "aliyun-bailian"
        consent_quote = str(arguments.get("user_consent_quote") or "").strip()
        try:
            bl_deadline = time.monotonic() + budget_s
            resp = bl.call(built.get("input"), built.get("messages"), built["questions"],
                           timeout=min(float(bl.DEFAULT_TIMEOUT), budget_s), deadline=bl_deadline)
            _finish_approval_attempt(ap_id, success=True)
        except d3.D3Error as e:
            st = _finish_approval_attempt(ap_id, success=False)
            r = _tool_error(e.code, f"[阿里云百炼备用通道] {e.message}", e.hint, scenario)
            err_d = r["structuredContent"]["error"]
            can_retry = (
                not st.get("consumed")
                and int(st.get("attempts_left") or 0) > 0
                and e.code in ("UPSTREAM_FAULT", "UPSTREAM", "RATE_LIMIT", "TIMEOUT_BUDGET")
            )
            err_d["approval_retryable"] = can_retry
            err_d["fallback_approval_id"] = ap_id
            err_d["approval_attempts_left"] = st.get("attempts_left", 0)
            err_d["approval_expires_in_sec"] = st.get("expires_in_sec", 0)
            if can_retry:
                extra = (
                    f"本次审批单 {ap_id} 未作废（网络/超时/限流类未成功失败不消耗审批）：剩余可重试 {st['attempts_left']} 次、"
                    f"有效期约 {st['expires_in_sec']} 秒。若仍判断需要阿里备用，保持原 scenario 及业务参数不变、沿用原 "
                    f"fallback_approval_id 与原 user_consent_quote 即可直接重试（无需再次询问用户批准；若是 TIMEOUT_BUDGET 可只调大 timeout_budget_s）。"
                    "也可放弃备用、由你（主模型）直接判断。"
                )
            else:
                extra = "本次未成功完成阿里调用（已达尝试上限或属参数/鉴权类问题），请勿盲目重复重试；可由你（主模型）直接判断，确需再试阿里须重新向用户说明并申请审批。"
            err_d["hint"] = (err_d.get("hint") or "") + extra
            r["content"][0]["text"] += "\n审批单处理：" + extra
            _audit_call(arguments, scenario, t0, r, questions_n, provider=provider)
            return r
        except Exception as e:  # 非 D3Error 的意外异常也必须释放 inflight 锁，且绝不把失败当成功消费审批
            _finish_approval_attempt(ap_id, success=False)
            raise

    # 分支 B：用户主动要求阿里（request_aliyun=true）但还没拿审批单
    elif arguments.get("request_aliyun"):
        return _approval_required_result(
            scenario, arguments, built, "USER_REQUESTED_ALIYUN",
            "用户主动要求使用阿里云百炼备用模型", t0, direct=True,
        )

    # 分支 C：默认只调科大；科大特定失败时才提供阿里审批单（绝不自动外发）
    else:
        try:
            ustc_deadline = time.monotonic() + budget_s
            resp = d3.call(built.get("input"), built.get("messages"), built["questions"],
                           timeout=min(float(d3.DEFAULT_TIMEOUT), budget_s), deadline=ustc_deadline)
        except d3.D3Error as e:
            if e.code in ("UPSTREAM_FAULT", "UPSTREAM", "RATE_LIMIT", "INPUT_TOO_LONG") and bl.has_api_key():
                return _approval_required_result(
                    scenario, arguments, built, e.code,
                    f"科大决策接口返回 {e.code}（{e.message[:120]}）", t0,
                )
            r = _tool_error(e.code, e.message, e.hint, scenario)
            if e.code in ("UPSTREAM_FAULT", "RATE_LIMIT") and not bl.has_api_key():
                # 补充一句：如果配置了 D3_FALLBACK_API_KEY，还可以走阿里审批备用
                env2 = r["structuredContent"]["error"]
                env2["hint"] = (env2.get("hint", "") + "（另：如配置了备用通道密钥变量 D3_FALLBACK_API_KEY，本工具还支持经你审批后切换阿里云百炼备用通道。）").strip()
                r["content"][0]["text"] = f"[{e.code}] {e.message}\n提示：{env2['hint']}"
            _audit_call(arguments, scenario, t0, r, questions_n, provider=provider)
            return r

    answers = resp.get("answers", [])
    cached = bool(resp.pop("_cached", False))
    try:
        data = h["shape"](answers, arguments, built)
        text = h["summarize"](data)
    except Exception as e:  # 响应结构异常
        r = _tool_error("UPSTREAM", f"响应解析失败: {e}", "多为上游字段变化，请检查原始返回", scenario)
        _audit_call(arguments, scenario, t0, r, questions_n)
        return r

    if provider == "aliyun-bailian":
        text = (f"[来源说明] 本次由阿里云百炼备用通道 {resp.get('model') or bl.MODEL} 执行（已获用户审批，"
                f"分 {resp.get('bailian_requests', '?')} 个批次请求，输入 tokens 合计 {((resp.get('usage') or {}).get('input_tokens', '?'))}；"
                f"非科大 d3-turbo，confidence 为阿里返回口径，阈值仅供参考）：\n") + text
    must_resolve = _must_resolve(scenario, data)
    if must_resolve:
        text += "\n[必须处理] " + "；".join(must_resolve)
    image_meta = built.get("image_meta") or []
    if image_meta:
        changed = [m for m in image_meta if m.get("action") not in ("original", "original_kept_smaller")]
        orig_mb = sum(m.get("orig_bytes", 0) for m in image_meta) / 1048576.0
        out_mb = sum(m.get("out_bytes", 0) for m in image_meta) / 1048576.0
        mode_label = image_meta[0].get("image_mode", "auto")
        if changed:
            text += (f"\n[图片预处理] image_mode={mode_label}：{len(changed)}/{len(image_meta)} 张发生缩放/压缩/转码"
                     f"（体积 {orig_mb:.2f}MB → {out_mb:.2f}MB），非原图直传；魔数与安全解码校验全部通过，明细见 image_info")
        else:
            text += (f"\n[图片预处理] image_mode={mode_label}：{len(image_meta)} 张均保持原图未压缩（{out_mb:.2f}MB）；"
                     f"魔数与安全解码校验全部通过")
    text += "\n(协议：d3 只给概率不给理由；否定必处理；肯定若符合题意且自洽就采纳，别过度纠结可行/合理，多补充其他角度与理由。)"
    # 精简返回：rules 全文已在工具描述中，这里只给本次 must_resolve，减少主模型上下文噪音
    env = {"ok": True, "tool": TOOL_NAME, "scenario": scenario, "provider": provider, "data": data, "cached": cached,
           "guidelines": {"must_resolve": must_resolve},
           "usage": resp.get("usage", {}), "elapsed_ms": int((time.time() - t0) * 1000),
           "timeout_budget_s": round(budget_s, 2)}
    if image_meta:
        env["image_info"] = image_meta
    if provider == "aliyun-bailian":
        env["fallback_info"] = {
            "backend_model": resp.get("model") or bl.MODEL,
            "bailian_requests": resp.get("bailian_requests"),
            "user_consent_quote": consent_quote,
        }
    out = {"content": [{"type": "text", "text": text}], "structuredContent": env, "isError": False}
    _audit_call(arguments, scenario, t0, out, questions_n, provider=provider)
    return out


def _handle(msg: dict):
    method = msg.get("method")
    mid = msg.get("id")
    if mid is None:  # notification（notifications/initialized 等）：不回复
        return
    try:
        if method == "initialize":
            pv = (msg.get("params") or {}).get("protocolVersion") or "2024-11-05"
            result = {"protocolVersion": pv, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "d3-decision", "version": VERSION}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            params = msg.get("params") or {}
            if params.get("name") != TOOL_NAME:
                _send({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32602, "message": f"unknown tool: {params.get('name')}"}})
                return
            result = handle_call(params.get("arguments") or {})
        else:
            _send({"jsonrpc": "2.0", "id": mid,
                   "error": {"code": -32601, "message": f"method not found: {method}"}})
            return
        _send({"jsonrpc": "2.0", "id": mid, "result": result})
    except Exception as e:  # 兜底：不让主循环挂掉
        _send({"jsonrpc": "2.0", "id": mid,
               "error": {"code": -32603, "message": f"internal error: {type(e).__name__}: {e}"}})


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        _handle(msg)


if __name__ == "__main__":
    main()
