# d3-decision MCP

> 给 AI Agent 用的「决策闸门」：把"要不要调工具 / 结果是否可信 / 下一步走哪条 / 排版有没有问题"交给专用 decision 模型判断，并用 Hooks 解决"模型想到了却没真正触发"的问题；主通道故障时，凭用户一次性审批切换备用通道。
>
> 版本：**v0.6.0** · 协议：MCP (`stdio`，工具名 `d3_decide`) · Python ≥ 3.10（实测 3.13）· 运行时零第三方依赖（纯标准库）
>
> 配置说明：本仓库**不暴露任何具体环境变量名或真实端点标识**，统一以 `<……变量>` 占位描述；源码中只使用通用变量名，密钥与端点由使用方自行配置。

---

## 1. 针对的场景（解决什么问题）

| 场景 | 典型痛点 | 本工具的解法 |
|---|---|---|
| **① Agent「想到但没触发」** | 主模型在思考里说"应该用 d3 判断一下"，最终却没发出工具调用，决策闸门形同虚设 | `UserPromptSubmit` Hook 默认无条件注入提醒（模型自主调用）；`Stop` Hook 检查本轮是否"明说要用 d3 却无 `d3_decide` 调用"，命中则 `exit 2` 把反馈打回给模型 |
| **② 主模型自评不可信** | 让同一个模型判断自己的输出是否合格，容易过度自信、漏掉计算/逻辑矛盾 | `result_review(checks=[...])` 把待证伪的**具体假设**逐条送决策模型，输出 `probability` 与 `[必须处理]` 清单 |
| **③ 高频判断有固定套路** | 文献初筛、实验合理性、代码改动风险、PPT 排版审稿每次都要重写题干 | 8 个内置 `scenario` + `templates.json` 领域模板（`literature_screen` / `experiment_sanity` / `code_change_risk` / `ppt_page_review`），改模板即可扩展，无需改代码 |
| **④ 决策服务单点故障** | 主网关 404 / 全平台 `unhealthy` 时，任务直接卡死或主模型被迫硬猜 | 主通道出现 `UPSTREAM_FAULT / RATE_LIMIT / INPUT_TOO_LONG` 时生成**一次性审批单**，经用户明确批准后走兼容备用通道；**绝不静默外发** |
| **⑤ 判断过程需要可追溯、可复盘** | 决策结果散落在聊天记录里，无法统计调用量、故障率、备用通道使用情况 | JSONL 审计（默认只记输入 hash，不记原文）+ `stats.py` 按 provider / 审批统计；2 MB 自动轮转 |

**实测用法经验（2026-12-29 PPT 审稿）**：宽泛问"这页有没有重叠 / 排版好不好"时，17 页全部给了 `keep`（漏掉编号折行、孤字换行）；改成具体假设（如"圆徽里 01 是否被折成 0 上 1 下"）后，同一问题检出概率达 **0.95–0.99**。因此本工具最适合**具体假设证伪**，不适合当"好不好看"的泛化扫描器。

---

## 2. 满足的功能（v0.7.0）

### 2.1 单一 MCP 工具 `d3_decide`

| `scenario` | 用途 |
|---|---|
| `should_decide` | 当前问题是否值得调用决策模型 |
| `tool_call` | 是否需要调工具、选哪个、要不要用户确认 |
| `workflow` | 步骤划分、必要性、顺序冲突检测 |
| `result_review` | 结果正确性/自洽性/达标度，支持 `checks=[...]` 多假设证伪 |
| `next_step` | 下一步动作建议 |
| `prioritize` | 优先级排序（score / pairwise） |
| `image_check` | 图片裁剪质检（本地路径数组，支持 `image_mode`） |
| `custom` | 任意 `predicate / choice / score` 组合，或加载 `templates.json` 模板（`template` + `params` + `expect`）；多图自动加「图k：」编号标签 |

