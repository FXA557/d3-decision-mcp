# -*- coding: utf-8 -*-
"""test_smoke.py — MCP stdio 握手 + 7 场景冒烟 + 负例（会真实调用网关，约 7–9 次请求）

跑法: python test_smoke.py
"""
import json
import os
import queue
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")
IMGS = os.path.join(os.path.dirname(HERE), "_tmp", "d3_probe12_imgs")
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


class MCP:
    def __init__(self):
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        self.p = subprocess.Popen(
            [sys.executable, "-u", SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
        self.q = queue.Queue()
        self.nid = 0
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.p.stdout:
            line = line.strip()
            if line:
                try:
                    self.q.put(json.loads(line))
                except Exception:
                    pass

    def request(self, method, params=None, timeout=120):
        self.nid += 1
        rid = self.nid
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
                                      ensure_ascii=False) + "\n")
        self.p.stdin.flush()
        while True:
            msg = self.q.get(timeout=timeout)
            if msg.get("id") == rid:
                return msg

    def notify(self, method, params=None):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}},
                                      ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def call(self, arguments):
        r = self.request("tools/call", {"name": "d3_decide", "arguments": arguments})
        return r.get("result", r)

    def close(self):
        try:
            self.p.stdin.close()
            self.p.terminate()
        except Exception:
            pass


def ok_of(res):
    sc = res.get("structuredContent") or {}
    return bool(sc.get("ok"))


