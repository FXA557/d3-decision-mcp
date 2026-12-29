# -*- coding: utf-8 -*-
"""d3_client.py — 科大网关 /v1/decisions 最小客户端（Python 标准库，零依赖）

职责:
  - 组装请求 / 读 key / 校验（问题数、空输入、token 估算）
  - 429 退避重试、HTTP 错误翻译成统一 D3Error
  - 不做任何 scenario 逻辑（见 scenarios.py）
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from collections import OrderedDict

DEFAULT_URL = "https://api.llm.ustc.edu.cn/v1/decisions"
MODEL = "decision"
DEFAULT_TIMEOUT = 90
DEFAULT_TOTAL_BUDGET_SEC = 180.0   # 未显式传 timeout_budget_s 时的总墙钟截止上限（替代旧版最坏约 334s 的无限叠加）
MIN_BUDGET_SEC = 5.0
MAX_BUDGET_SEC = 600.0
MAX_QUESTIONS = 64        # 实测: 网关 pydantic 限 128, litellm 上游限 64
MAX_EST_TOKENS = 60000    # 实测: 网关 max_model_len = 65536, 不截断; 这里留 ~8% 余量

# 缓存与主动限速（进程内，减少 agent loop 重复请求、避免撞 30 req/min 限流）
CACHE_TTL = 600.0         # 秒
CACHE_MAX = 128
_RATE_WINDOW = 60.0
_RATE_LIMIT_PER_MIN = 26  # 留余量（实测 30/min 触发 429）

_CACHE = OrderedDict()    # sha256_key -> (ts, response_dict)
_REQ_TIMES = []           # 最近请求发起的 monotonic 时间戳


def _cache_key(input_text, messages, questions) -> str:
    raw = json.dumps({"input": input_text, "messages": messages, "questions": questions},
                     ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _raise_budget_timeout(detail: str):
    raise D3Error(
        "TIMEOUT_BUDGET",
        f"已达到本次调用设定的总截止时间预算（timeout_budget_s）：{detail}",
        "这不是 question 格式错误，请勿改格式重试；若确需决策模型可适度调大 timeout_budget_s 再试 1 次，或由你（主模型）直接判断",
    )


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else deadline - time.monotonic()


def _budget_sleep(seconds: float, deadline: float | None):
    if seconds <= 0:
        return
    rem = _remaining(deadline)
    if rem is not None and seconds > rem - 0.5:
        _raise_budget_timeout("重试退避等待会超出剩余预算，已提前停止")
    time.sleep(seconds)


def _throttle(deadline: float | None = None):
    now = time.monotonic()
    while _REQ_TIMES and now - _REQ_TIMES[0] >= _RATE_WINDOW:
        _REQ_TIMES.pop(0)
    if len(_REQ_TIMES) >= _RATE_LIMIT_PER_MIN:
        wait = _RATE_WINDOW - (now - _REQ_TIMES[0]) + 0.1
        if wait > 0:
            rem = _remaining(deadline)
            if rem is not None and wait > rem - 0.5:
                _raise_budget_timeout(f"客户端限速器需等待 {wait:.1f}s 才能发下一请求，超出剩余预算")
            time.sleep(min(wait, 60.0))
            now = time.monotonic()
            while _REQ_TIMES and now - _REQ_TIMES[0] >= _RATE_WINDOW:
                _REQ_TIMES.pop(0)
    _REQ_TIMES.append(time.monotonic())


class D3Error(Exception):
    """统一错误: code ∈ AUTH / RATE_LIMIT / INPUT_TOO_LONG / BAD_REQUEST / UPSTREAM"""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        return d


def _reg_env(name: str) -> str | None:
    """进程环境变量缺失时回退读 Windows 用户/系统级注册表环境变量。

    MCP 子进程可能继承早于 Machine 变量写入的父进程环境；注册表回退使
    系统级变量设置后无需反复改 mcp.json 即可生效（与 bailian_client 一致）。
    """
    if os.name != "nt":
        return None
    try:
        import winreg
        for hive, path in (
            (winreg.HKEY_CURRENT_USER, "Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            try:
                with winreg.OpenKey(hive, path) as k:
                    v, _ = winreg.QueryValueEx(k, name)
                    if isinstance(v, str) and v.strip():
                        return v.strip().strip('"').strip("'").strip()
            except OSError:
                continue
    except Exception:
        pass
    return None


def api_key() -> str:
    """从通用配置变量读取主通道 API Key：进程变量 → 当前用户注册表 → 系统注册表。"""
    key = os.environ.get("D3_API_KEY") or _reg_env("D3_API_KEY")
    if not key:
        raise D3Error(
            "AUTH",
            "未找到 API Key：主通道密钥变量 D3_API_KEY 为空（含注册表回退）",
            "在客户端 MCP 配置的该 server 条目中注入 D3_API_KEY，或设置系统环境变量",
        )
    return key


def estimate_tokens(text: str) -> int:
    """保守 token 估算。实测中文 ≈ 0.50 token/字；这里按 汉字 0.55、其它 0.30 估。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.55 + other * 0.30) + 1