- `expect` 声明某项期望值（如 `yes` / `no`），实际违背时自动进入 `flags` 与 `[必须处理]`。
- 拒绝 `box / track` 等当前网关不支持的题型；`custom` 单请求最多 64 问、16 张图。
- **图片安全与可控压缩（v0.7.0）**：`image_mode=auto|original|compress`（默认 `auto` 仅 >1.5MB 或 >2048px 才压，`compress` 强制缩到 `image_max_side`）+ `image_max_side`（256–4096，默认 1568），由模型决定是否压缩；三种模式都强制文件头魔数白名单（PNG/JPEG/WebP/BMP/GIF/TIFF）+ Pillow 实解码 + 像素上限校验，伪装 `.png` 的非图片或 PDF 直接拒绝不外发，返回附 `image_info` 与摘要回执说明是否真的压了。
- **动态超时预算（v0.7.0）**：`timeout_budget_s`（5–600 秒，默认总上限 180s）由模型按题数/图数/文本量预估合适的总墙钟截止时间；限流排队、重试退避、单次 socket 超时都受同一 `deadline` 约束，超预算返回 `TIMEOUT_BUDGET` 且不自动触发备用外发。

### 2.2 触发 Hooks（`hooks/d3_hook.py` + `install_hooks.py`）

- `UserPromptSubmit`：默认无条件注入 `additionalContext`，要求模型自主调用 `d3_decide`（重点覆盖工具判断 `tool_call` 与结果复核 `result_review`），正则命中场景作附加提示；设 `D3_HOOK_ALWAYS=0` 退回纯正则模式。
- `Stop`：只扫描**当前轮**（最后一条 user message 之后）的 transcript，若 assistant 明确说要用 d3 但无 `type="function_call"` 的 `d3_decide` 调用，返回 `exit 2` + stderr 反馈。
- 防死循环：`stop_hook_active` 保护、每轮本地标记最多触发 1 次、异常一律 fail-open。
- 运行时开关（变量名以源码读取项为准）：**Hook 停用开关** `=1` 停用；**Hook 模式开关** `=remind` 只记日志不拦截。
- `install_hooks.py --install / --uninstall / --status [--settings PATH]`：幂等安装，改前自动备份 `settings.json`。

### 2.3 备用通道与强制审批闸

- 触发条件：主通道返回 `UPSTREAM_FAULT`（含 404 路由下线）/ `UPSTREAM` / `RATE_LIMIT` / `INPUT_TOO_LONG`，**且**本机已配置备用通道密钥；或调用方主动传 `request_aliyun=true`。
- 服务端返回 `FALLBACK_APPROVAL_REQUIRED` + 审批单 `approval_id`（`ap_` + 24 hex，TTL 600 s，绑定 `scenario` 与输入 JSON 指纹 SHA256-12），并附本地计算的外发预览（字数/图数/题数/HTTP 批次数与含图费用估算）。**此阶段零字节外发**。
- 执行条件（v0.7.0 状态机）：原业务参数一字不改（`timeout_budget_s` 执行预算除外）+ `fallback_approval_id` + `user_consent_quote`（真实同意原话，≥2 字且非 `yes/true` 占位）。**只有备用调用成功返回才消费作废审批单**；网络超时/限流/上游故障/预算超时未成功失败时保留审批单，可直接沿用原单与原 quote 重试（返回 `approval_retryable` 等字段）；缺 quote 或参数篡改被拒也不毁原单。**防滥用仍封顶**：同单最多尝试 3 次、不越过 10 分钟 TTL，成功后复用或过期一律 `FALLBACK_APPROVAL_INVALID` 且零外发。
- 审批单哈希与元数据原子落盘到日志目录 `aliyun_approvals.json`（**不存原文、图片或同意原话**），重启 server 不丢未过期审批单，崩溃遗留的 `inflight` 锁自动释放。
- 备用结果标注 `provider="aliyun-bailian"`，摘要首行写明来源、HTTP 批次数与输入 token 数，避免把备用通道结果误当主通道结果。
- 适配器实现：`bailian_client.py`（运行时零三方依赖，图片头估算尺寸可用 Pillow）；16 题/请求自动分片并按原始题下标合并；单图走 `images`，多图走 `assets` 按题绑图（只认 `图k/第k页/第k张` 等明确图号，**不把「第2个步骤」当图号**；孤儿图不硬塞给无关题，未指图题单独走共享 `images` 批）；401 自动回退试一次不带 Bearer。

### 2.4 运维与自检

| 脚本 | 作用 |
|---|---|
| `doctor.py` | 离线配置体检；`--live` 只测主通道、**不碰备用通道**；仅显式 `--live-aliyun` 才发最小算术题验证备用连通 |
| `stats.py` | 审计统计（provider 分布、成功率、审批签发/执行次数；待审批不计入失败率） |
| `audit.py` | JSONL 审计；默认不记原文只记输入 hash，2 MB 轮转；**日志开关变量** `=1` 可关，**日志预览开关变量** `=1` 才记预览 |
| `test_local.py` | **124 项**离线 mock 测试（审批闸、分片、绑图、图片魔数与压缩、预览校准、动态超时、故障映射等），全程不打真实网络 |
| `test_smoke.py` | 真实网关端到端冒烟测试（握手、场景、负例），会消耗实际请求 |

