# d3-decision MCP

> 给 AI Agent 用的「决策闸门」：把"要不要调工具 / 结果是否可信 / 下一步走哪条 / 排版有没有问题"交给专用 decision 模型判断，并用 Hooks 解决"模型想到了却没真正触发"的问题；主通道故障时，凭用户一次性审批切换阿里云百炼备用通道。
>
> 版本：**v0.6.0** · 协议：MCP (`stdio`，工具名 `d3_decide`) · Python ≥ 3.10（实测 3.13）· 运行时零第三方依赖（纯标准库）

---

## 1. 针对的场景（解决什么问题）

| 场景 | 典型痛点 | 本工具的解法 |
|---|---|---|
| **① Agent「想到但没触发」** | 主模型在思考里说"应该用 d3 判断一下"，最终却没发出工具调用，决策闸门形同虚设 | `UserPromptSubmit` Hook 本地识别意图并注入提醒；`Stop` Hook 检查本轮是否"明说要用 d3 却无 `d3_decide` 调用"，命中则 `exit 2` 把反馈打回给模型 |
| **② 主模型自评不可信** | 让同一个模型判断自己的输出是否合格，容易过度自信、漏掉计算/逻辑矛盾 | `result_review(checks=[...])` 把待证伪的**具体假设**逐条送决策模型，输出 `probability` 与 `[必须处理]` 清单 |
| **③ 组内高频判断有固定套路** | 文献初筛、实验合理性、代码改动风险、PPT 排版审稿每次都要重写题干 | 8 个内置 `scenario` + `templates.json` 领域模板（`literature_screen` / `experiment_sanity` / `code_change_risk` / `ppt_page_review`），改模板即可扩展，无需改代码 |
| **④ 决策服务单点故障** | 主网关 404 / 全平台 `unhealthy` 时，任务直接卡死或主模型被迫硬猜 | `UPSTREAM_FAULT / RATE_LIMIT / INPUT_TOO_LONG` 时生成**一次性审批单**，经用户明确批准后走阿里云百炼 `decision-model`；**绝不静默外发** |
| **⑤ 判断过程需要可追溯、可复盘** | 决策结果散落在聊天记录里，无法统计调用量、故障率、备用通道使用情况 | JSONL 审计（默认只记输入 hash，不记原文）+ `stats.py` 按 provider / 审批统计；2 MB 自动轮转 |

**实测用法经验（2026-12-29 PPT 审稿）**：宽泛问"这页有没有重叠 / 排版好不好"时，17 页全部给了 `keep`（漏掉编号折行、孤字换行）；改成具体假设（如"圆徽里 01 是否被折成 0 上 1 下"）后，同一问题检出概率达 **0.95–0.99**。因此本工具最适合**具体假设证伪**，不适合当"好不好看"的泛化扫描器。

---

## 2. 满足的功能（v0.6.0）

### 2.1 单一 MCP 工具 `d3_decide`

| `scenario` | 用途 |
|---|---|
| `should_decide` | 当前问题是否值得调用决策模型 |
| `tool_call` | 是否需要调工具、选哪个、要不要用户确认 |
| `workflow` | 步骤划分、必要性、顺序冲突检测 |
| `result_review` | 结果正确性/自洽性/达标度，支持 `checks=[...]` 多假设证伪 |
| `next_step` | 下一步动作建议 |
| `prioritize` | 优先级排序（score / pairwise） |
| `image_check` | 图片裁剪质检（本地路径数组） |
| `custom` | 任意 `predicate / choice / score` 组合，或加载 `templates.json` 模板（`template` + `params` + `expect`） |

- `expect` 声明某项期望值（如 `yes` / `no`），实际违背时自动进入 `flags` 与 `[必须处理]`。
- 拒绝 `box / track` 等当前网关不支持的题型；`custom` 单请求最多 64 问、16 张图。

### 2.2 触发 Hooks（`hooks/d3_hook.py` + `install_hooks.py`）