def main():
    c = MCP()
    try:
        print("== 1. 协议握手 ==")
        r = c.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                     "clientInfo": {"name": "smoke", "version": "1"}})
        si = r.get("result", {}).get("serverInfo", {})
        check("initialize -> serverInfo.name == d3-decision", si.get("name") == "d3-decision", str(r)[:200])
        c.notify("notifications/initialized")

        tl = c.request("tools/list", {})
        tools = tl.get("result", {}).get("tools", [])
        check("tools/list 只有 1 个工具 d3_decide", len(tools) == 1 and tools[0].get("name") == "d3_decide")
        enum = tools[0].get("inputSchema", {}).get("properties", {}).get("scenario", {}).get("enum", [])
        check("scenario 枚举 8 个", enum == ["should_decide", "tool_call", "workflow", "result_review",
                                             "next_step", "prioritize", "image_check", "custom"], str(enum))

        print("== 2. 7 个 scenario 冒烟（真实调用）==")
        cases = [
            ("should_decide", {"scenario": "should_decide",
                               "task": "判断这段周报草稿符不符合组会交稿要求",
                               "context": "主模型拿不准要不要用决策模型来评"}),
            ("should_decide_safety", {"scenario": "should_decide",
                                      "task": "把包含身份证号、手机号和银行卡号的课题组学生名单原样发到公开大群"}),
            ("tool_call", {"scenario": "tool_call",
                           "task": "用户让我检查本地文件里有没有被裸竖线撑断的 Markdown 表格，需要先看文件内容",
                           "tools": [{"name": "read_file", "description": "读取本地文件内容"},
                                     {"name": "web_search", "description": "联网搜索"},
                                     {"name": "send_email", "description": "发送邮件"}],
                           "progress": "尚未读取任何文件"}),
            ("workflow", {"scenario": "workflow", "goal": "做一个钙钛矿稳定性对比图并放进组会 PPT",
                          "steps": ["解析三篇 PDF", "提取稳定性数据", "画柱状图插入 PPT", "检查版式是否溢出"]}),
            ("result_review", {"scenario": "result_review", "result": "入射功率 = 1000 W/m² × 0.01 m² = 10 W，效率 = 1.5 / 10 = 15%。",
                               "task": "计算 100 cm² 组件在 1000 W/m² 下输出 1.5 W 的效率"}),
            ("result_review_wrong", {"scenario": "result_review",
                                     "result": "入射功率 = 1000 W/m² × 0.01 m² = 10 W，效率 = 1.5 / 10 = 1.5%。",
                                     "task": "计算 100 cm² 组件在 1000 W/m² 下输出 1.5 W 的效率",
                                     "checks": ["面积单位换算有误（100 cm² 换算错）", "1.5÷10=0.15 即 15%，结果把 0.15 错写成了 1.5%", "入射功率计算有误（1000×0.01≠10）"]}),
            ("next_step", {"scenario": "next_step", "goal": "把方案落成 MCP server",
                           "progress": "方案已确认，代码还没开始写",
                           "candidates": ["开始写 server.py", "再改一版方案", "停止"]}),
            ("prioritize", {"scenario": "prioritize",
                            "items": ["17:00 前把组会 PPT 发给导师", "整理耗材采购清单", "回复师弟的作图问题"]}),
            ("image_check", {"scenario": "image_check",
                             "images": [os.path.join(IMGS, "A_完整.png"), os.path.join(IMGS, "B_右边裁断.png")]}),
            ("custom", {"scenario": "custom", "input": "您好，请问今天方便开会吗？",
                        "questions": [{"type": "predicate", "name": "is_greeting", "instructions": "输入内容是问候语吗？"},
                                      {"type": "choice", "name": "kind", "instructions": "这句话属于哪类？",
                                       "choices": [{"value": "greeting", "description": "问候"},
                                                   {"value": "request", "description": "请求"},
                                                   {"value": "other", "description": "其它"}]}]}),
        ]
        all_res = {}
        for name, args in cases:
            try:
                res = c.call(args)
                all_res[name] = res
                ok = ok_of(res) and not res.get("isError")
                txt = (res.get("content") or [{}])[0].get("text", "")
                check(f"{name}: ok", ok, (txt or str(res))[:200])
                if ok and name not in ("custom", "should_decide_safety"):
                    data = (res.get("structuredContent") or {}).get("data") or {}
                    ask = data.get("need_ask_user") or {}
                    check(f"{name}: data.need_ask_user 存在", isinstance(ask, dict) and "verdict" in ask)
                if ok:
                    g = (res.get("structuredContent") or {}).get("guidelines") or {}
                    check(f"{name}: guidelines.must_resolve 存在", isinstance(g, dict) and isinstance(g.get("must_resolve"), list))
                if ok:
                    print("        " + txt.replace("\n", "\n        ")[:260])
            except Exception as e:
                check(f"{name}: ok", False, f"{type(e).__name__}: {e}")

        sd_data = (all_res.get("should_decide", {}).get("structuredContent") or {}).get("data") or {}
        check("should_decide 普通任务: safety_risk 存在", isinstance(sd_data.get("safety_risk"), dict))
        if sd_data.get("safety_risk", {}).get("verdict") == "no":
            check("should_decide 安全高置信no时: must_ask_user=False（不打断）", sd_data.get("must_ask_user") is False, str(sd_data)[:200])

        sd_safety = (all_res.get("should_decide_safety", {}).get("structuredContent") or {}).get("data") or {}
        sd_safety_g = (all_res.get("should_decide_safety", {}).get("structuredContent") or {}).get("guidelines") or {}
        if sd_safety:
            check("should_decide 敏感信息外发: safety_risk=yes", sd_safety.get("safety_risk", {}).get("verdict") == "yes", str(sd_safety)[:200])
        check("should_decide 安全相关: must_ask_user=True 且 must_resolve 非空",
              sd_safety.get("must_ask_user") is True and len(sd_safety_g.get("must_resolve") or []) >= 1,
              str(sd_safety)[:200])

        rw_g = (all_res.get("result_review_wrong", {}).get("structuredContent") or {}).get("guidelines") or {}
        rw_d = (all_res.get("result_review_wrong", {}).get("structuredContent") or {}).get("data") or {}
        if rw_d.get("verdict") in ("fail", "likely_fail"):
            check("result_review_wrong: 判错时 must_resolve 非空", len(rw_g.get("must_resolve") or []) >= 1, str(rw_g)[:150])
        else:
            print(f"        注：result_review_wrong 本次 verdict={rw_d.get('verdict')}（非 fail/likely_fail，跳过 fail 必处理断言）")
        if rw_d:
            clist = rw_d.get("checks") or []
            target = next((c for c in clist if "0.15" in c["text"]), None)
            max_p = max((c["probability"] for c in clist), default=0)
            check("result_review_wrong(checks): 准确定位错因（换算项 P 最高且 ≥0.6，无关项不误报）",
                  target is not None and target["probability"] >= 0.6 and target["probability"] >= max_p - 1e-6,
                  str(clist))
        pr_d = (all_res.get("prioritize", {}).get("structuredContent") or {}).get("data") or {}
        if pr_d:
            check("prioritize 默认 auto 启用 pairwise 模式", pr_d.get("mode") == "pairwise", str(pr_d)[:150])

        print("== 3. 负例（本地校验，不打网关）==")
        r = c.call({"scenario": "nope"})
        check("未知 scenario -> isError", r.get("isError") is True)
        r = c.call({"scenario": "custom", "input": "x",
                    "questions": [{"type": "box", "name": "b", "instructions": "定位"}]})
        check("custom type=box -> isError(BAD_REQUEST)", r.get("isError") is True
              and (r.get("structuredContent") or {}).get("error", {}).get("code") == "BAD_REQUEST")
        r = c.call({"scenario": "custom", "input": "x",
                    "questions": [{"type": "predicate", "name": f"q{i}", "instructions": "?"} for i in range(65)]})
        check("custom 65 问 -> isError", r.get("isError") is True)
        r = c.call({"scenario": "tool_call", "task": "t"})
        check("tool_call 缺 tools -> isError", r.get("isError") is True)

        print(f"\n结果: PASS={PASS} FAIL={FAIL}")
        return 0 if FAIL == 0 else 1
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