def _messages_text(messages) -> str:
    out = []
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "input_text":
                    out.append(p.get("text", ""))
    return "\n".join(out)


def _extract_error_message(raw: str) -> str:
    try:
        j = json.loads(raw)
        err = j.get("error", j)
        msg = err.get("message", raw) if isinstance(err, dict) else raw
    except Exception:
        msg = raw
    return str(msg)


UPSTREAM_FAULT_HINT = (
    "这是网关/上游模型服务侧故障，与你的问题格式无关。禁止修改 questions 格式反复重试；"
    "本次直接由你（主模型）自行判断完成该任务，不要阻塞等待决策模型。"
)

# 上游服务自身故障的特征（不是用户参数错误，不能提示主模型去改 questions）
_UPSTREAM_SIGNS = (
    "api_base", "litellm", "no fallback", "proxy", "upstream", "remote connection",
    "connection refused", "connection reset", "connection error", "connect error",
    "timed out", "timeout", "internal server error", "bad gateway", "service unavailable",
    "all connection attempts failed", "name or service not known",
)


def _map_http_error(code: int, msg: str) -> D3Error:
    low = (msg or "").lower()
    msg_clean = " ".join((msg or "").split()) or f"HTTP {code}（网关返回空错误正文）"
    if code == 401:
        return D3Error("AUTH", "鉴权失败：API Key 无效或过期", "检查 D3_API_KEY 是否正确")
    if code == 404:
        # 2026-12-29 实测：/v1/decisions 后端路由下线时代理返回 404 空正文；与 questions 格式无关
        return D3Error("UPSTREAM_FAULT", f"决策接口 /v1/decisions 返回 404（后端模型路由暂不可用，非参数格式问题）: {msg_clean[:160]}", UPSTREAM_FAULT_HINT)
    if code == 429:
        return D3Error("RATE_LIMIT", "触发限流（30 请求/分钟 或 10 并发）", "稍后重试，不要并发调用；或直接由主模型自行判断")
    if "max_model_len" in low:
        return D3Error(
            "INPUT_TOO_LONG",
            "输入超过网关 max_model_len=65536 tokens（上游不截断，直接拒绝）",
            "先分段或摘要，再对每一段调用",
        )
    if "at most 64" in low:
        return D3Error("BAD_REQUEST", "单次最多 64 个问题", "拆成多次调用")
    if code >= 500 or any(s in low for s in _UPSTREAM_SIGNS):
        short = msg_clean[:200]
        return D3Error("UPSTREAM_FAULT", f"决策模型上游服务故障 (HTTP {code}): {short}", UPSTREAM_FAULT_HINT)
    # 其余 400: 视为参数格式问题
    short = msg_clean[:400]
    return D3Error(
        "BAD_REQUEST",
        short,
        "检查 questions 字段：predicate(name,instructions) / choice(+choices:[{value,description}]) / "
        "score(+levels:[{label}])，类型只支持这三种",
    )


