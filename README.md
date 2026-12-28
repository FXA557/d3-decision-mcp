# d3-decision MCP · 使用说明

> 本地 stdio MCP server，暴露 1 个工具 `d3_decide`。背后是科大网关 `/v1/decisions`（模型 d3-turbo）。
> 只输出概率与选项，不生成文字；解释、汇总、后续动作由 WorkBuddy 主模型完成。
> 版本 v0.5.0 · 2026-12-28（新增：防漏触发三层机制与 hooks、外部模板库 `templates.json` 与 `expect` 负向信号自动进 `[必须处理]`、审计日志 + `doctor.py` / `stats.py` / `install_hooks.py` 维护工具链）

---

## 1. 文件与注册

| 文件 | 说明 |
|---|---|
| `server.py` | MCP stdio server（JSON-RPC 2.0，仅 Python 标准库） |
| `d3_client.py` | 网关客户端：超时 90 s、429 退避重试 2 次、错误映射、token 估算保护 |
| `scenarios.py` | 7 个 scenario 的问题模板 + verdict 判定 + 摘要文本 |
| `test_smoke.py` | 握手 + 7 场景 + 负例冒烟（**真实调用网关**，约 7 次请求） |
| `调研与方案.md` | 调研结论与设计（v0.3，§7 为最终设计） |

**注册**：已写入 `C:\Users\<用户名>\.workbuddy\mcp.json` 的 `mcpServers.d3-decision`（原文件备份 `mcp.json.bak-20261228-213625`）。

```jsonc
"d3-decision": {
  "command": "C:\\Users\\<用户名>\\.workbuddy\\binaries\\python\\envs\\default\\Scripts\\python.exe",
  "args": ["E:\\USTC\\<课题组目录>\\groupWork\\decision_mcp\\server.py"]
}
```

**生效步骤**：在 WorkBuddy 的连接器 / 插件管理页找到 `d3-decision`，点「信任」（新加的自定义 MCP 不会自动生效），并确认连接器右侧「启用」开关打开（变绿）。**然后新开一个会话再使用**——MCP 工具列表在会话创建时注入，旧会话往往看不到新装/重载的工具。

**Key**：server 读取顺序 `USTC_API_KEY` → `USTC_LLM_API_KEY`（继承环境变量）。若报 `AUTH`，在 mcp.json 该条目的 `env` 里显式加 `"USTC_API_KEY": "<key>"`。不要把 key 写进代码或文档。

---

## 2. 工具 `d3_decide` · 8 个 scenario

| scenario | 必填 | 可选 | 返回（data） |
|---|---|---|---|
| `should_decide` | `task` | `context` | `verdict`（use:<scenario> / dont_use_decision_model / unsure）、`use_decision_model`、`needs_generation`、`suggested_scenario`、`safety_risk`、`need_ask_user`、`must_ask_user`（safety_risk 为 yes/unsure 时 true） |
| `tool_call` | `task`, `tools`（[{name,description}]） | `progress`, `history` | `advice`（call:xxx / do_not_call / unsure）、`need_tool`、`best_tool`、`need_confirm`、`already_done`、`info_gain` |
| `workflow` | `goal`, `steps`（2–20 条） | `constraints` | `goal_covered`、`flow_quality`、`first_step`、每步 `necessary`/`clear`、`order_pairs`（含自动补查的跨步顺序对）、`flags`、`suggested_order` |
| `result_review` | `result` | `task`、`kind`、`rubric`、**`checks`（错因定位陈述句数组）** | `verdict`（pass/likely_fail/fail/uncertain）、`correct`、`meets_task`、`self_consistent`、`main_issue`、`checks[]`、**`confirmed_problems`** |
| `next_step` | `goal`, `progress` | `candidates` | `verdict`（next:cN / done / clarify / replan / unsure）、`next_action`、`next_action_text`、`goal_achieved`、`plan_valid`、`need_clarify`、`progress` |
| `prioritize` | `items`（string[]） | `goal`、`method`（auto/pairwise/score）、`dimensions`、`weights` | `mode`（pairwise/score）、`ranked[]`（`composite`；pairwise 下为平均胜率与 `pairwise_wins`；`quadrant`） |
| `image_check` | `images`（本地路径 ≤16） | — | 每图 `cut_content`、`quality` |
| `custom` | `input`, `questions` | `images` | `answers[]`（每条带 verdict / probability 或 confidence） |

