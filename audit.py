# -*- coding: utf-8 -*-
"""audit.py — 本地调用/触发审计日志（仅标准库，失败静默，绝不阻塞 MCP 或 hook）。

- 日志目录: 默认 <本文件目录>/logs，可用环境变量 D3_LOG_DIR 覆盖（测试用）。
- 文件: calls.jsonl（MCP 工具调用）、hooks.jsonl（hook 触发/拦截事件）。
- 轮转: 单文件超过 2MB 时重命名为 <name>.1（覆盖旧 .1），磁盘占用有界。
- 隐私: 默认不记录 input/questions/prompt 原文，只记录长度与 sha256 前 12 位；
        设 D3_LOG_PREVIEW=1 才会额外记录前 160 字预览（调试用）。
- 关闭: 设 D3_NO_LOG=1 完全关闭日志。
"""
from __future__ import annotations

import hashlib
import json
import os
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 2 * 1024 * 1024
FILES = {"call": "calls.jsonl", "hook": "hooks.jsonl"}


def log_dir() -> str:
    return os.environ.get("D3_LOG_DIR") or os.path.join(BASE_DIR, "logs")


def _rotate_if_needed(path: str) -> None:
    try:
        if os.path.getsize(path) > MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def log(kind: str, record: dict) -> None:
    if os.environ.get("D3_NO_LOG", "").strip() == "1":
        return
    fname = FILES.get(kind)
    if not fname:
        return
    try:
        d = log_dir()
        os.makedirs(d, exist_ok=True)
        rec = {"ts": round(time.time(), 3), "kind": kind}
        rec.update(record)
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        path = os.path.join(d, fname)
        _rotate_if_needed(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass  # 日志永远不该影响主流程


def digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:12]


def preview(text: str, limit: int = 160) -> str:
    if os.environ.get("D3_LOG_PREVIEW", "").strip() != "1":
        return ""
    return (text or "").replace("\n", " ")[:limit]


def iter_records(fname: str, since_ts: float = 0.0):
    """按时间正序读取（含轮转文件 fname.1）。"""
    d = log_dir()
    for path in (os.path.join(d, fname + ".1"), os.path.join(d, fname)):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(r, dict) and float(r.get("ts") or 0) >= since_ts:
                        yield r
        except OSError:
            continue