def call(input_text=None, messages=None, questions=None, timeout: int = DEFAULT_TIMEOUT, deadline: float | None = None) -> dict:
    """POST /v1/decisions。

    input_text 与 messages 二选一；questions 为网关原始格式的数组。
    timeout：单次 socket 超时上限（秒）；deadline：time.monotonic() 绝对截止时刻，
    设置后限流等待、重试退避、每次请求超时都不得越过该总预算（模型可通过 server 的 timeout_budget_s 动态设定）。
    返回完整响应 dict（含 answers / usage）。
    """
    questions = questions or []
    if not questions:
        raise D3Error("BAD_REQUEST", "questions 不能为空", "至少给 1 个问题")
    if len(questions) > MAX_QUESTIONS:
        raise D3Error("BAD_REQUEST", f"问题数 {len(questions)} 超过上限 {MAX_QUESTIONS}", "拆成多次调用，每次 ≤64 问")

    text = input_text if input_text is not None else _messages_text(messages)
    if not (text or "").strip() and not messages:
        raise D3Error("BAD_REQUEST", "input 为空", "提供非空文本或图片")
    # 估算须同时包含 input 与 questions（instructions/choices/levels 也占 token）
    q_text = json.dumps(questions, ensure_ascii=False)
    est = estimate_tokens(text or "") + estimate_tokens(q_text)
    if est > MAX_EST_TOKENS:
        raise D3Error(
            "INPUT_TOO_LONG",
            f"输入+问题估算约 {est} tokens，超过安全上限 {MAX_EST_TOKENS}（网关硬上限 65536，不截断）",
            "先分段/摘要，或减少问题文字长度再调用",
        )

    use_cache = os.environ.get("D3_NO_CACHE", "").strip() != "1"
    ckey = _cache_key(input_text, messages, questions) if use_cache else None
    if use_cache:
        hit = _CACHE.get(ckey)
        if hit is not None:
            ts, cached_resp = hit
            if time.time() - ts < CACHE_TTL:
                _CACHE.move_to_end(ckey)
                out = copy.deepcopy(cached_resp)
                out["_cached"] = True
                return out
            _CACHE.pop(ckey, None)

    payload = {
        "model": MODEL,
        "input": input_text if input_text is not None else messages,
        "questions": questions,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = os.environ.get("D3_PRIMARY_URL", DEFAULT_URL)
    key = api_key()

    last = ""
    last_is_fault = False
    for attempt in range(3):  # 1 次 + 最多 2 次重试（仅网络/429/5xx 上游故障重试，格式错不重试）
        rem0 = _remaining(deadline)
        if rem0 is not None and rem0 <= 0.5:
            _raise_budget_timeout("进入请求前剩余时间已不足 0.5s")
        _throttle(deadline)
        rem = _remaining(deadline)
        t_req = timeout if rem is None else min(timeout, max(0.5, rem - 0.2))
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        try:
            with urllib.request.urlopen(req, timeout=t_req) as r:
                resp = json.loads(r.read().decode("utf-8"))
                if use_cache:
                    _CACHE[ckey] = (time.time(), copy.deepcopy(resp))
                    _CACHE.move_to_end(ckey)
                    while len(_CACHE) > CACHE_MAX:
                        _CACHE.popitem(last=False)
                resp["_cached"] = False
                return resp
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            msg = _extract_error_message(raw)
            err = _map_http_error(e.code, msg)
            # 网关后挂多副本，部分副本配置损坏（api_base 缺失）会随机打到 → UPSTREAM_FAULT 快速换副本重试 1 次（共 ≤2 次尝试，fail-fast）；
            # 429 退避重试；纯参数格式错（BAD_REQUEST / INPUT_TOO_LONG）0 次重试。
            if err.code in ("UPSTREAM_FAULT", "RATE_LIMIT") and attempt < 1:
                delay = 0.5
                if e.code == 429:
                    delay = 2.0
                    try:
                        ra = float(e.headers.get("Retry-After") or 0)
                        if ra > delay:
                            delay = min(ra, 15.0)
                    except Exception:
                        pass
                _budget_sleep(delay, deadline)
                last, last_is_fault = msg, True
                continue
            raise err
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = f"{type(e).__name__}: {e}"
            last_is_fault = True
            rem_now = _remaining(deadline)
            if rem_now is not None and rem_now <= 0.5:
                _raise_budget_timeout(f"网络请求超时/连接异常（{last}）且总预算已耗尽")
            if attempt < 2:
                _budget_sleep(1.5 * (attempt + 1), deadline)
                continue
            raise D3Error("UPSTREAM_FAULT", f"网络错误或超时: {last}", UPSTREAM_FAULT_HINT)
    code = "UPSTREAM_FAULT" if last_is_fault else "UPSTREAM"
    raise D3Error(code, f"请求失败: {last[:200]}", UPSTREAM_FAULT_HINT if last_is_fault else "稍后重试")