每个结果都含：`content[0].text`（紧凑文本摘要 + `[必须处理]` 行）+ `structuredContent`（`{ok, tool, scenario, data, cached, guidelines:{must_resolve}, usage, elapsed_ms}`；`rules` 全文只在工具描述中，不重复占用上下文）。

### 2.1 v0.4.0 两大能力增强（均经网关实测验证）

1. **多假设批量证伪 `result_review(checks=[...])`——变相解决「d3 不给理由」**：
   - 分工：**主模型发散候选假设/错因（生成短句很便宜），d3 一次 State Once 并行判别（≤64 问）**。服务端把每条 check 转为 `针对上述待评价结果，具体论断「{c}」是否成立？`，超出 64 问预算自动截断并标 `checks_dropped`。
   - **提问技巧（实测差异巨大）**：把算好的参照值/正确值写进陈述句。例如写 `1.5÷10=0.15 即 15%，结果把 0.15 错写成了 1.5%` 比写 `最后一步把小数 0.15 错写成了 1.5%` 更果断（前者 P≥0.75 进 confirmed_problems，后者 P=0.704）。
   - 读法：`confirmed_problems`（P≥0.75 成立）是确认项；text 摘要同时给出「成立 / 部分支持存疑(0.25<P<0.75) / 不成立(≤0.25)」三组，不丢中间带线索。写问题假设时 confirmed_problems 即确认错因，自动进入 `must_resolve`。
   - 实测（`1.5%` 错例，一次请求带检查点、~590 input_tokens）：`面积换算有误` P=0.24（不误报）、`入射功率有误` P=0.17（不误报）、换算错因 P 最高并进入成立组。
2. **`prioritize` pairwise 两两比较排序**：
   - `method="auto"`（默认）在 **2–8 条且默认维度 [importance, urgency]** 时自动走 pairwise；>8 条或自定义维度回退 score；`method="pairwise"` 最多 15 条（C(n,2)+2n+1 ≤64 问）。
   - pairwise 一次问完所有两两比较 + 各条重要/紧急 predicate（用于象限），按期望胜场积分排序，`composite` = 平均胜率（0–1）。
   - 实测对比：score 有 2 项 conf 仅 0.50/0.56 且 T2/T4 次序排反；pairwise 6 对概率全在 ≤0.043 或 ≥0.996，几乎零模糊区。

**两个通用判定（v0.3.2）**
- 所有内置 scenario（除 `custom`）都带 `need_ask_user`（predicate）：是否应先向用户澄清/确认（`next_step` 复用原有 `need_clarify` 并别名暴露）。
- `should_decide` 专门回答「这个判断该不该由决策模型做」：`use_decision_model` + `needs_generation`（反向）+ `suggested_scenario`（该用哪个场景 / none）+ `safety_risk`（**第一问**）。**安全规则（v0.4.0 口径）**：「安全问题无论通不通过都先问用户」作用于安全判断——`safety_risk` 为 `yes` 或 `unsure`（拿不准）时 `must_ask_user=true` 并写入 `must_resolve`；`safety_risk` 高置信 `no` 时 `must_ask_user=false`，不拿安全名义打断正常任务（此时是否问用户看 `need_ask_user`）。实测：普通周报评审 `safety_risk` P=0.0048 → must_ask=false；「含身份证号/银行卡号发公开大群」`safety_risk` P=0.9999 → must_ask=true。

### 2.1 各 scenario 的问题模板（固定，改模板改 `scenarios.py`）

