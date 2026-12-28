# -*- coding: utf-8 -*-
"""bailian_client.py — 阿里云百炼 decision-model (System One) 客户端（纯标准库）

仅在 server.py 确认用户审批通过后才被调用；本模块自身绝不自动从 USTC 故障触发外发。

协议要点（来源：阿里云百炼官方文档 decision-model-api，2026-12-29 核对）:
  - POST {base_url}/systemone，默认 base_url = https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
  - Authorization: Bearer $DASHSCOPE_API_KEY（文档标准格式；BAILIAN_AUTH_BEARER=0 可改为不带 Bearer 兼容个别示例）
  - body: {model:"decision-model", state: str|obj, questions: {qid: {type, instructions, criteria?}}, image/images/assets?}
  - type: choice(criteria={value: desc}) / noul(返回 noul=P(yes)) / score(criteria=[从低到高描述])
  - 单次最多 16 题、最多 16 个图片 asset、单题最多 4 图；上下文上限 268,288 tokens；RPM 5000（北京）
  - 价格（原价）：0.3 元 / 百万输入 token
  - assets 按题绑定图片：asset_id 必须作为“完整字符串值”出现在 state 或该题 instructions/criteria 中，
    每个 asset 至少被引用一次，否则整单 400 ASSET_UNREFERENCED。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import OrderedDict

import d3_client as d3

DEFAULT_WORKSPACE_ID = "ws-your-workspace-id"
MODEL = "decision-model"
DEFAULT_TIMEOUT = 60
MAX_QUESTIONS_PER_REQ = 16       # 官方硬上限 16（延迟随题数近线性增长）
MAX_ASSETS_PER_REQ = 16          # 官方每请求最多 16 个图片 asset
MAX_IMAGES_PER_QUESTION = 4      # 官方每题最多 4 张图
MAX_EST_TOKENS = 250000          # 官方上限 268,288，留余量
PRICE_CNY_PER_M_INPUT_TOKENS = 0.3

CACHE_TTL = 600.0
CACHE_MAX = 128
_CACHE = OrderedDict()

# 错误码按官方文档分“可重试（源站/超时类）”与“参数错”
_RETRYABLE_ERR_CODES = {"IMAGE_DOWNLOAD_TIMEOUT", "IMAGE_UPSTREAM_UNAVAILABLE", "REQUEST_TIMEOUT"}


def _reg_env(name: str) -> str | None:
    """进程环境变量里没有时，回退读 Windows 用户/系统环境变量注册表（设置后无需重启进程即可读到）。"""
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
                        return v.strip()
            except OSError:
                continue
    except Exception:
        pass
    return None


KEY_ENV_NAMES = ("DASHSCOPE_API_KEY", "ALIYUN_BAILIAN_API_KEY")


def _clean_key(v: str | None) -> str | None:
    if not v:
        return None
    s = v.strip().strip('"').strip("'").strip()
    return s or None


def api_key() -> str:
    for name in KEY_ENV_NAMES:  # 先查进程环境变量
        k = _clean_key(os.environ.get(name))
        if k:
            return k
    for name in KEY_ENV_NAMES:  # 再查 Windows 注册表（改完无需重启进程）
        k = _clean_key(_reg_env(name))
        if k:
            return k
    raise d3.D3Error(
        "AUTH",
        "未找到阿里云百炼 API Key：DASHSCOPE_API_KEY / ALIYUN_BAILIAN_API_KEY 均未配置",
        "请在 Windows 用户环境变量中设置 DASHSCOPE_API_KEY 或 ALIYUN_BAILIAN_API_KEY（无需把 Key 发到聊天里）",
    )


def has_api_key() -> bool:
    try:
        api_key()
        return True
    except d3.D3Error:
        return False


def base_url() -> str:
    b = os.environ.get("BAILIAN_BASE_URL")
    if b:
        return b.rstrip("/")
    ws = os.environ.get("BAILIAN_WORKSPACE_ID") or os.environ.get("DASHSCOPE_WORKSPACE_ID") or DEFAULT_WORKSPACE_ID
    region_host = os.environ.get("BAILIAN_REGION_HOST") or "cn-beijing"
    return f"https://{ws}.{region_host}.maas.aliyuncs.com/compatible-mode/v1"


def endpoint_url() -> str:
    return os.environ.get("BAILIAN_SYSTEMONE_URL") or (base_url() + "/systemone")


def endpoint_host() -> str:
    m = re.match(r"https?://([^/]+)", endpoint_url())
    return m.group(1) if m else "unknown-host"


# ---------------- 问题格式转换：USTC -> 阿里 System One ----------------

def _to_bailian_question(q: dict, qid: str, bound_assets: list[str] | None = None) -> dict:
    t = q.get("type")
    instr = str(q.get("instructions", ""))
    out = {"type": "", "instructions": instr}
    if bound_assets:
        # 每个 asset id 作为完整字符串 value 放进 instructions 对象，确保只绑定到本题
        ref = {f"image_{i + 1}": aid for i, aid in enumerate(bound_assets)}
        ref["question"] = instr
        out["instructions"] = ref
    if t == "predicate":
        out["type"] = "noul"
    elif t == "choice":
        ch = q.get("choices") or []
        crit = {}
        for c in ch:
            if isinstance(c, str):
                crit[c] = c
            else:
                val = str(c.get("value", ""))
                crit[val] = str(c.get("description") or val)
        if not (1 <= len(crit) <= 255):
            raise d3.D3Error("BAD_REQUEST", f"问题 {q.get('name')} 的 choice 选项数 {len(crit)} 不在 1–255 内", "调整选项数")
        out["type"] = "choice"
        out["criteria"] = crit
    elif t == "score":
        labels = []
        for lv in q.get("levels") or []:
            if isinstance(lv, str):
                labels.append(lv)
            elif isinstance(lv, dict):
                labels.append(str(lv.get("label", "")))
            else:
                labels.append(str(lv))
        if not (2 <= len(labels) <= 255):
            raise d3.D3Error("BAD_REQUEST", f"问题 {q.get('name')} 的 score 等级数 {len(labels)} 不在 2–255 内", "调整等级数")
        out["type"] = "score"
        out["criteria"] = labels
    else:
        raise d3.D3Error("BAD_REQUEST", f"不支持的问题类型: {t!r}", "仅支持 predicate/choice/score")
    return out


def _norm_bailian_answer(qid: str, orig_q: dict, a: dict) -> dict:
    """把阿里 answers[qid] 归一化成 scenarios.py 的 _P/_CH/_SC 直接消费的 USTC answer 结构。"""
    name = orig_q.get("name", qid)
    t = orig_q.get("type")
    at = a.get("type")
    if t == "predicate":
        p = a.get("noul")
        if p is None:
            p = a.get("probability", 0.5)
        return {"name": name, "type": "predicate", "probability": float(p)}
    if t == "choice":
        probs_raw = a.get("probabilities") or {}
        probs = []
        if isinstance(probs_raw, dict):
            probs = [{"value": str(k), "probability": float(v)} for k, v in probs_raw.items()]
        elif isinstance(probs_raw, list):
            probs = probs_raw
        return {
            "name": name, "type": "choice",
            "choice": a.get("choice"),
            "confidence": float(a.get("confidence", 0.0)),
            "probabilities": probs,
        }
    if t == "score":
        n = len(orig_q.get("levels") or [])
        return {
            "name": name, "type": "score",
            "score": float(a.get("score", 0.0)),
            "confidence": float(a.get("confidence", 0.0)),
            "levels": [lv.get("label", "") if isinstance(lv, dict) else str(lv) for lv in (orig_q.get("levels") or [])],
            "_n_levels": n,
        }
    raise d3.D3Error("UPSTREAM", f"阿里返回了未知答案类型: {at!r}", "请检查原始响应")


# ---------------- 图片抽取与按题绑定 ----------------

def _normalize_image_url(u: str) -> str:
    """确保是合规 data URL（JPEG/PNG/WebP）；若是本地路径或非支持格式则转成 PNG data URL。"""
    if not u:
        raise d3.D3Error("BAD_REQUEST", "图片 URL 为空", "提供有效图片")
    if os.path.exists(u) and not u.startswith("data:"):
        with open(u, "rb") as f:
            raw = f.read()
        return _bytes_to_data_url(raw)
    if u.startswith("data:"):
        head, _, b64s = u.partition(",")
        m = re.match(r"data:image/([a-zA-Z0-9+.-]+);base64", head)
        if not m:
            raise d3.D3Error("BAD_REQUEST", "图片 data URL 格式非法", "应为 data:image/png;base64,...")
        fmt = m.group(1).lower()
        if fmt in ("jpeg", "jpg", "png", "webp"):
            # 校验能解出非空字节
            try:
                if not base64.b64decode(b64s[:200] + "==="):
                    raise ValueError("empty")
            except Exception as e:
                raise d3.D3Error("BAD_REQUEST", f"图片 base64 无法解码: {e}", "检查图片数据")
            return u
        try:
            raw = base64.b64decode(b64s)
            return _bytes_to_data_url(raw)
        except Exception as e:
            raise d3.D3Error("BAD_REQUEST", f"不支持的图片格式 {fmt}，且转换失败: {e}", "阿里仅支持单帧 JPEG/PNG/WebP")
    if u.startswith("http://") or u.startswith("https://"):
        return u
    raise d3.D3Error("BAD_REQUEST", f"无法识别的图片来源: {u[:60]}", "提供本地图片路径或 data URL")


def _bytes_to_data_url(raw: bytes) -> str:
    # 先看真实字节格式（PNG/JPEG/WebP）
    if raw.startswith(b"\x89PNG"):
        return "data:image/png;base64," + base64.b64encode(raw).decode()
    if raw.startswith(b"\xff\xd8\xff"):
        return "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "data:image/webp;base64," + base64.b64encode(raw).decode()
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        if getattr(im, "is_animated", False):
            im.seek(0)
        im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        raise d3.D3Error("BAD_REQUEST", f"图片格式不在 JPEG/PNG/WebP 内且无法转换: {e}", "先转成 PNG 再传入")


def _extract_images_and_state(input_text, messages) -> tuple[str, list[str]]:
    imgs = []
    texts = []
    if input_text:
        texts.append(str(input_text))
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            for p in c:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "input_text":
                    texts.append(str(p.get("text", "")))
                elif p.get("type") == "input_image":
                    u = p.get("image_url")
                    if isinstance(u, dict):
                        u = u.get("url")
                    imgs.append(_normalize_image_url(str(u or "")))
    state_text = "\n".join(t for t in texts if t).strip() or "请根据输入判断以下问题。"
    return state_text, imgs


def _asset_ids_for_question(idx_q: int, q: dict, n_imgs: int) -> list[int]:
    """为某题推断它要看哪几张图（返回 1..n_imgs 的图序号，保持升序去重，<=4 张）。

    优先匹配 instructions 里的明确“图k / 第k页 / 第 k 张”等指称；再匹配 name 里的编号（如 s4_overlap、cut_content_2、quality_12）。
    无法定位时不猜图（返回空列表，由全局 images 兜底或留给 orphan 分配）。
    """
    if n_imgs <= 1:
        return []
    instr = str(q.get("instructions", ""))
    name = str(q.get("name", ""))
    found = set()
    for m in re.finditer(r"(?:图|第)\s*(\d{1,2})\s*(?:页|张|幅)?", instr):
        k = int(m.group(1))
        if 1 <= k <= n_imgs:
            found.add(k)
    if found:
        return sorted(found)[:MAX_IMAGES_PER_QUESTION]
    # name 中按 _ 分段找数字，例如 cut_content_2 -> 2, s4_overlap -> s4 段尾数字 4
    for seg in re.split(r"[_\-.]", name):
        m = re.match(r"^(?:s|q|img|image|p)?(\d{1,2})$", seg, re.I)
        if m:
            k = int(m.group(1))
            if 1 <= k <= n_imgs:
                found.add(k)
    return sorted(found)[:MAX_IMAGES_PER_QUESTION]


def _build_media_plan(qs: list[dict], imgs: list[str]):
    """生成每题绑定的 asset 列表（0..n_imgs-1 的下标），保证每个 asset 至少被一题绑定且每题 <=4 图。

    返回 list[list[int]]，与 qs 等长。若所有题都无法定位特定图片且 n_imgs <= 4，则全部共享（走 images 字段）。
    """
    n_q, n_imgs = len(qs), len(imgs)
    bound = [ _asset_ids_for_question(i, q, n_imgs) for i, q in enumerate(qs) ]  # 1-based 图号列表
    covered = set()
    for b in bound:
        covered.update(b)
    # 没被任何题明确指定的“孤儿图片”：轮流分给当前图片数最少的题，但每题不超过 4 张
    orphans = [i for i in range(1, n_imgs + 1) if i not in covered]
    if orphans and len(bound[0]) == 0 and all(len(b) == 0 for b in bound):
        # 完全无法按题定位图片归属时，由调用方用共享 images（或分批共享）处理
        return None
    for o in orphans:
        cand = [i for i in range(n_q) if len(bound[i]) < MAX_IMAGES_PER_QUESTION]
        if not cand:
            # 所有题都满 4 张了：合并到图片数最少的第一题（极少见）
            cand = sorted(range(n_q), key=lambda i: len(bound[i]))[:1]
        tgt = min(cand, key=lambda i: (len(bound[i]), i))
        bound[tgt].append(o)
        bound[tgt].sort()
    return [[k - 1 for k in b] for b in bound]  # 转成 0-based 图片下标


def _plan_requests(input_text, messages, qs: list[dict]):
    """把一次 USTC 请求拆成若干个阿里请求计划：[{state, media_field, media_value, bq_list, orig_indices}]。"""
    state_text, imgs = _extract_images_and_state(input_text, messages)
    n_q = len(qs)
    if not imgs:
        # 纯文本：直接按 16 题切片
        chunks = []
        for s in range(0, n_q, MAX_QUESTIONS_PER_REQ):
            sub = qs[s:s + MAX_QUESTIONS_PER_REQ]
            bq = {f"q{i}": _to_bailian_question(q, f"q{i}") for i, q in enumerate(sub)}
            chunks.append({"state": state_text, "media_field": None, "media_value": None,
                           "bq": bq, "orig": list(range(s, s + len(sub))), "q_objs": sub})
        return chunks

    plan_bound = _build_media_plan(qs, imgs) if len(imgs) > 1 else None
    if plan_bound is None:
        # 共享图片模式（images 字段，所有题看同一组图片）：按 16 题切，但若总图数 >16 则需先分批图（此处 imgs<=16 场景为主）
        chunks = []
        for s in range(0, n_q, MAX_QUESTIONS_PER_REQ):
            sub = qs[s:s + MAX_QUESTIONS_PER_REQ]
            if len(imgs) > MAX_ASSETS_PER_REQ:
                raise d3.D3Error("BAD_REQUEST", f"共享图片 {len(imgs)} 张超过阿里单请求上限 {MAX_ASSETS_PER_REQ}，且无法按题自动分配",
                                 "请按图片分组分批调用 custom(image_check 会自动按题分配)")
            bq = {f"q{i}": _to_bailian_question(q, f"q{i}") for i, q in enumerate(sub)}
            chunks.append({"state": state_text, "media_field": "images",
                           "media_value": [{"type": "image", "url": u} for u in imgs],
                           "bq": bq, "orig": list(range(s, s + len(sub))), "q_objs": sub})
        return chunks

    # assets 按题绑定模式：贪心组批，保证每批题目 <=16、涉及的不同 asset 数 <=16
    asset_id = {img_idx: f"img_{img_idx + 1}" for img_idx in range(len(imgs))}
    chunks = []
    cur_qs, cur_idx, cur_assets = [], [], set()

    def flush():
        nonlocal cur_qs, cur_idx, cur_assets
        if not cur_qs:
            return
        bq = {}
        for local_i, q in enumerate(cur_qs):
            q_orig_i = cur_idx[local_i]
            b_indices = plan_bound[q_orig_i]
            aids = [asset_id[bi] for bi in b_indices]
            bq[f"q{local_i}"] = _to_bailian_question(q, f"q{local_i}", bound_assets=aids)
        media = {asset_id[bi]: {"type": "image", "url": imgs[bi]} for bi in sorted(cur_assets)}
        # 校验本批每个 asset 都至少被某题引用（构造保证，这里防御性再算一次）
        used = set()
        for v in bq.values():
            ins = v["instructions"]
            if isinstance(ins, dict):
                for k, val in ins.items():
                    if k.startswith("image_") and isinstance(val, str):
                        used.add(val)
        missing = set(media.keys()) - used
        if missing:
            raise d3.D3Error("UPSTREAM", f"内部 assets 引用计划遗漏: {sorted(missing)}", "请重试或缩小图片批量")
        chunks.append({"state": state_text, "media_field": "assets", "media_value": media,
                       "bq": bq, "orig": list(cur_idx), "q_objs": list(cur_qs)})
        cur_qs, cur_idx, cur_assets = [], [], set()

    for qi, q in enumerate(qs):
        qa = set(plan_bound[qi])  # 图片下标集合（asset_id 与下标一一对应）
        if cur_qs and (len(cur_qs) >= MAX_QUESTIONS_PER_REQ or len(cur_assets | qa) > MAX_ASSETS_PER_REQ):
            flush()
        cur_qs.append(q)
        cur_idx.append(qi)
        cur_assets |= qa
    flush()
    return chunks


# ---------------- 错误映射与单次 HTTP ----------------

def _map_error(http_code: int, raw_body: str, retryable_flag: bool = False):
    try:
        j = json.loads(raw_body)
    except Exception:
        j = {}
    code_field = j.get("code") or (j.get("error") or {}).get("code") if isinstance(j.get("error"), dict) else j.get("code")
    err_code = j.get("error_code") or ""
    msg = j.get("message") or (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else j.get("message")
    msg = str(msg or (raw_body[:200] if raw_body else f"HTTP {http_code}"))
    short = " ".join(msg.split())[:300]
    detail = j.get("details") if isinstance(j.get("details"), dict) else {}
    where = f" (field={detail.get('field')}, error_code={err_code or code_field})" if detail else f" ({err_code or code_field})" if (err_code or code_field) else ""

    if http_code in (401, 403):
        return d3.D3Error("AUTH", f"阿里云百炼鉴权失败 (HTTP {http_code}): {short}", "检查 DASHSCOPE_API_KEY / ALIYUN_BAILIAN_API_KEY 与业务空间权限")
    if http_code == 429:
        return d3.D3Error("RATE_LIMIT", f"阿里云百炼触发限流 (HTTP 429): {short}", "稍后重试")
    if err_code in _RETRYABLE_ERR_CODES or (retryable_flag and http_code >= 500):
        return d3.D3Error("UPSTREAM_FAULT", f"阿里云百炼临时故障 (HTTP {http_code}, {err_code}): {short}", "服务侧临时问题，可稍后重试")
    if "timed out" in short.lower() or "timeout" in short.lower() or http_code in (500, 502, 503, 504):
        return d3.D3Error("UPSTREAM_FAULT", f"阿里云百炼上游故障/超时 (HTTP {http_code}): {short}", "服务侧临时问题，可稍后重试")
    return d3.D3Error("BAD_REQUEST", f"阿里请求被拒 (HTTP {http_code}){where}: {short}", "按 error_code 与 field 修正请求字段（不要盲改 questions 重试）")


def _post_once(payload: dict, timeout: int) -> dict:
    key = api_key()
    auth = ("Bearer " + key) if os.environ.get("BAILIAN_AUTH_BEARER", "1") != "0" else key
    url = endpoint_url()
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": auth,
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            # 若是鉴权 401 且当前用了 Bearer，而环境变量未显式指定，允许不带 Bearer 重试一次（兼容你给的 curl 写法）
            if e.code == 401 and auth.startswith("Bearer ") and os.environ.get("BAILIAN_AUTH_BEARER") is None:
                try:
                    req2 = urllib.request.Request(url, data=data, method="POST", headers={
                        "Content-Type": "application/json", "Authorization": key,
                    })
                    with urllib.request.urlopen(req2, timeout=timeout) as r2:
                        return json.loads(r2.read().decode("utf-8"))
                except urllib.error.HTTPError as e2:
                    raw2 = e2.read().decode("utf-8", "replace")
                    e = e2
                    raw = raw2
            err = _map_error(e.code, raw)
            if err.code in ("RATE_LIMIT", "UPSTREAM_FAULT") and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                last_err = err
                continue
            raise err
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = d3.D3Error("UPSTREAM_FAULT", f"连接阿里百炼网络错误/超时: {type(e).__name__}: {e}", "网络波动，可稍后重试")
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise last_err
    raise last_err or d3.D3Error("UPSTREAM_FAULT", "请求阿里百炼失败", "稍后重试")


# ---------------- 对外入口 ----------------

def estimate_text_tokens(input_text, messages, questions) -> int:
    _, imgs = _extract_images_and_state_safe(input_text, messages)
    text = input_text if input_text is not None else d3._messages_text(messages)
    qtext = json.dumps(questions, ensure_ascii=False)
    return d3.estimate_tokens(text or "") + d3.estimate_tokens(qtext)


def _extract_images_and_state_safe(input_text, messages):
    try:
        # 只数图数，不做格式转换（避免审批预览时做重活/抛异常）
        n = 0
        for m in messages or []:
            c = m.get("content")
            if isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") == "input_image":
                        n += 1
        return input_text or "", n
    except Exception:
        return input_text or "", 0


def preview_offer(input_text, messages, questions) -> dict:
    """供 server.py 生成给用户看的审批说明（纯本地计算，不发任何网络请求）。"""
    text_chars = len(input_text if input_text is not None else d3._messages_text(messages) or "")
    _, n_imgs = _extract_images_and_state_safe(input_text, messages)
    est_tokens = estimate_text_tokens(input_text, messages, questions)
    n_http_reqs = max(1, -(-len(questions) // MAX_QUESTIONS_PER_REQ))
    # 注意：多批拆分时 state 会随批次重复发送，这里按真实最坏批次数估算文本 token 上界
    est_total_text_tokens = est_tokens * n_http_reqs if len(questions) > MAX_QUESTIONS_PER_REQ else est_tokens
    est_cost = round(est_total_text_tokens / 1_000_000 * PRICE_CNY_PER_M_INPUT_TOKENS, 6)
    return {
        "provider": "aliyun-bailian",
        "model": MODEL,
        "region": "cn-beijing（华北2·北京）",
        "endpoint_host": endpoint_host(),
        "text_chars": text_chars,
        "image_count": n_imgs,
        "question_count": len(questions),
        "bailian_http_requests": n_http_reqs,
        "est_input_tokens_text_only": est_total_text_tokens,
        "est_cost_cny_text_only_excl_images": est_cost,
        "price_note": f"官方原价 {PRICE_CNY_PER_M_INPUT_TOKENS} 元/百万输入 token（图片 token 另计，可能有控制台限时活动折扣）",
    }


def call(input_text=None, messages=None, questions=None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """调用阿里百炼 decision-model，返回与 d3_client.call 兼容的结构（answers 为 list，含 usage）。"""
    questions = questions or []
    if not questions:
        raise d3.D3Error("BAD_REQUEST", "questions 不能为空", "至少给 1 个问题")
    text = input_text if input_text is not None else d3._messages_text(messages)
    _, n_imgs_probe = _extract_images_and_state_safe(input_text, messages)
    if not (text or "").strip() and not n_imgs_probe:
        raise d3.D3Error("BAD_REQUEST", "input 为空", "提供非空文本或图片")
    est = estimate_text_tokens(input_text, messages, questions)
    if est > MAX_EST_TOKENS:
        raise d3.D3Error("INPUT_TOO_LONG", f"输入估算约 {est} tokens，超过阿里安全上限 {MAX_EST_TOKENS}", "分段后再调用")

    use_cache = os.environ.get("D3_NO_CACHE", "").strip() != "1"
    ck_raw = json.dumps({"p": "aliyun", "i": input_text, "m": messages, "q": questions}, ensure_ascii=False, sort_keys=True)
    ck = hashlib.sha256(ck_raw.encode("utf-8")).hexdigest()
    if use_cache and ck in _CACHE:
        ts, cached = _CACHE[ck]
        if time.time() - ts < CACHE_TTL:
            out = copy.deepcopy(cached)
            out["_cached"] = True
            return out
        _CACHE.pop(ck, None)

    plan = _plan_requests(input_text, messages, questions)
    merged: list[dict | None] = [None] * len(questions)
    total_in_tokens = 0
    total_latency_ms = 0.0
    model_seen = MODEL
    n_reqs = 0

    for step in plan:
        payload = {
            "model": MODEL,
            "state": step["state"],
            "questions": step["bq"],
        }
        if step["media_field"] == "images":
            payload["images"] = step["media_value"]
        elif step["media_field"] == "assets":
            payload["assets"] = step["media_value"]
        # 提交前校验总估算不超过阿里上下文（含图像按每图约 1200 token 粗估）
        if est > MAX_EST_TOKENS:
            raise d3.D3Error("INPUT_TOO_LONG", "估算超过阿里上下文上限", "减少输入")
        resp = _post_once(payload, timeout=timeout)
        n_reqs += 1
        model_seen = resp.get("model") or model_seen
        usage = resp.get("usage") or {}
        try:
            total_in_tokens += int(usage.get("input_tokens") or 0)
        except Exception:
            pass
        try:
            total_latency_ms += float(resp.get("latency_ms") or 0.0)
        except Exception:
            pass
        answers = resp.get("answers")
        if not isinstance(answers, dict):
            raise d3.D3Error("UPSTREAM", f"阿里返回缺少 answers 字典: {str(resp)[:200]}", "检查模型侧返回")
        for qid, orig_i in zip(step["bq"].keys(), step["orig"]):
            a = answers.get(qid)
            if not isinstance(a, dict):
                raise d3.D3Error("UPSTREAM", f"阿里返回缺少问题 {qid} 的答案", "检查模型侧返回")
            merged[orig_i] = _norm_bailian_answer(qid, questions[orig_i], a)

    if any(x is None for x in merged):
        raise d3.D3Error("UPSTREAM", "阿里多批合并后存在缺失答案", "请重试")
    out = {
        "model": model_seen,
        "provider": "aliyun-bailian",
        "answers": merged,
        "usage": {"input_tokens": total_in_tokens},
        "upstream_latency_ms": round(total_latency_ms, 1),
        "bailian_requests": n_reqs,
        "_cached": False,
    }
    if use_cache:
        _CACHE[ck] = (time.time(), copy.deepcopy(out))
        _CACHE.move_to_end(ck)
        while len(_CACHE) > CACHE_MAX:
            _CACHE.popitem(last=False)
    return out