- `UserPromptSubmit`：本地正则识别决策意图 → 注入 `additionalContext` 提醒调用。
- `Stop`：只扫描**当前轮**（最后一条 user message 之后）的 transcript，若 assistant 明确说要用 d3 但无 `type="function_call"` 的 `d3_decide` 调用，返回 `exit 2` + stderr 反馈。
- 防死循环：`stop_hook_active` 保护、每轮本地标记最多触发 1 次、异常一律 fail-open。
- 运行时开关：`D3_HOOK_DISABLE=1` 停用；`D3_HOOK_MODE=remind` 只记日志不拦截。
- `install_hooks.py --install / --uninstall / --status [--settings PATH]`：幂等安装，改前自动备份 `settings.json`。

### 2.3 阿里云百炼灾备与强制审批闸

- 触发条件：科大通道返回 `UPSTREAM_FAULT`（含 404 路由下线）/ `UPSTREAM` / `RATE_LIMIT` / `INPUT_TOO_LONG`，**且**本机已配置百炼 Key；或调用方主动传 `request_aliyun=true`。
- 服务端返回 `FALLBACK_APPROVAL_REQUIRED` + 一次性 `approval_id`（`ap_` + 24 hex，TTL 600 s，绑定 `scenario` 与输入 JSON 指纹 SHA256-12），并附本地计算的外发预览（字数/图数/题数/费用估算）。**此阶段零字节外发**。
- 执行条件：业务参数一字不改 + 出示 `fallback_approval_id` + `user_consent_quote`（用户在对话中真实同意的原话，≥2 字且非 `yes/true` 占位）。审批单**先 pop 再校验**，出示即作废；输入被改、过期、复用均返回 `FALLBACK_APPROVAL_INVALID` 且零外发。
- 阿里结果标注 `provider="aliyun-bailian"`，摘要首行写明来源、HTTP 批次数与输入 token 数，避免把备用通道结果误当主通道结果。
- 阿里侧实现：纯标准库 `bailian_client.py`；16 题/请求自动分片；单图走 `images`，多图走 `assets` 按题绑图；401 自动回退试一次不带 Bearer；按官方 `error_code` 白名单判断可重试错误。

### 2.4 运维与自检

| 脚本 | 作用 |
|---|---|
| `doctor.py` | 离线配置体检；`--live` 只测科大、**不碰阿里**；仅显式 `--live-aliyun` 才发最小算术题验证阿里连通 |
| `stats.py` | 审计统计（provider 分布、成功率、审批签发/执行次数；待审批不计入失败率） |
| `audit.py` | JSONL 审计；默认不记原文只记输入 hash，2 MB 轮转，`D3_NO_LOG=1` 可关，`D3_LOG_PREVIEW=1` 才记预览 |
| `test_local.py` | **80 项**离线 mock 测试（审批闸、分片、绑图、故障映射等），全程不打真实网络 |
| `test_smoke.py` | 真实网关端到端冒烟测试（握手、场景、负例），会消耗实际请求 |

---

## 3. 优点（设计取舍与实测）

1. **安全边界写进服务端，不靠提示词自觉**：审批闸在 `server.py` 内强制执行，模型无法自行构造有效 `approval_id`，也不允许拿一次审批无限重发；审批待决/拒绝均零外发。
2. **零第三方依赖、单文件可审计**：除可选 PIL（图片转码）外只用 Python 标准库，方便部署在离线或受限环境。
3. **故障判定与格式错误分离**：把网关侧 404 空正文映射为 `UPSTREAM_FAULT` 而非 `BAD_REQUEST`，明确提示"禁止改 questions 格式反复重试"，避免无效重试放大故障。
4. **可溯源、可统计**：每次调用留审计记录，备用通道结果在摘要首行显式标注来源与 token 数。
5. **实测性能（2026-12-29，真实接口）**：
   - 阿里连通测试：`model=decision-model`，**972 ms**，186 input tokens，算术判断 `P(ok)=0.9898`、选择题 `15%` 均正确（高置信度，来自 `doctor.py --live-aliyun` 实测）。
   - PPT 全量评审补跑：**44 次调用全成功、25.9 s**，总输入约 17 万 tokens（原价 0.3 元/百万输入 token 计约 ¥0.05）；P4 方案终审 `pass`，6 条假问题假设 `confirmed_problems = 0`。
   - 本地回归：**80/80 PASS**。