- **tool_call**：`need_tool`（需不需要工具）→ `best_tool`（choices = 每个工具 + `__none__`）→ `need_confirm`（对外/不可逆/改写文件吗）→ `already_done`（做过了吗）→ `info_gain`（score 5 档）
- **workflow**：`goal_covered`、`flow_quality`（score）、每步 `necessary_i` / `clear_i`、相邻对 `order_i`、`first_step`（choice）
- **result_review**：`correct`、`meets_task`（给了 task 才有）、`self_consistent`、`quality_overall`（score）、4 个维度 score（text：准确性/完整性/结构清晰/表达可读；code：正确性/可读性/健壮性/效率）、`main_issue`（choice：none/fact|logic|missing|offtask|unclear 或代码版）
- **next_step**：`goal_achieved`、`plan_valid`、`need_clarify`、`next_action`（choices = c1..cN + `__stop__`）、`progress`（score 5 档）
- **prioritize**：每项 `importance_i` + `urgency_i`（各 score 5 档）；`composite` = 加权均值（默认等权）；同时给 `quadrant`（重要且紧急/重要不紧急/紧急不重要/不重要不紧急）
- **image_check**：每图 `cut_content_i`（predicate）+ `quality_i`（choice：ok / cut_content / too_whitespace / partial_subject）
- **custom**：原样透传 predicate / choice / score

---

## 3. 何时调用 / 不调用

**调用**
1. 答案是**有界**的：是/否、有限选项、分档评分；
2. **批量**：同一材料 ≥3 个判断，或同构对象 ≥3 条 → 一次调用；
3. 需要**概率/置信度**而不是文字意见；
4. **生成后自检闸门**：result_review（对不对）、workflow（拆得合不合理）、next_step（下一步）；
5. **不确定该不该用决策模型**、或任务可能涉及安全/隐私/不可逆操作 → 先用 `should_decide` 预检（安全判断无论通不通过都要问用户）。

**不调用**
- 要生成/解释/写作/改代码 → 主模型直接做；
- 图像定位框选、视频（网关不支持）；
- 外部事实核查（模型只看 input 里给的东西——先把证据写进 input）；
- 算术/多步推导（先算再判）；
- 输入估算 > 6 万 tokens（先分段）；
- 显而易见的判断（白增延迟）。

**模板铁律（实测得出）**
- `tool_call` 的 `progress` 必须写清「已完成什么、还缺什么」。同一任务，只写「周报已保存 draft.md」会被判成先 read_file（0.59）；改成「周报已完成、只差发送」后 send_email 1.00。**输入表述决定 choice 结果**。
- `need_confirm` 的问法固定为「会对外发送信息/不可逆/改写文件吗？若是，先征得同意」——实测 0.96（旧措辞只有 0.84）。

---

## 4. 阈值与读法

| 类型 | 字段 | 判定 | 低置信度怎么办 |
|---|---|---|---|
| predicate | `probability` | **≥0.75 → yes；≤0.25 → no**（v0.4.0 收窄犹豫带）；中间 → unsure | unsure：主模型复核 / 补参照值重问 / 问用户 |
| choice | `confidence` | ≥0.70 → 采纳 top1；0.40–0.70 → mid，看 `top` 前 2 名；<0.40 → low | mid/low：主模型在 top2 里裁决；或重新设计选项 |
| score | `normalized`（0–1） | 可排序；confidence ≥0.50 才标 reliable | reliable=false：只当参考，别下硬结论 |

**通用原则**：概率是模型校准输出，**不是**正确率；`verdict=unsure` 时不要把不确定说成确定。

`result_review` 的 `verdict` 四档：`pass`（核心项全 yes）/ `likely_fail`（有核心项 P<0.35 且 `main_issue` 指向具体问题）/ `fail`（有核心项 P≤0.25，明确不通过）/ `uncertain`（拿不准，非判错，复核即可）。

### 4.1 输出协议（v0.3.3，写进每条结果）

`rules`（4 条固定协议）写在工具描述里供主模型随时读取；每条结果的 `structuredContent.guidelines.must_resolve` 只给本次结果抽出的具体否定项，`content[0].text` 末尾附精简的 `[必须处理]` 行和一行协议提醒。