---

## 3. 优点（设计取舍与实测）

1. **安全边界写进服务端，不靠提示词自觉**：审批闸在 `server.py` 内强制执行，模型无法自行构造有效 `approval_id`，也不允许拿一次审批无限重发；审批待决/拒绝均零外发。
2. **轻依赖、可审计**：纯文本判断与审批逻辑只用 Python 标准库；仅在传入 `images` 时用 Pillow 做安全实解码与缩放压缩（未装 Pillow 时传图会收到明确 `BAD_REQUEST` 提示，不会静默崩进程），方便部署在受限环境。
3. **故障判定与格式错误分离**：把网关侧 404 空正文映射为 `UPSTREAM_FAULT` 而非 `BAD_REQUEST`，明确提示"禁止改 questions 格式反复重试"，避免无效重试放大故障。
4. **可溯源、可统计**：每次调用留审计记录，备用通道结果在摘要首行显式标注来源与 token 数。
5. **实测性能（2026-12-29，真实接口）**：
   - 备用连通测试：`model=decision-model`，**972 ms**，186 input tokens，算术判断 `P(ok)=0.9898`、选择题 `15%` 均正确（高置信度，来自 `doctor.py --live-aliyun` 实测）。
   - PPT 全量评审补跑：**44 次调用全成功、25.9 s**，总输入约 17 万 tokens（原价 0.3 元/百万输入 token 计约 ¥0.05）；P4 方案终审 `pass`，6 条假问题假设 `confirmed_problems = 0`。
   - 本地离线回归：**124/124 PASS**。
   - 审批与超时韧性（v0.7.0）：网络抖动不再烧掉一张用户批准过的审批单，重启 MCP 也不丢单；`timeout_budget_s` 把最坏等待从约 334s 收紧到模型设定的预算内。
6. **已知边界（不藏坑）**：
   - 主通道 `choice` 阈值（0.70 / 0.40）按 d3-turbo 校准；备用通道 confidence 口径可能不同，出现 `unsure` 偏多属偏保守方向，迁移时需按实测重新校准。
   - 审批单防滥用上限仍在：同单最多尝试 3 次且 TTL 10 分钟；`user_consent_quote` 服务端只校验非空与哈希绑定，无法密码学独立证明这就是用户原话，仍依赖模型遵守「先问用户」纪律与审计日志留痕。
   - 备用侧费用预览（v0.7.0 已修正）：按「Σ每题分支 `1.7×state_tokens + 1.5×question_tokens`」校准文本（经 3 组真实 usage 验证误差 <1%），图片 token 按尺寸 `ceil(w/28)×ceil(h/28)` 估算；**仍是经验校准值而非账单承诺**，多题分支计费本身较贵，费用随题数近似线性增长。
   - v0.7.0 新增的审批容错/图片压缩/动态截止时间逻辑已通过本地 mock 回归，但在真实备用接口上的端到端重试验证尚未跑（需用户显式授权后再测）。
   - 重要视觉审稿建议把问题写具体（明确 `图k` + 具体假设，或逐页单图提问）；`prioritize` 等排序判断对 `items` 描述的措辞侧重较敏感。

---

## 4. 怎么迁移到别的机器 / 别的环境

### 4.1 五步迁移清单

**Step 1 · 放置源码**
```bash
git clone <本仓库地址> <PROJECT_ROOT>/decision_mcp   # 任意目录，无需安装依赖
cd <PROJECT_ROOT>/decision_mcp
```
要求 Python ≥ 3.10，标准库即可（如需处理非 JPEG/PNG/WebP 图片转码，可选装 Pillow）。

**Step 2 · 配置主通道变量**

| 配置项（占位） | 作用 |
|---|---|
| `<主通道密钥变量>` | 主通道 API Key；不要把 Key 写进代码或聊天 |
| `<主通道端点变量>` | 主通道端点，默认指向兼容 `/v1/decisions` 的服务；**换任意兼容端点只需改这一项** |
| `<缓存开关变量>=1` / `<日志开关变量>=1` | 关闭结果缓存 / 关闭审计落盘 |
| `<日志目录变量>` | 自定义审计日志目录（默认 `<项目>/logs`） |
| `<日志预览开关变量>=1` | 允许审计记录输入文本预览（默认只记 hash） |
| `<模板路径变量>` | 覆盖 `templates.json` 路径（调试扩展时用） |