6. **已知边界（不藏坑）**：
   - 科大 `choice` 阈值（0.70 / 0.40）按 d3-turbo 校准；阿里 confidence 口径可能不同，备用通道出现 `unsure` 偏多属偏保守方向，迁移时需按实测重新校准。
   - 审批单存在 MCP 进程内存里，**重启 server 即失效**，需重新申请。
   - 阿里 `usage.input_tokens` 疑似按"每个问题分支各自读一遍完整输入后累加"（中置信度推断：1 图 4 问恒返回 2625 tokens；9811 字 16 题单 HTTP 请求返回 108,293 tokens），因此 `preview_offer` 的纯文本估算在多题单批时会低估，单价虽低但要有预期。
   - 多图 `assets` 按"本批图片序号"匹配题干里的"第 N 页"，跨批页码可能错绑；重要视觉审稿建议**逐页单图提问**。

---

## 4. 怎么迁移到别的机器 / 别的环境

### 4.1 五步迁移清单

**Step 1 · 放置源码**
```bash
git clone <本仓库地址> <PROJECT_ROOT>/decision_mcp   # 任意目录，无需安装依赖
cd <PROJECT_ROOT>/decision_mcp
```
要求 Python ≥ 3.10，标准库即可（如需处理非 JPEG/PNG/WebP 图片转码，可选装 Pillow）。

**Step 2 · 配置主通道环境变量**

| 变量 | 作用 |
|---|---|
| `USTC_API_KEY` 或 `USTC_LLM_API_KEY` | 主通道 API Key（优先读前者；不要把 Key 写进代码或聊天） |
| `D3_DECISIONS_URL` | 主通道端点，默认 `https://api.llm.ustc.edu.cn/v1/decisions`；**换任意兼容端点只需改这一项** |
| `D3_NO_CACHE=1` / `D3_NO_LOG=1` | 关闭结果缓存 / 关闭审计落盘 |
| `D3_LOG_DIR` | 自定义审计日志目录（默认 `<项目>/logs`） |
| `D3_LOG_PREVIEW=1` | 允许审计记录输入文本预览（默认只记 hash） |

Windows 用户级设置示例（PowerShell）：
```powershell
[Environment]::SetEnvironmentVariable('USTC_LLM_API_KEY', 'sk-你的主通道Key', 'User')
```
`d3_client.py` 读 Key 顺序：进程环境变量 → HKCU\Environment → HKLM 注册表环境变量；改完**无需重启已运行的 MCP 进程即可读到 Key**。

**Step 3 · 注册 MCP 到 WorkBuddy**

编辑 `C:\Users\<用户名>\.workbuddy\mcp.json`，在 `mcpServers` 下加一项（JSON 中路径用正斜杠）：
```json
{
  "mcpServers": {
    "d3-decision": {
      "type": "stdio",
      "command": "<你的Python解释器绝对路径>/python.exe",
      "args": ["<PROJECT_ROOT>/decision_mcp/server.py"]
    }
  }
}
```
> 改 `mcp.json` 后需**完全退出 WorkBuddy（含托盘）再重启**，在连接器管理里对 `d3-decision` 点「信任」并启用，然后**新开一个会话**（旧会话不会注入新工具列表）。

**Step 4 · 安装触发 Hooks（可选但推荐）**
```bash
python install_hooks.py --install       # 幂等，自动备份 ~/.workbuddy/settings.json
python install_hooks.py --status        # 查看状态
```
> Hooks 配置在 WorkBuddy 启动时缓存，装完同样要**完全重启**才生效。若不装 Hooks，工具本身仍可用，只是少了"想到没调"的兜底提醒。

**Step 5 · 验收**
```bash
python test_local.py        # 80/80 PASS（离线，不发任何网络请求）
python doctor.py            # 离线体检；--live 额外测一次主通道（不碰阿里）
python stats.py             # 查看审计统计
```