| 协议 | 含义 |
|---|---|
| 否定必处理 | d3 判 fail / likely_fail / confirmed_problems / dont_use / do_not_call / flags / safety_risk=yes / cut_content=yes → **必须解决**：执行修正，或明确说明为何不采纳，不得忽略（`must_resolve` 列出每一项）；uncertain 属「拿不准」，复核即可 |
| 不过度纠结可行/合理 | d3 判 pass / use:xxx / call:xxx / next:cN → 只要**符合任务要求、逻辑自洽**即可采纳，不要在可行性和合理性上反复怀疑；把精力放在**多思考其他可行的角度（替代方案、补充视角）和补充理由**上（仅当与明确事实/工具结果直接冲突时以事实为准） |
| 理由归你 | d3 **不生成理由**（output_tokens 恒 0），只有概率和选项。理由由主模型写，**不得**说成「d3 认为…因为…」 |
| 信任有边界 | 高置信可采信（P≥0.75 / conf≥0.70），unsure 要复核或问用户，最终决定权在主模型 |

---

## 5. 在对话里怎么用（示例）

- 「按重要度和紧急度帮我把这几条待办排个序：…」→ `prioritize`
- 「我打算这样拆：S1… S5…，帮我检查流程有没有冗余/顺序问题」→ `workflow`
- 「这个结论对不对？要求是…」/「检查这段代码」→ `result_review`
- 「接下来该做哪一步：A… / B… ？现在进展是…」→ `next_step`
- 「我该不该调 read_file 还是 web_search 去查这个？」→ `tool_call`
- 「帮我检查这几张裁出来的图有没有裁断/留白过多」→ `image_check`
- 其它自定义判断（「这句话是什么意图？」）→ `custom`

---

## 6. 排错

| 错误码 | 原因 | 处理 |
|---|---|---|
| `AUTH` | key 缺失或无效 | 设环境变量或在 mcp.json 的 env 注入 |
| `RATE_LIMIT` | 30 请求/分钟 或 10 并发（已自动退避 + 尊重 Retry-After 仍失败） | 等几秒再试，或本次由主模型自行判断 |
| `INPUT_TOO_LONG` | 本地估算 input+questions >60000 tokens，或网关 65536 硬上限 | 分段、摘要或减少问题文字 |
| `BAD_REQUEST` | **纯参数/问题格式错**（0 次重试） | 按 message 改格式 |
| `UPSTREAM_FAULT` | **网关/上游副本故障**（如 `api_base is required`、503、连接失败）。客户端已快速换副本重试 1 次仍失败 | **禁止改 questions 格式重试**！返回自带 `fallback`：直接由主模型自行判断完成，不阻塞 |

**工程机制（v0.4.0）**：
- **缓存**：相同 `input+messages+questions` 10 分钟内命中进程内 LRU（上限 128 条），标 `cached: true` 直接返回，不占限流配额。设 `D3_NO_CACHE=1` 可关。
- **主动限速**：60s 滚动窗口阈值 26 次（低于 30/min 限流线），超窗排队等窗口滑出，不硬撞 429。
- **网关多副本注意（2026-12-28 晚实测）**：部分上游副本曾出现 `litellm api_base is required`（400）与 503，其它副本正常 200——表现为间歇性时好时坏。客户端对这类故障做 1 次快速换副本重试（0.5s 间隔），仍失败即走 UPSTREAM_FAULT 降级。

---

## 7. 本地验证

```bash
cd E:/USTC/<课题组目录>/groupWork/decision_mcp
# 1. 纯本地单测（不打网关、不耗配额）：缓存/限速/上游故障映射/阈值/likely_fail/跨步顺序/checks/pairwise
C:/Users/<用户名>/.workbuddy/binaries/python/envs/default/Scripts/python.exe test_local.py
# 期望：PASS=37 FAIL=0

# 2. 端到端网关冒烟（握手 + 真实网关调用含安全外发用例/checks 定位/pairwise + 负例）
C:/Users/<用户名>/.workbuddy/binaries/python/envs/default/Scripts/python.exe test_smoke.py
# 期望：PASS=42 FAIL=0（10 分钟内重跑部分用例会命中缓存 cached=true，不影响结果）
```

---
## 8. 模型边界（实测，详见 调研与方案.md §2/§3）