配置方式：在客户端 MCP 条目的变量配置里注入，或在系统终端设置用户级变量。**具体变量名以源码中对应的读取项为准**（本仓库有意不写死具体名称，方便换环境时统一改名）。`d3_client.py` 的读 Key 顺序为：进程变量 → 当前用户注册表 → 系统注册表；改完**无需重启已运行的 MCP 进程即可读到 Key**（但首次加载新代码仍需重启客户端）。

**Step 3 · 注册 MCP 到客户端**

编辑客户端的 `mcp.json`（WorkBuddy 路径为 `C:\Users\<用户名>\.workbuddy\mcp.json`），在 `mcpServers` 下加一项（JSON 中路径用正斜杠）：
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
> 改 `mcp.json` 后需**完全退出客户端（含托盘）再重启**，在连接器管理里对 `d3-decision` 点「信任」并启用，然后**新开一个会话**（旧会话不会注入新工具列表）。

**Step 4 · 安装触发 Hooks（可选但推荐）**
```bash
python install_hooks.py --install       # 幂等，自动备份 ~/.workbuddy/settings.json
python install_hooks.py --status        # 查看状态
```
> Hooks 配置在客户端启动时缓存，装完同样要**完全重启**才生效。若不装 Hooks，工具本身仍可用，只是少了"想到没调"的兜底提醒。

**Step 5 · 验收**
```bash
python test_local.py        # 80/80 PASS（离线，不发任何网络请求）
python doctor.py            # 离线体检；--live 额外测一次主通道（不碰备用通道）
python stats.py             # 查看审计统计
```

### 4.2 迁移时启用备用通道 / 换业务空间

发布版已将业务空间 ID 脱敏为占位符 `ws-your-workspace-id`，因此**必须显式配置**：

| 配置项（占位） | 作用 |
|---|---|
| `<备用通道密钥变量>` | 备用通道 API Key；源码自动去首尾空白与包裹引号，进程变量 → 注册表依次读取 |
| `<业务空间变量>` | 业务空间 ID（例如 `ws-你的空间ID`），覆盖默认占位符 |
| `<备用基址变量>` | 直接指定 OpenAI 兼容基址，优先级高于 workspace 拼接 |
| `<地域主机变量>` | 地域主机，默认 `cn-beijing` |
| `<备用端点变量>` | 直接指定 `/systemone` 完整 URL |
| `<鉴权头开关变量>=0` | 强制不带 `Bearer ` 头（默认带，401 时自动回退试一次裸 Key） |

验证（**只有你自己显式加参数才外发**）：
```bash
python doctor.py --live-aliyun
```
审批策略与费用提醒见 §2.3 与 §3 第 6 条；换空间/换账号后建议重新跑一次该命令确认鉴权与图片权限。

### 4.3 迁移到别的场景 / 别的客户端

- **加场景**：编辑 `templates.json` 增补模板（`input_template`、`questions`、`expect`），无需改任何 `.py`。
- **换客户端**：`server.py` 是标准 MCP `stdio` JSON-RPC（`initialize` / `tools/list` / `tools/call`），任何支持 MCP stdio 的客户端都能挂；hooks 与 `doctor.py` 里的 `~/.workbuddy/` 路径为 WorkBuddy 约定，换客户端时可忽略。
- **换主模型服务**：只需把 `<主通道端点变量>` 指向兼容 `/v1/decisions` 的端点；若返回结构不同，改 `d3_client.py` 中响应解析即可，审批/审计/分片逻辑无需动。
- **换变量名**：所有配置读取集中在 `d3_client.py` / `bailian_client.py` / `audit.py` / `scenarios.py` / `hooks/d3_hook.py` 的 `os.environ.get(...)` 处；统一替换这些字符串即可全局改名，测试里对应同步。

### 4.4 迁移验收表

- [ ] `python test_local.py` → `PASS=124 FAIL=0`
- [ ] `python doctor.py` → 无 `fail`（hooks 两项 `warn` 表示未装，属正常可选项）
- [ ] `mcp.json` 中 `command` 指向真实存在的 Python，`args[0]` 指向真实存在的 `server.py`
- [ ] 完全重启客户端、信任并启用 `d3-decision`、**新开会话**
- [ ] （可选）`python install_hooks.py --status` 显示两项已安装
- [ ] （可选，需用户本人授权）`python doctor.py --live` 与 `--live-aliyun` 连通正常

