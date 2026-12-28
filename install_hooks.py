# -*- coding: utf-8 -*-
"""install_hooks.py — 安装/卸载/查看 d3-decision 在 WorkBuddy 中的 hooks 配置。

默认 dry-run（只打印状态与将写入的内容，不改文件）：
  python install_hooks.py                 # 查看当前状态
  python install_hooks.py --install       # 写入用户级 ~/.workbuddy/settings.json（自动备份）
  python install_hooks.py --uninstall     # 移除 d3_hook 相关 hooks（不影响其他 hooks）
  python install_hooks.py --settings <路径> --install   # 指定配置文件（测试用）

注意：WorkBuddy 在启动时缓存 hooks 配置，安装/卸载后必须完全退出（含托盘进程）并重启 WorkBuddy 才生效。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOOK_SCRIPT = os.path.join(BASE_DIR, "hooks", "d3_hook.py")
DEFAULT_SETTINGS = os.path.join(os.path.expanduser("~"), ".workbuddy", "settings.json")
EVENTS = ("UserPromptSubmit", "Stop")


def _python_bin() -> str:
    preferred = os.path.join(os.path.expanduser("~"), ".workbuddy", "binaries", "python", "envs", "default", "Scripts", "python.exe")
    exe = preferred if os.path.exists(preferred) else sys.executable
    return exe.replace("\\", "/")


def hook_command() -> str:
    script = HOOK_SCRIPT.replace("\\", "/")
    return f'"{_python_bin()}" "{script}"'


def _is_d3_hook_entry(h: dict) -> bool:
    if not isinstance(h, dict):
        return False
    hs = h.get("hooks") or []
    return any(isinstance(x, dict) and "d3_hook.py" in str(x.get("command", "")).replace("\\", "/") for x in hs)


def build_entries() -> dict:
    cmd = hook_command()
    return {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}],
        "Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}],
    }


def current_status(settings: dict) -> dict:
    hooks = settings.get("hooks") or {}
    res = {}
    for ev in EVENTS:
        entries = hooks.get(ev) or []
        res[ev] = sum(1 for e in entries if _is_d3_hook_entry(e))
    return res


def apply_change(settings: dict, install: bool) -> dict:
    out = json.loads(json.dumps(settings, ensure_ascii=False))  # 深拷贝，不动原对象
    hooks = out.setdefault("hooks", {})
    new_ev = build_entries() if install else {}
    for ev in EVENTS:
        kept = [e for e in (hooks.get(ev) or []) if not _is_d3_hook_entry(e)]
        if install:
            kept.extend(new_ev[ev])
        if kept:
            hooks[ev] = kept
        elif ev in hooks:
            del hooks[ev]
    if not hooks:
        out.pop("hooks", None)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="d3-decision hooks 安装工具")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true", help="安装/更新 d3 hooks（自动备份原配置）")
    g.add_argument("--uninstall", action="store_true", help="卸载 d3 hooks（自动备份原配置）")
    g.add_argument("--status", action="store_true", help="只查看状态（默认）")
    ap.add_argument("--settings", default=DEFAULT_SETTINGS, help="settings.json 路径")
    ap.add_argument("--yes", action="store_true", help="非交互确认（脚本默认无需交互，仅保留兼容）")
    args = ap.parse_args(argv)

    path = os.path.abspath(args.settings)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            settings = json.load(f)
    else:
        if not (args.install or args.uninstall):
            print(f"配置文件不存在：{path}")
            return 1
        settings = {}

    st = current_status(settings)
    print(f"配置文件：{path}")
    print(f"当前已注册的 d3 hook 条目数：UserPromptSubmit={st['UserPromptSubmit']}, Stop={st['Stop']}")
    print(f"将写入的命令：{hook_command()}")

    if args.install or args.uninstall:
        new_settings = apply_change(settings, install=bool(args.install))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            bak = path + ".bak-d3-" + time.strftime("%Y%m%d-%H%M%S")
            shutil.copy2(path, bak)
            print(f"已备份原配置到：{bak}")
        tmp = path + ".tmp-d3"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new_settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        # 读回验证
        with open(path, encoding="utf-8") as f:
            after = json.load(f)
        print("写入后状态：", current_status(after))
        print("重要：请完全退出 WorkBuddy（含系统托盘常驻进程）并重新启动，hooks 才会加载。")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