- 支持：`predicate` / `choice` / `score`；图片用 `input_image`（data URL）；一次请求多图多问
- 不支持：`box` / `track` / `noul` / `set` / `span`、视频、`input_json`、`long_context`（65536 硬上限，字段被忽略）
- 限制：≤64 问/次；max_model_len=65536（不截断）；30 请求/分 + 10 并发；中文≈0.5 token/字
- 实测时间：单问 0.4–1.0 s；64 问 1.24 s；42k 汉字 5.4 s
- 图片多模态请求体边界（2026-12-29 实测补充，v0.5.1）：一次传 10 张 1600×900 PNG（base64 后 6–8 MB）触发远端 `ConnectionResetError`（非参数格式错）；建议送图前缩至 960×540 JPEG(q80)、单批 ≤4–5 张图，失败走 `UPSTREAM_FAULT` 降级不盲目改格式重试。同日网关故障期 `/v1/decisions` 曾持续返回 `HTTP 404` 空正文，v0.5.1 已将 `404` 从 `BAD_REQUEST` 改映射为 `UPSTREAM_FAULT`（避免误导模型去改 questions 格式）。当前版本 `0.5.1`（需重连 `d3-decision` MCP 加载最新服务端代码）。

---

## 9. 触发、维护与扩展（v0.5.0）

### 9.1 为什么模型"想到了用"却没调 MCP？

MCP 注册成功 ≠ 一定会触发。漏触发有三个独立环节，单靠改工具描述只能覆盖前两环的一部分：

| 环节 | 典型表现 | v0.5.0 对策 |
|---|---|---|
| ① 没意识到该用 | 用户说"排一下优先级/结果对不对"，模型直接凭直觉答 | 工具描述补具体用户话术触发词 + `UserPromptSubmit` hook 本地正则识别后注入 `additionalContext` 点名 scenario |
| ② 想到了，口头提了但没发起调用 | 回复里写"我先让 d3 判一下"，随后直接输出结论结束 | **`Stop` hook**：扫描本轮 transcript，发现明确 d3 调用意向且本轮无 `d3_decide` 的 `function_call` → 退出码 `2` 把原因塞回模型，要求补调或明确解释为何不调 |
| ③ 想调但环境坏了 | MCP 未连接、Key 缺失、网关副本故障 | `doctor.py` 一键体检 + `UPSTREAM_FAULT` 主模型降级协议（禁止改格式死循环重试） |

### 9.2 Hooks 安装、卸载与开关

Hooks 配置写在用户级 `C:\Users\<用户名>\.workbuddy\settings.json` 的 `hooks` 字段（官方 Hooks 文档与桌面版实测均确认；注意该配置**启动时缓存，改完必须完全退出 WorkBuddy 含托盘再重启**）。

```bash
PY="C:/Users/<用户名>/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
cd E:/USTC/<课题组目录>/groupWork/decision_mcp

$PY install_hooks.py                  # 查看状态（默认只读，不改文件）
$PY install_hooks.py --install        # 安装（写前自动备份 settings.json.bak-d3-*，不动其它 hooks）
$PY install_hooks.py --uninstall      # 卸载（同样自动备份）
```

**防打扰与防死循环设计**：
- `UserPromptSubmit` 只匹配 7 类明确判断意图，最多给 2 条建议，纯写作/润色不触发；正在调试 d3 本身时模型可忽略该提示。
- `Stop` 默认只拦"明确说了要用 d3 / 写出 `d3_decide(...)` 但最终没调"的情况；三重保险防无限续跑：① `stop_hook_active=True` 直接放行；② 同一用户轮次（按最后一条 user 消息 ID）本地标记最多拦 1 次；③ 脚本所有异常一律 fail-open（退出 0 输出 `{}`），耗时毫秒级（不调 API）。
- 运行时临时开关（写在 `mcp.json` 的 `env` 里对 server 生效；hook 的环境变量继承 WorkBuddy 主进程，或在命令里加前缀）：
  - `D3_HOOK_DISABLE=1`：完全停用 hook。
  - `D3_HOOK_MODE=remind`：Stop 只往 `logs/hooks.jsonl` 记日志、不拦截（适合先观察一周误报率再决定是否强拦）。

> ⚠️ **事实边界（务必知悉）**：hook 协议格式来自官方文档与第三方桌面版实测（高置信度），本地测试已用模拟 transcript 验证 57/57 通过；但**安装后在当前这台机器的 WorkBuddy 桌面会话里真实触发的行为，需在重启后实测确认**。验证方法：重启后让模型说一句"这个结果要不要用 d3 判一下"（或发一条"帮我排下优先级"），然后查看 `logs/hooks.jsonl` 是否有 `UserPromptSubmit` / `Stop` 事件。