---

## 5. 目录结构

```text
server.py            MCP 主入口、8 场景分发、备用审批单闸
scenarios.py         场景构建/结果塑形/摘要（8 scenario + custom 模板）
d3_client.py         主通道客户端（端点/Key/缓存/错误分类）
bailian_client.py    备用通道客户端（分片、assets 绑图、结果对齐）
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

> 发布说明：本仓库为脱敏版本，已移除 `logs/`（审计记录与审批原话）、`_bak_*` 历史备份、本机绝对路径中的个人/课题组标识，以及所有具体环境变量名；`使用说明.md`、`调研与方案.md` 中的 `<用户名>`、`<课题组目录>`、`ws-your-workspace-id` 与各 `<……变量>` 为占位符，迁移时按 §4 回填。详细使用与排障见 [`使用说明.md`](使用说明.md)。

---

## 6. 可复制的 vibecoding 提示词

把下面整段交给 AI，即可在当前仓库基础上复现、改造或迁移这套决策闸门；提示词本身不含任何具体环境变量名、真实端点或密钥。

```text
# 任务：复现 / 迁移 d3-decision MCP 决策闸门

## 角色与目标
你是一名严谨的 Python 工程师，负责维护或迁移一个给 AI Agent 使用的「决策闸门」MCP 服务。
核心目标：把"要不要调工具、结果是否可信、下一步走哪条、视觉/文本假设是否成立"交给独立 decision 模型判断；
同时解决两个工程问题：① 主模型"想到要用却没真正调用"；② 主通道故障时不能静默把数据转发给第三方。

## 硬性技术约束
- Python ≥ 3.10，文本与审批逻辑只用标准库（图片安全解码/缩放用 Pillow，缺 Pillow 时传图须返回清晰 ValueError/BAD_REQUEST），不引入 requests / pydantic / fastmcp。
- 协议：MCP stdio JSON-RPC（initialize / tools/list / tools/call），对外只暴露一个工具 d3_decide。
- 所有配置项一律使用通用变量名，以 <主通道密钥变量> / <主通道端点变量> / <备用通道密钥变量> /
  <业务空间变量> / <日志目录变量> 等占位描述；禁止在代码注释、文档、README 或示例中写死具体环境变量名、
  真实内网端点、业务空间 ID、用户名或个人路径。密钥绝不落盘、绝不打印明文、绝不写进聊天。

## 必须实现的 8 个 scenario
should_decide / tool_call / workflow / result_review / next_step / prioritize / image_check / custom。
其中 result_review 必须支持 checks=[具体假设] 多假设证伪，输出 probability 与 [必须处理] 清单；
custom 支持 predicate / choice / score 与 templates.json 模板（template + params + expect），
expect 声明的期望被违背时自动进入 flags 与 must_resolve。

## 触发 Hooks（防止"想到没调"）
- UserPromptSubmit：默认无条件注入 additionalContext 要求模型自主调用 d3_decide（D3_HOOK_ALWAYS=0 退回正则模式）。
- Stop：只扫描当前轮（最后一条 user message 之后）的 transcript；若 assistant 明确说要用 d3，
  却没有 type="function_call" 的 d3_decide 调用，返回 exit 2 + stderr 打回反馈。
- 防死循环：stop_hook_active 保护、每轮本地标记最多触发 1 次、异常一律 fail-open；
  提供 --install / --uninstall / --status 幂等安装器，改前自动备份 settings.json；
  提供停用开关与"只记日志不拦截"模式开关。

## 图片安全、可控压缩与动态截止时间
- image_check / custom 传 images 支持 image_mode=auto|original|compress（默认 auto，由模型决定是否压缩）
  与 image_max_side（256–4096，默认 1568）；三种模式都强制文件头魔数白名单与 Pillow 实解码校验，
  非图片文件（含改名成 .png 的文本或 PDF）一律拒绝外发；custom 多图插入「图k：」标签并返回 image_info。
- 支持可选 timeout_budget_s（5–600 秒，默认总上限 180s）：限流等待、重试退避与单次超时共享同一
  monotonic 绝对 deadline，超预算抛 TIMEOUT_BUDGET（不改格式重试，也不自动触发备用外发）。