### 4.2 迁移时换用阿里云百炼备用 / 换业务空间

发布版已把真实业务空间 ID 脱敏为占位符 `ws-your-workspace-id`，因此**必须显式配置**：

| 变量 | 作用 |
|---|---|
| `DASHSCOPE_API_KEY` 或 `ALIYUN_BAILIAN_API_KEY` | 百炼 API Key；两者都认，自动去首尾空白/引号，进程 env → 注册表依次读取 |
| `BAILIAN_WORKSPACE_ID` | 业务空间 ID（例如 `ws-你的空间ID`），覆盖默认占位符 |
| `BAILIAN_BASE_URL` | 直接指定 OpenAI 兼容基址，优先级高于 workspace 拼接 |
| `BAILIAN_REGION_HOST` | 地域主机，默认 `cn-beijing` |
| `BAILIAN_SYSTEMONE_URL` | 直接指定 `/systemone` 完整 URL |
| `BAILIAN_AUTH_BEARER=0` | 强制不带 `Bearer ` 头（默认带，401 时自动回退试一次裸 Key） |

验证（**只有你自己显式加参数才外发**）：
```bash
python doctor.py --live-aliyun
```
审批策略与费用提醒见 §2.3 与 §3 第 6 条；换空间/换账号后建议重新跑一次该命令确认鉴权与图片权限。

### 4.3 迁移到别的场景 / 别的客户端

- **加场景**：编辑 `templates.json` 增补模板（`input_template`、`questions`、`expect`），无需改任何 `.py`。
- **换客户端**：`server.py` 是标准 MCP `stdio` JSON-RPC（`initialize` / `tools/list` / `tools/call`），任何支持 MCP stdio 的客户端都能挂；hooks 与 `doctor.py` 里的 `~/.workbuddy/` 路径为 WorkBuddy 约定，换客户端时可忽略。
- **换主模型服务**：只需设置 `D3_DECISIONS_URL` 指向兼容 `/v1/decisions` 的端点；若返回结构不同，改 `d3_client.py` 中响应解析即可，审批/审计/分片逻辑无需动。

### 4.4 迁移验收表

- [ ] `python test_local.py` → `PASS=80 FAIL=0`
- [ ] `python doctor.py` → 无 `fail`（hooks 两项 `warn` 表示未装，属正常可选项）
- [ ] `mcp.json` 中 `command` 指向真实存在的 Python，`args[0]` 指向真实存在的 `server.py`
- [ ] 完全重启客户端、信任并启用 `d3-decision`、**新开会话**
- [ ] （可选）`python install_hooks.py --status` 显示两项已安装
- [ ] （可选，需用户本人授权）`python doctor.py --live` 与 `--live-aliyun` 连通正常

---

## 5. 目录结构

```text
server.py            MCP 主入口、8 场景分发、阿里审批单闸
scenarios.py         场景构建/结果塑形/摘要（8 scenario + custom 模板）
d3_client.py         主通道客户端（端点/Key/缓存/错误分类）
bailian_client.py    阿里云百炼备用客户端（分片、assets 绑图、结果对齐）
hooks/d3_hook.py     UserPromptSubmit / Stop 触发与防漏
install_hooks.py     Hooks 幂等安装/卸载
audit.py             JSONL 审计与轮转
stats.py             审计统计
doctor.py            离线体检 + 显式在线探测
templates.json       领域模板库（可直接扩展）
test_local.py        80 项离线 mock 测试
test_smoke.py        离线冒烟测试
使用说明.md           完整中文使用与排障手册
调研与方案.md         设计调研、协议核实与方案演进记录
.gitignore           排除 logs/、_bak_*/、__pycache__/ 等
```

> 发布说明：本仓库为脱敏版本，已移除 `logs/`（审计记录与审批原话）、`_bak_*` 历史备份与本机绝对路径中的个人/课题组标识；`使用说明.md`、`调研与方案.md` 中的 `<用户名>`、`<课题组目录>`、`ws-your-workspace-id` 为占位符，迁移时按 §4 回填。详细使用与排障见 [`使用说明.md`](使用说明.md)。