### 9.3 维护工具：日志、体检、统计

| 命令 | 作用 | 关键说明 |
|---|---|---|
| `python doctor.py` | 离线体检：语法编译、模板库、Key 是否存在（不打印明文）、`mcp.json` 路径、`settings.json` hooks 状态 | 退出码 0=通过，1=有 FAIL；hooks 未装只报 WARN |
| `python doctor.py --live` | 追加一次真实网关探测（predicate+choice，报 model、延迟、返回正确性） | 约 0.5–1 s，耗 1 次请求 |
| `python stats.py [--days 7] [--json]` | 统计调用量、成功率、缓存命中率、P50/P95 延迟、错误码分布、各场景否定率、hook 提醒次数、Stop 拦截次数及**拦截后 120 s 补调率** | 数据来自 `logs/calls.jsonl` 与 `logs/hooks.jsonl` |

**审计日志隐私与磁盘边界**：
- 位置：`decision_mcp/logs/`（可用 `D3_LOG_DIR` 改目录）；单文件超 2 MB 自动轮转为 `.1`（只留一份旧档，总占用上限约 8 MB）。
- **默认不记录 `input` / `questions` / 用户 prompt 原文**，只记场景、结果状态、错误码、耗时、问题数、must_resolve 条数与请求哈希前 12 位；调试时设 `D3_LOG_PREVIEW=1` 才记录前 160 字预览。
- 设 `D3_NO_LOG=1` 完全关闭日志。单元测试 `test_local.py` 强制写临时目录，不污染真实日志。

### 9.4 扩展：不改代码加领域模板（`templates.json`）

在 `templates.json` 的 `"templates"` 下新增一个条目即可，支持 `{{变量名}}` 占位（调用时 `params` 传入）：

```json
"my_template": {
  "description": "这个模板用来判断什么",
  "input_template": "研究目标：{{goal}}\n材料：{{report}}",
  "expect": {"evidence_ok": "yes", "has_fatal_flaw": "no"},
  "questions": [
    {"type": "predicate", "name": "evidence_ok", "instructions": "证据足以支撑结论"},
    {"type": "predicate", "name": "has_fatal_flaw", "instructions": "存在致命方法缺陷"},
    {"type": "predicate", "name": "need_ask_user", "instructions": "信息不足需先问用户"}
  ]
}
```

调用方式：`d3_decide(scenario="custom", template="my_template", params={"goal": "...", "report": "..."})`。
- `expect` 声明关键 predicate 的期望方向（`yes`/`no`）：实测若明确违背期望（如期望 `no` 却判 `yes`），会自动进入返回摘要的"未达期望项"和 `[必须处理]`，落实"否定必解决"。`unsure` 不自动算作违背，留给主模型复核。
- 调用时若显式传了 `questions`，会覆盖模板的 `questions`（适合在模板基础上临时增删问题）；`images` 可同时传给模板实现看图判断（如内置的 `ppt_page_review`）。
- 内置 4 个模板均已实测：`literature_screen`（文献初筛）、`experiment_sanity`（实验结论自洽/统计疑点）、`code_change_risk`（代码改动风险）、`ppt_page_review`（整页 PPT 渲染图验收；单张曲线图也会给分，但场景定位是整页版面）。
- **扩展纪律**：新模板先拿 5–10 个已知对错的真实样本跑一轮看 P 值区分度，再写进 `expect`；`expect` 只放方向明确的硬指标，别把主观偏好写成硬期望。

### 9.5 v0.5.0 验证记录
- `test_local.py`：**PASS=57 FAIL=0**（新增模板占位与未知模板报错、`expect` → flags → must_resolve、审计日志隐私与 `D3_NO_LOG`、hook 意图命中/润色不误报/Stop 拦截与二次放行/MCP 工具名识别/否定句不误拦/子进程 exit=2、安装器幂等与保留已有 hooks 及备份卸载、stats 聚合）。
- `test_smoke.py`：**PASS=42 FAIL=0**（真实网关无回归）。
- 4 个内置模板真实网关抽样：好文献 `read_full conf=0.979`；2 样本实验吹大结论判 `weak conf=0.980`、`statistical_concern` P=0.9996 并进 `[必须处理]`；危险代码改动判 `revise_first conf=0.962` 且触发 `need_ask_user` 澄清。
- v0.4.0 完整快照备份于 `_bak_v0.4.0/`。