## 备用通道与强制审批闸（安全边界写进服务端，不靠提示词自觉）
- 只有在主通道返回 UPSTREAM_FAULT（含 404 空正文，须映射为 UPSTREAM_FAULT 而非 BAD_REQUEST，
  并明确禁止改格式重试）/ UPSTREAM / RATE_LIMIT / INPUT_TOO_LONG，且已配置备用密钥时，
  才签发审批单 FALLBACK_APPROVAL_REQUIRED；调用方主动请求走备用时同样先审批。
- 审批单：ap_ + 24 hex，TTL 600 s，绑定 scenario 与输入 JSON 指纹（SHA256 摘要）；
  元数据持久化到日志目录 JSON（只存哈希与状态，不落原文/图片/同意原话），重启后恢复未过期单并复位 inflight 锁。
- 审批阶段零字节外发，只返回本地计算的外发预览：HTTP 批次数取真实分批计划长度，输入 token 按
  「Σ每题分支 (1.7×state_tokens + 1.5×question_tokens)」校准估算并纳入图片 token，给出总价估算。
- 执行条件：原业务参数一字不改（timeout_budget_s 不参与业务哈希）+ fallback_approval_id + user_consent_quote
  （用户真实同意原话，≥2 字且非 yes/true 占位）。只有备用调用成功才标记 consumed 消费审批单；
  网络/超时/限流未成功失败不消耗审批单、返回 approval_retryable 允许原单重试；缺 quote 或篡改被拒也不毁单；
  同单最多尝试 3 次防无限重发。篡改、过期、成功后再复用一律 FALLBACK_APPROVAL_INVALID 且零外发。
- 备用结果必须在摘要首行标注 provider 与 token 数，不得伪装成主通道结果。

## 备用协议适配要点
- 题型映射：predicate → noul（noul 转 probability）；choice → choice（criteria 为 {值: 描述}，
  返回 probabilities 字典转列表）；score → score（0 起期望档位分）。
- 16 题/请求自动分片并合并（按原始下标回填答案）、累加 input_tokens；单图走 images，多图走 assets 按题绑图，
  图号匹配只认「图k / 第k页 / 第k张 / page k」等明确图号，不得把「第2个步骤」误当图2；
  孤儿图不硬塞给无关题，未指图题分流到共享 images 批次；保证被发送 asset 均被整串引用、每请求 ≤16 asset、每题 ≤4 图。
- 鉴权默认 Bearer，遇 401 自动回退试一次不带 Bearer；可重试错误按官方 error_code 白名单判断。
- 视觉审稿重要经验：优先写具体到图号的具体假设，或逐页单图提问。

## 审计与运维
- JSONL 审计：默认只记输入 hash 不记原文，2 MB 轮转，提供关闭开关与调试预览开关；
  测试必须写入独立临时目录，不污染真实审计。
- doctor.py 默认与 --live 均不碰备用通道，只有显式 --live-aliyun 才发最小算术题验证连通。
- stats.py 按 provider 与审批统计，待审批不计入失败率。

## 测试与验收（全部离线，不打真实网络）
- 提供 ≥120 项 mock 测试，覆盖审批闸（签发/执行/篡改/过期/成功后复用/缺同意原话不毁单/网络失败原单重试/重启恢复/3 次封顶/落盘无原文）、
  图片魔数白名单与 auto/original/compress 三档、custom 图k 标签、非图序号不误绑与孤儿图策略、预览按题分支估算、
  timeout_budget_s 截止行为、分片与合并、404 故障映射、hooks 意图识别与防死循环、审计隐私等。
- 验收命令：python test_local.py（PASS=124 FAIL=0）、python doctor.py（在本机已按文档配置好通用变量时无 fail）、
  python install_hooks.py --status；在线连通测试须由用户本人显式授权后单独执行。
- 交付前扫描：不得残留真实密钥、审批单号、用户同意原话、具体环境变量名、个人信息或历史备份目录。

## 使用纪律（写进文档）
- d3 适合"具体假设证伪"，不适合当"排版好不好 / 有没有问题"的宽泛扫描器
  （实测宽泛提问 17 页全漏，具体假设检出率 0.95–0.99）。
- 任何数据外发前必须先向用户说明故障原因、外发内容与预估费用并取得明确同意；不得伪造同意原话。
- 文档必须写清楚：针对场景、满足功能、设计优点与已知边界、五步迁移清单、环境变量占位表、验收表。
```