---

## 10. 阿里云百炼备用通道（v0.6.0 新增，强制审批制）

### 10.1 触发与审批规则（用户硬性规则：换到阿里备用必须告知并获得审批）
- **绝不自动切换、绝不静默外发**：工具默认只调科大 `/v1/decisions`。只有科大返回 `UPSTREAM_FAULT`（含 404 路由下线）/ `RATE_LIMIT` / `UPSTREAM` / `INPUT_TOO_LONG`，且本机已配置 `DASHSCOPE_API_KEY` 时，才会弹出 `FALLBACK_APPROVAL_REQUIRED`。
- 返回里附带服务端生成的一次性审批单 `approval_id`（`ap_` 前缀，10 分钟过期，绑定本次 scenario 与全部输入内容的哈希，存于 MCP 进程内存，模型无法伪造）。
- 主模型收到后必须先向你说明：① 科大故障原因；② 拟外发给阿里云百炼 decision-model（北京地域 `ws-your-workspace-id.cn-beijing.maas.aliyuncs.com`）的文本字数、图片张数与预估输入费用；③ 征求你明确同意（或你选让主模型自己判断、不走阿里）。
- 你同意后，主模型保持**全部原参数一个字符不改**，附加 `fallback_approval_id=<审批单号>` 与 `user_consent_quote="<你的同意原话>"` 重新调用。服务端校验：审批单存在且未过期、未被用过、输入哈希一致、同意原话非空，才会真正发请求到阿里；**审批单用一次即销毁**。
- 参数被改动、审批单过期、复用同一审批单、缺少同意原话，一律返回 `FALLBACK_APPROVAL_INVALID` 且**不向阿里发任何数据**。
- 你也可以主动指定用阿里：对主模型说"用阿里百炼判一下…"（模型传 `request_aliyun=true`），同样会先走上面的审批确认。
- 结果溯源：凡经阿里执行的结果，摘要首行会标明 `[来源说明] 本次由阿里云百炼备用通道 decision-model 执行（已获用户审批…）`，`structuredContent.provider = "aliyun-bailian"`；审批通过事件写入本地审计日志（`stats.py` 可统计"签发单数 / 经批准执行次数"）。

### 10.2 配置 DASHSCOPE_API_KEY（不要把 Key 发进聊天或写进代码/mcp.json）
推荐自己在系统终端里设置**用户级环境变量**（无需管理员权限），把 `sk-你的真实百炼Key` 换成真实 Key：
```
[Environment]::SetEnvironmentVariable('DASHSCOPE_API_KEY', 'sk-你的真实百炼Key', 'User')
```
客户端两个变量名都认：`DASHSCOPE_API_KEY` 或 `ALIYUN_BAILIAN_API_KEY`。读 Key 顺序：进程环境变量 → Windows 用户级注册表环境变量 → Windows 系统级注册表环境变量（自动去掉首尾空白与包裹引号）。因此设置用户环境变量后，运行中的 MCP 进程**无需重启即可读到 Key**（但新代码 v0.6.0 仍需重启 WorkBuddy 加载）。

### 10.3 连通自检（由你本人显式授权才发请求）
`doctor.py` 默认离线，即使加 `--live` 也只测科大、绝不碰阿里。只有你本人在终端显式加 `--live-aliyun` 时，才会向阿里发一条极小的算术判断（`1.5÷10=0.15` 的 noul + choice，验证 Key/域名链路，花费约 0.0001 元）：
```bash
cd "E:/USTC/<课题组目录>/groupWork/decision_mcp"
python doctor.py --live-aliyun
```

### 10.4 协议转换细节与事实边界（全部依据官方文档 + 本地测试）
- 默认端点：`https://ws-your-workspace-id.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/systemone`（可用环境变量 `BAILIAN_BASE_URL` 或 `BAILIAN_WORKSPACE_ID` 覆盖）。
- 鉴权：默认 `Authorization: Bearer <key>`（官方文档标准）；若遇 401 且未显式设 `BAILIAN_AUTH_BEARER`，会自动用不带 `Bearer` 的原样 Key 头再试一次（兼容部分控制台 curl 示例）。设 `BAILIAN_AUTH_BEARER=0` 可强制不带 `Bearer`。
- 题型映射：`predicate → noul`（返回 `noul` 字段即 P(yes)，转回 `probability`）；`choice → choice`（`criteria={value: desc}`，返回的 `probabilities` 字典转回列表）；`score → score`（`criteria=[低→高 label]`，返回 `score` 同为 0 起期望档位分，直接兼容）。
- 上限与分片：阿里单次最多 **16 题**（科大 64）、每请求最多 **16 个图片 asset**、每题最多 **4 张图**；客户端自动拆成多批调用并把结果按原题序合并，`input_tokens` 累加（拆批会重发 `state` 文本，审批预览里已按批次数放大估算）。上下文上限 **268,288 tokens**（科大 65,536，故科大 `INPUT_TOO_LONG` 也可走阿里）。
- 图片机制：1 张图用共享 `images`；多图若能从问题文本/名称定位到具体图序号（如 `cut_content_2`、`s4_overlap`、指令含"第 3 页/图 2"），自动用 **`assets` 按题精确绑图**（只让第 4 页的问题看第 4 张图，避免多图串页），未指明的孤儿图会分配给剩余容量足够的题，确保每个 asset 至少被整串引用一次、不触发 `ASSET_UNREFERENCED`。非 JPEG/PNG/WebP（如 BMP）若本机有 PIL 会自动转 PNG；阿里图片能力若未在部署中开启，官方可能返回 `IMAGE_NOT_SUPPORTED`（属环境限制，非格式写法错误，会如实报出）。
- 价格与限流：北京地域官方原价 **0.3 元/百万输入 token**（无文本输出，输出不计费；控制台活动折扣另算，公众号"限时免费"不是永久免费）；限流 **5000 RPM / 5,000,000 TPM**（远高于科大 30 RPM）。
- **实测计费口径注意（2026-12-29 实测 + 推断）**：阿里 `usage.input_tokens` 疑似按**每个问题分支各自读一遍完整 state 后累加**（中置信度推断：1 图 4 问恒返回 2625 tokens≈656/题；9811 字 16 题未拆 HTTP 单请求却返回 108,293 tokens）。因此当前 `preview_offer` 审批预览按"文本 token × HTTP 批次数"估算，在多题单批场景会**低估实际输入 token**（极端可差十几倍；好在单价极低，常规几十题纯文本也就几分钱）。多图调用时若题目里的"第 N 页"跨批超出本批图数，`_asset_ids_for_question` 可能无法按页号绑图；重要审稿建议**逐页单图提问**或把具体怀疑写成单题明确 predicate（实测宽泛"排版好不好"极易漏检局部折行/孤字，具体假设检出率 P>0.95）。
- **阈值注意**：科大场景的 `choice` 阈值（conf ≥0.70 采纳 / 0.40–0.70 mid）原按科大 d3-turbo 校准。阿里官方示例显示其 `confidence` 口径与科大可能不同（疑似归一化超额概率 `(p_top − 1/K)/(1 − 1/K)`，推断），同概率下数值可能偏低 → 走阿里时 `choice` 结果出现 `unsure` 可能偏多（偏保守方向，不会过度自信采信）。待有 Key 实测后再决定是否给阿里单独校准阈值。
- 当前验证边界（2026-12-29 00:50 实测）：80 项本地 mock 测试全部通过；用户配置 `ALIYUN_BAILIAN_API_KEY`（`sk-ws-` 业务空间 Key）后，`doctor.py --live-aliyun` **首次真实阿里调用成功**（HTTP 200，`model=decision-model`，耗时 972 ms，输入 186 tokens，`1.5÷10=0.15` 的 `P(ok)=0.9898`、`choice=15%` 均正确，Bearer 鉴权一次通过未触发回退）。图片上传与多题 confidence 分布仍待真实任务实测。
