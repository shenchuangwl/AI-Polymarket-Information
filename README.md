# AI-Polymarket-Information

**收集、整理、评估 Polymarket 策略信息的命令行工具，只读，不交易。**

它把分散在 X、Notion 和 GitHub 上的 Polymarket 策略信息，变成结构统一、来源可查、可以继续加工的本地资料库，并评估开源项目是否值得采用。命令是 `pm-info`，Python 包是 `pm_information`。

## 功能与边界

能做的事：

- **保存 X 帖子**：三个适配器输出同一种内容模型，并如实标注完整度。
  - `oembed`（默认，免密钥）：作者、日期和可能被截断的文字，完整度 `partial`。
  - `html`：解析你自己从浏览器保存的网页，保留标题、列表、引用帖、图片和视频的原始顺序，完整度 `full`。
  - `api`：调用 X 官方 API（需要令牌，按量计费），完整度 `full`。
- **检索与核对**：按关键词检索帖子（按周期参数化：5 分钟或 15 分钟涨跌市场），逐条检查链接能否打开。
- **写入 Notion**：固定的页面顺序，遵守接口限制，限速、续写、重复执行不新建页面；`--dry-run` 只输出将要发送的内容。
- **证据包**：把资料库里的每段文字变成带编号的证据；检查整合文档的每条结论都有出处、数字对得上。
- **策略路线归类**（A 配对成本到期套利、B 配对成本加提前退出、C 挂单做市与返佣）和**钱包地址清单**（`wallet_mentions.csv`）。
- **GitHub 开源项目检索与评估**：阶段 F 百分制初评和硬性门槛；阶段 G 的需求匹配、硬规则、恶意代码迹象、风险矩阵和推荐报告，每个得分带证据链接（固定到提交和行号）。

不做的事：

- 不交易：不下单、不签名、不接触私钥。
- 不抓取 X 网页，不自动登录，不绕过访问限制。完整内容只有三条合规途径：官方嵌入接口、你自己另存的网页、官方 API。
- 不克隆、不安装、不运行被评估的第三方项目，只通过 GitHub API 读取文件内容。评估结论是静态分析加 AI 复核，**没有人工确认，不能证明一个项目是安全的**。
- 不做策略、回测和实盘。

## 环境要求

- Python 3.11 及以上（在 3.12 上开发）；Linux 或 macOS。
- 运行依赖只有 `httpx` 和 `beautifulsoup4`。
- 能访问 `publish.x.com`、`api.github.com`、`api.osv.dev`（用到哪项功能才需要哪个）。

## 安装

```bash
git clone https://github.com/shenchuangwl/AI-Polymarket-Information.git
cd AI-Polymarket-Information
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/pm-info --version
```

下面的命令都假设已经激活这个环境（`source .venv/bin/activate`），或者把 `pm-info` 换成 `.venv/bin/pm-info`。

也可以从 [Releases](https://github.com/shenchuangwl/AI-Polymarket-Information/releases) 下载 wheel 后用 `pip install <文件名>.whl` 安装（发布之后补验）。

## 快速开始

```console
$ pm-info doctor
X 嵌入接口       可用       HTTP 200
GitHub API   可用       HTTP 200；已带令牌，本小时剩余 4330 次
OSV 漏洞库      可用       HTTP 200
Notion API   未配置      没有 NOTION_TOKEN：--to notion 只能用 --dry-run
X 官方 API     未配置      只有 --adapter api 和 x search 会用到
结论：必需的接口全部可用

$ pm-info x save "https://x.com/Polymarket/status/2022343906168623112?s=20"
https://x.com/Polymarket/status/2022343906168623112
状态：成功；完整度：partial（适配器 oembed）；内容：paragraph 1
已保存。保存位置：out/store/docs/2022343906168623112.md
```

输出默认写到当前目录下的 `out/`，可以用 `pm-info --out-dir 目录 <命令>` 换位置。

## 使用场景

仓库自带两个**自己构造的**样例网页（`tests/fixtures/`），下面的示例都用它们，输出来自真实运行。

### 1. 普通帖（默认适配器）

```bash
pm-info x save "https://x.com/<用户>/status/<编号>?s=20"
```

链接可以是 `x.com` 或 `twitter.com`，可以带 `?s=20` 之类的参数，都会统一成 `https://x.com/<用户>/status/<编号>`；同一编号只存一份。结果有五种状态：

| 状态 | 含义 | 退出码 |
|---|---|---|
| `ok` | 取到了内容 | 0 |
| `unavailable` | 作者限制了嵌入（接口返回 403），不重试 | 0 |
| `not_found` | 帖子不存在或已删除 | 0 |
| `not_a_post` | 地址不是单条帖子（话题、搜索、主页） | 0 |
| `error` | 接口返回了别的错误 | 4 |

默认适配器拿到的文字可能被截断；长文（Article）只会得到一个短链接。要完整内容，用下面的 HTML 适配器。

### 2. 带视频、带引用帖的帖子，以及长文（HTML 适配器）

先在浏览器里保存网页：

1. 用 Chrome 打开帖子，等内容全部加载完（长文要滚动到底，折叠的正文先点“显示更多”）。
2. 菜单 → 保存并分享 → 网页另存为，格式选 **“网页，单个文件 (.mhtml)”**（推荐）。
3. 也支持“网页，全部 (.html)”，以及在开发者工具里对帖子的 `<article>` 元素复制的 outerHTML（存成文本文件）。
4. “网页，仅 HTML”得到的是没有正文的空壳，工具会识别出来并提示换一种方式保存。

然后把文件交给工具：

```console
$ pm-info x save https://x.com/sample_user/status/1900000000000000002 --html tests/fixtures/sample_post.html
https://x.com/sample_user/status/1900000000000000002
状态：成功；完整度：full（适配器 html）；内容：embedded_post 1，image 1，paragraph 1，video 1
已保存。保存位置：out/store/docs/1900000000000000002.md

$ pm-info x save https://x.com/sample_user/status/1900000000000000001 --html tests/fixtures/sample_article.mhtml
https://x.com/sample_user/status/1900000000000000001
状态：成功；完整度：full（适配器 html）；内容：bulleted 2，embedded_post 1，heading2 2，image 1，numbered 2，paragraph 3，video 1
已保存。保存位置：out/store/docs/1900000000000000001.md
```

解析规则：

- 主帖按永久链接里的编号识别，不按显示名；别的作者的回帖不会混进来。同一作者紧跟着的回帖只在加 `--thread` 时并入。
- 长文的标题、二级标题、列表项、段落、图片、视频、引用帖按原文顺序保存；封面图单独记录。
- 引用帖是一个独立的子文档，它内部的文字、图片、视频都归它，留在原来的位置。
- 视频只产生视频块。网页里的视频只有浏览器内部地址，所以没有可下载地址，只记录编号和封面；封面图不会被当成图片保存。
- 提及、话题和链接是行内内容，不产生额外换行；图片地址统一成原图尺寸后去重。
- 遇到不认识的块，保留文字并写进告警，不会悄悄丢掉。

### 3. 批量链接与检查链接

链接清单是一个文本文件，每行一个地址，`#` 开头的行是注释。

```console
$ pm-info x verify-links examples/newstd_x_links_5min.txt
检查了 23 条链接：ok 23。结果表：out/x/verify_links.csv

$ pm-info x batch examples/newstd_x_links_5min.txt
```

`x verify-links` 只检查并输出 CSV；`x batch` 还会把每条帖子保存到本地资料库。部分条目出错时退出码为 4。

### 4. 关键词检索（5 分钟 / 15 分钟）

关键词按周期分组：`--timeframe 5m` 用 `polymarket crypto 5min`、`polymarket btc 5min`、`polymarket bitcoin 5min`；`--timeframe 15m` 用对应的 15min 关键词；`all`（默认）两组都查。也可以用 `--query` 自己指定。

- **有 `X_BEARER_TOKEN`**：调用官方“最近 7 天搜索”。执行前会打印预计费用，超过 `--max-cost-usd`（默认 1 美元）就拒绝执行。（没有令牌，这条路径未验证。）
- **没有令牌**：本工具不抓取网页。把你整理的帖子链接存成清单，工具逐条走官方嵌入接口，再按关键词过滤：

```console
$ pm-info x search --timeframe 5m
关键词：polymarket crypto 5min；polymarket btc 5min；polymarket bitcoin 5min
参数错误：没有 X_BEARER_TOKEN，无法调用官方搜索接口（本工具不抓取网页）。两种办法：
  1. 在 .env 里设置 X_BEARER_TOKEN（官方 API 按量计费，每读一条帖子约 0.005 美元）；
  2. 把你整理的帖子链接存成文本文件（每行一个），再运行：pm-info x search --links 链接清单.txt

$ pm-info x search --timeframe 5m --links examples/newstd_x_links_5min.txt
关键词：polymarket crypto 5min；polymarket btc 5min；polymarket bitcoin 5min
来源：链接清单（23 条，去重后 23 条帖子）→ 官方嵌入接口。能打开 23 条，命中关键词 14 条。
  polymarket crypto 5min：14 条
  polymarket btc 5min：10 条
  polymarket bitcoin 5min：10 条
结果表：out/x/search_results.csv；链接检查表：out/x/search_results_links_checked.csv
```

关键词里的每个词都要在帖子文字里出现才算命中，每个词可接受的写法在配置的 `[x.term_variants]` 里（例如 `5min` 接受 `5m`、`5-minute`、`5 分钟`，但不会把 `15min` 算进去）。嵌入接口给的文字可能被截断，所以“没命中”不等于帖子与关键词无关。

### 5. 写入 Notion

```bash
# 只看将要发送的内容（不需要令牌，不联网写入）。标准输出只有 JSON
pm-info x save <链接> --html <保存的网页> --to notion --dry-run > plan.json
# 真正写入：需要 NOTION_TOKEN 和 NOTION_PARENT_ID（没有令牌，这条路径未验证）
pm-info x save <链接> --html <保存的网页> --to notion
```

样例长文的 `--dry-run` 结果（真实运行）：1 个请求、25 个块，没有超限。

```json
{"dry_run": true, "notion_version": "2025-09-03", "summary": {"requests": 1, "blocks": 25, "by_type": {"paragraph": 6, "embed": 3, "divider": 2, "image": 2, "quote": 2, "heading_2": 2, "bulleted_list_item": 6, "numbered_list_item": 2}}, "problems": []}
```

- 页面顺序：原帖链接 → 原帖的嵌入块 → 分隔线 → 正文（按原顺序，引用帖留在原位）→ 分隔线 → 元数据（作者、发布时间、获取时间、完整度、告警）。
- 视频必须以视频的形式出现：有 mp4 地址用视频块；没有时用“嵌入原帖”的块，并附一句“视频，封面见原帖”。不会用封面图片代替视频。
- 每次请求最多 100 个子块，单段富文本最多 2000 字符，超出自动拆分；保留粗体、斜体和链接。
- 平均每秒不超过 3 次请求；遇到 429、529 按 `Retry-After` 等待；写入时遇到 5xx 或断线，先查询页面上已有的块数，确认没写进去才重发。
- 写入中断后重新执行会从没写的块继续；同一帖子重复执行不会产生第二个页面（本地记录在 `out/store/notion_state.json`）。
- `NOTION_PARENT_ID` 可以是页面，也可以是数据库（按数据源接口写入）。请选一个没有公开分享的位置。

### 6. 导入 Markdown、证据包与整合文档检查

```console
$ pm-info import md tests/fixtures/sample_note.md
created    md-1af77b43980f sample_note.md（7 个块，来源 https://example.org/notes/pair-cost）

$ pm-info evidence build
证据 18 条，来自 5 份资料。文件：out/evidence/evidence.jsonl
```

Markdown 文件开头可以写元数据（两行 `---` 之间，每行 `键: 值`）：`source`（原文网址）、`author`、`handle`、`date`、`title`。Notion 导出的页面、另存的官方文档段落、自己的笔记都可以这样导入。

`evidence.jsonl` 每行一条证据：

```json
{"id": "E-000001-003", "doc_id": "1900000000000000001", "source_url": "https://x.com/sample_user/status/1900000000000000001", "source_type": "x_article", "author": "sample_user", "published_at": "2026-03-02T09:30:00.000Z", "completeness": "full", "block_type": "bulleted", "snippet": "两侧平均成本合计低于 0.99"}
```

整合文档由你（或 AI）依据证据包来写，写法约定：

- 标题、空行、代码块、表头不检查；以 `> ` 开头的行是编者说明，不算结论。
- 其余每一行（段落、列表项、表格行）都是结论，必须带至少一个 `[E-…]` 编号。
- 结论里的数字必须能在所引的片段里找到。

```console
$ pm-info evidence check 整合文档.md
结论 2 条，引用 2 处，问题 0 个
引用检查通过：每条结论都有编号，编号都存在，数字都能在所引片段里找到
```

把 0.99 写成 0.95 再检查，会得到 `第 5 行：数字 0.95 在所引片段里找不到`，退出码 4。

### 7. 策略路线归类与钱包清单

```console
$ pm-info routes
A  A      样例长文：一个虚构的短周期配对思路
X  X      一条自己构造的普通帖： 带一张图、一个视频和一条引用帖。 引用帖的文字留在它自己
A  A、B    样例笔记：配对成本的算法
共 3 份资料。归类表：out/routes/routes.md

$ pm-info wallets export
钱包 1 个，出处 1 条。文件：out/wallets/wallet_mentions.csv
```

- 路线规则在 `routes.toml`（包内默认，可用配置覆盖）：每条规则是一个正则，命中计权重，得分达到阈值才归入。`X` 不是策略路线，用来放钱包线索、工具发布这类内容。归类表会列出每份资料命中的规则和原文片段。
- `wallet_mentions.csv` 的列：`wallet, source_url, source_type, author, published_at, context, first_seen_at`。只收 0x 开头的 40 位地址；交易哈希和已知合约地址不会混进来。这个文件可以直接交给 AI-Polymarket-Data 作为候选钱包清单。

### 8. GitHub 开源项目检索与评估

```bash
export GITHUB_TOKEN=...            # 只读令牌；也可以用 GITHUB_TOKEN="$(gh auth token)" 临时传入
pm-info github search --timeframe 5m [--seed-file 自己的候选池.csv]
pm-info github collect
pm-info github evaluate --timeframe 5m [--focus owner/repo] [--manual 复核.json]
pm-info github report [--baseline 上次的评分表.csv --baseline-label 2026-02-25]
```

2026-12-24 的一次真实运行（`--timeframe 5m`）：

```text
周期 5m；检索词 23 个；合并去重后候选 379 个（策略类 338，数据类 41）
采集 379 个仓库：archived 5，not_found 37，ok 337；有完整记录的 150 个；读了源码的 67 个
候选 379 个；完整记录 150 个；阶段 F 完整评分 150 个，未被门槛淘汰 138 个（A 26、B 15、C 32、D 65）
```

- **检索**：两组查询（策略类、数据获取类），与配置里的种子清单和 `--seed-file` 合并去重。策略类的检索词随周期变化（`polymarket 5m`、`polymarket crypto 5min`……）。改名的仓库会跟随跳转并记下原名；已归档、已返回 404 的会标出来；已归档的官方客户端会指出替代仓库。
- **采集**：只用 GitHub API 读元数据、文件树、README、许可证、依赖清单、CI 配置、最近的 CI 结论和少量源码文件，固定到一个提交。**不克隆、不安装、不运行。** 已采集的记录会复用，`--refresh` 强制重采。
- **阶段 F 初评**（满分 100）：功能匹配 35 + 活跃度 20 + 维护 15 + 许可证 15 + 测试 10 + 集成难度 5；A ≥ 80，B 70–79，C 60–69，D < 60。硬性门槛（已归档、没有许可证或与商用冲突、超过 365 天没更新、仓库里完全没有出现 Polymarket）命中任一条就淘汰并记录原因。
- **重点项目**：策略类取阶段 F 前 10 个、数据类前 5 个（可配置）。策略类另有一个前提：找得到 Polymarket 接口的证据，并且与所选周期的涨跌市场有关联（关联度 ≥ 0.5），否则会选出通用交易库。`--focus` 点名的仓库不论排名和门槛都会深评。
- **阶段 G 深评**：
  - 匹配分 = 100 × Σ(权重 × min(s / t, 1)) / Σ权重 × 置信系数。`s` 是证据强度（没有 0；只在描述或标签里 0.5；README 写出 0.75；有对应代码 0.9；代码和测试都有 1.0），必须项 `t = 0.82`，加分项 `t = 0.75`，置信系数 0.9–1.05。必须项覆盖率 ≥ 90% 且匹配分 ≥ 78 才进入推荐。
  - 硬规则 R-01 至 R-07：许可证、必须功能、180 天内有维护、可测试、技术栈、风控扩展点、没有未修复的高危漏洞（查询 OSV）。
  - 恶意代码迹象：依赖包在 OSV 有 `MAL-` 记录、安装钩子、依赖名与常用包高度相似、读取主目录或密钥文件、向外部地址发送、仓库很新但星标异常集中。确凿命中判 `fail`；疑似标为待复核，由人或 AI 读相关源码后用 `--manual` 给出结论和理由。
  - 风险矩阵（可能性 × 影响）、综合分（匹配 30、规则稳定度 20、工程成熟度 15、策略适配 20、集成成本 10、可观测性 5）和复核清单。全部硬规则都通过才会标“推荐”，有一条是 conditional 就最多“有条件推荐”。
- **输出**（`out/github/`）：`F-01_project_scores.csv`、`F-02_tech_stack.md`、`G-01_match_scores.csv`、`G-02_rule_results.csv`、`G-03_review.md`、`G-04_recommendation.md`、`G-05_risks.md`，以及 `projects/` 下每个重点项目的五段评估（基本信息、适合的路线、功能、开箱可用程度、部署建议）。

需求清单在 `requirements.toml`，可以换成自己的（见“配置与环境变量”）。

### 9. 兼容旧命令

```console
$ python x_to_notion/save_url.py "https://x.com/Polymarket/status/2022343906168623112?s=20"
https://x.com/Polymarket/status/2022343906168623112
状态：成功；完整度：partial（适配器 oembed）；内容：paragraph 1
已保存。保存位置：out/store/docs/2022343906168623112.md
```

要在仓库目录、已安装本项目的环境里运行。设置了 `NOTION_TOKEN` 和 `NOTION_PARENT_ID` 时会同时写入 Notion；其余参数原样传给 `pm-info x save`。

## 命令与参数

全局参数写在子命令前面：`--config 配置.toml`、`--out-dir 目录`、`--verbose`、`--version`。

| 命令 | 作用 |
|---|---|
| `pm-info doctor` | 检查 X 嵌入接口、GitHub、OSV、Notion（有令牌时）是否可用 |
| `pm-info x save 链接 [--html 文件] [--adapter oembed\|html\|api] [--thread] [--to local\|notion] [--dry-run]` | 保存一条帖子。默认 `oembed`；给了 `--html` 就用 `html`；`api` 会产生费用，只在明确写出时使用 |
| `pm-info x batch 清单.txt [--out 结果.csv]` | 按清单批量保存 |
| `pm-info x verify-links 清单.txt [--out 结果.csv]` | 逐条检查链接，输出 CSV |
| `pm-info x search [--query 词]… [--timeframe 5m\|15m\|all] [--links 清单] [--max-cost-usd N] [--max-results N]` | 关键词检索 |
| `pm-info import md 文件… [--source-url 网址] [--author …] [--handle …] [--published-at …]` | 导入本地 Markdown |
| `pm-info github search [--timeframe …] [--seed-file 文件]…` | 检索并合并候选 |
| `pm-info github collect [--refresh] [--limit N]` | 采集静态内容 |
| `pm-info github evaluate [--timeframe …] [--focus 仓库]… [--focus-file 文件] [--manual 复核.json] [--offline]` | 初评与深评 |
| `pm-info github report [--baseline 文件] [--baseline-label 名称] [--audit-notes 文件]` | 生成报告 |
| `pm-info evidence build [--out 文件]` / `evidence check 文档 [--evidence 文件]` | 证据包与引用检查 |
| `pm-info routes [--out 文件]` | 策略路线归类 |
| `pm-info wallets export [--out 文件]` | 钱包清单 |

退出码：`0` 成功；`1` 运行错误；`2` 参数错误或缺少前提（例如没有令牌、令牌被拒绝）；`3` 接口不可用（连不上、一直超时，或对方返回 429、5xx）；`4` 检查未通过或部分条目失败。

## 配置与环境变量

密钥只从环境变量或当前目录下的 `.env` 读取（每行 `KEY=VALUE`，已有的环境变量优先）。`.env` 已被 `.gitignore` 忽略；仓库里只有值为空的 `.env.example`。日志和错误信息里的密钥会被替换成 `***`。

| 变量 | 用途 | 不提供时 |
|---|---|---|
| `X_BEARER_TOKEN` | X 官方 API：`--adapter api` 和 `x search` | 用默认适配器和链接清单 |
| `NOTION_TOKEN`、`NOTION_PARENT_ID` | `--to notion` 真实写入 | 只能 `--dry-run` |
| `GITHUB_TOKEN` | GitHub API（只读） | 每小时只有 60 次请求，跑不完评估 |
| `PM_INFO_NO_DOTENV` | 设为 `1` 时不读取当前目录的 `.env`（只用环境变量）。想确认“没有令牌”时的行为、又不想动 `.env` 时用 | 照常读取 `.env` |

其余设置在 TOML 配置里。包内默认值是 `src/pm_information/defaults/config.toml`；自己的配置只写要改的键，示例见 `config/config.example.toml`：

```bash
pm-info --config my.toml x search --links 链接清单.txt
```

常用的键：`x.default_timeframe`、`x.keywords`、`x.term_variants`、`x.max_cost_usd`、`notion.version`、`github.per_query`、`github.key_strategy`、`github.key_data`、`github.key_min_relevance`、`github.seeds`、`wallets.exclude`。要换路线规则或评估需求，在配置里写：

```toml
[files]
routes = "my_routes.toml"
requirements = "my_requirements.toml"
```

`requirements.toml` 里每条需求是一个 `[[requirement]]` 表：`req_id, category, description, priority, weight, must_have, evidence_terms`。

## 输出文件与字段

| 位置 | 内容 |
|---|---|
| `out/store/docs/<编号>.json`、`.md` | 每条帖子或每份导入资料一份：结构化内容和便于阅读的 Markdown |
| `out/store/manifest.json` | 清单：地址、状态、适配器、完整度、内容哈希、保存时间 |
| `out/store/notion_state.json` | 帖子编号 → Notion 页面编号 → 内容哈希 → 已写块数 |
| `out/x/verify_links.csv`、`batch_results.csv` | `url, canonical_url, post_id, status, http_status, author, published_at, completeness, note, checked_at` |
| `out/x/search_results.csv` | `query, url, post_id, status, author, published_at, matched, matched_terms, excerpt, completeness, source, checked_at` |
| `out/evidence/evidence.jsonl` | `id, doc_id, source_url, source_type, author, published_at, completeness, block_type, snippet` |
| `out/routes/routes.md`、`routes.json` | 每份资料的主路线、全部路线、得分和依据 |
| `out/wallets/wallet_mentions.csv` | `wallet, source_url, source_type, author, published_at, context, first_seen_at` |
| `out/github/` | 候选清单、原始采集记录（`raw/`）、评估结果和报告（见上文） |

内容模型（`Document`）的主要字段：`doc_id`、`source_type`（`x_post` / `x_article` / `markdown`）、`url`、`status`、`adapter`、`completeness`（`full` / `partial`）、`title`、`author_name`、`author_handle`、`published_at`、`fetched_at`、`saved_at`、`cover`、`blocks`、`warnings`、`flags`、`source_sha256`。块的类型：`heading1/2/3`、`paragraph`、`bulleted`、`numbered`、`quote`、`code`、`image`、`video`、`gif`、`embedded_post`、`divider`、`unknown`。

## 复现验证（新标准：5 分钟）

`scripts/verify_newstd.py` 在真实接口上把主要流程跑一遍：检索词是 `polymarket crypto 5min` 和 `polymarket btc 5min`，GitHub 评估用 `--timeframe 5m`。

```bash
git clone https://github.com/shenchuangwl/AI-Polymarket-Information.git
cd AI-Polymarket-Information
python3 -m venv .venv && .venv/bin/python -m pip install -e ".[test]"
.venv/bin/python -m pytest                                  # 离线测试，不访问网络
GITHUB_TOKEN="$(gh auth token)" .venv/bin/python scripts/verify_newstd.py           # 全部步骤，约 10–20 分钟（取决于 GitHub 接口的速度）
.venv/bin/python scripts/verify_newstd.py --skip-github     # 不带令牌时：跳过 GitHub 步骤，约 1 分钟
```

脚本逐步打印结果，并把计数和状态写到 `out/verify_newstd/verify_newstd_summary.json`。一次完整运行的结果样例见 `examples/newstd_verify_summary.json`。帖子和仓库随时可能被删除或改名，所以数量会变化；判定标准是每一步都成功执行并有明确状态，不是数量与样例相同。

说明：X 的关键词检索没有令牌时走“链接清单”路径。`examples/newstd_x_links_5min.txt` 里的链接是 2026-12-24 用通用搜索引擎检索这两个关键词得到的，只含公开帖子的链接。

## 常见问题

- **为什么保存下来的文字不全？** 默认适配器用的是官方嵌入接口，长帖会被截断，长文只有一个短链接。按“使用场景 2”保存网页后用 `--html`。
- **视频为什么没有下载地址？** 浏览器保存的网页里只有内部地址（`blob:`）。只有官方 API 会给出 mp4 地址。
- **`unavailable` 是什么？** 作者限制了嵌入，接口返回 403。这是正常结果，不会重试；可以自己保存网页后用 `--html`。
- **官方 API 要花多少钱？** 按量计费，写作时每读一条帖子约 0.005 美元。`x search` 会先估算，超过上限拒绝执行。
- **评估结果能直接照着用吗？** 不能。它是静态证据加 AI 复核，用来缩小范围。要用哪个项目，先在隔离环境里自己读代码、核对依赖。
- **5 分钟和 15 分钟怎么切换？** `x search` 和 `github search/evaluate` 都有 `--timeframe 5m|15m|all`。

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| `接口不可用：… 无法连接`，退出码 3 | 网络或代理问题。先跑 `pm-info doctor`；检查 `HTTPS_PROXY` |
| `这个文件是“网页，仅 HTML”保存的空壳` | 换成“网页，单个文件 (.mhtml)”重新保存 |
| `文件里没有编号为 … 的帖子` | 链接和保存的网页不是同一条帖子 |
| `正文被折叠（显示更多）` 的告警 | 在浏览器里展开全文后重新保存 |
| GitHub 步骤很慢或提示额度用完 | 设置 `GITHUB_TOKEN`；额度用完时工具会按接口给的重置时间等待 |
| `有 N 个仓库采集失败（临时错误）`，退出码 4 | 这些仓库采集时遇到限速或 GitHub 服务端错误，记录标为 `error`，不参加评估。重新执行 `pm-info github collect`，只会重试这些仓库 |
| 保存网页后提示 `没有解析出任何正文或媒体`，完整度是 `partial` | X 的页面结构变了，或网页没有保存完整。重新保存再试；仍然不行说明解析规则需要更新 |
| `Notion 拒绝了令牌（HTTP 401）`，退出码 2 | `NOTION_TOKEN` 不对或已过期 |
| `Notion 暂时不可用` / `X 官方 API 返回 HTTP 5xx`，退出码 3 | 对方服务限速或故障，稍后重试。批量保存、链接检查和付费检索在出错前取到的结果都已写入输出目录 |
| `Notion 写入失败：HTTP 4xx` | 检查令牌，以及目标位置的“连接”里是否加了这个集成 |
| 写 Notion 中途断了 | 直接重新执行同一条命令，会从没写的块继续 |
| `evidence check` 报数字找不到 | 结论里的数字不在所引片段里：改引用、改数字，或把推导写成 `> ` 开头的编者说明 |

加 `--verbose` 可以看到调试日志（已脱敏）。

## 最佳实践

- 保存重要的帖子时先用默认适配器记下状态，再对长文和带视频的帖子补一份 `--html`；完整的版本不会被之后的截断版本覆盖。
- 链接清单里用注释写明来源和日期，方便以后复查。
- 整合文档里把事实、作者的说法和自己的推导分开写：帖子里自报的收益写成“作者称”，推导写成编者说明。
- 评估第三方项目只读不装。要试运行，用一次性的容器，不挂载主目录和 SSH 密钥，用专用的小额钱包。
- `out/` 里是你的运行数据，已被 `.gitignore` 忽略，不要提交。

## 维护者：发版步骤

版本号遵循语义化版本；标签是 `vX.Y.Z`（预发布 `vX.Y.Z-rc.N`）。平时把变更写进 `CHANGELOG.md` 的“未发布”章节（小标题固定为“新增功能 / 功能优化 / 问题修复 / 其他重要变更”）。

```bash
python scripts/release.py prepare 1.0.1        # 把“未发布”变成带日期的版本，并同步两处版本号
python scripts/release.py check v1.0.1
git add CHANGELOG.md pyproject.toml src/pm_information/__init__.py && git commit -m "chore(release): v1.0.1"
git push origin main                            # 等 CI 通过
gh workflow run release.yml --ref main -f version=1.0.1    # 预演：检查、测试、构建，不发布
git tag -a v1.0.1 -m "v1.0.1" && git push origin v1.0.1    # 推送标签后自动发布 Release
```

推送标签会触发 `.github/workflows/release.yml`：检查版本一致 → 跑 CI → 构建 wheel 和 sdist → 生成 `SHA256SUMS.txt` → 创建 Release（标题是标签名，正文首行是发布日期，其后是更新日志的对应章节）。已发布的标签和 Release 不修改、不删除；要修正就发新的补丁版本。修复用补丁号，兼容的新功能用次版本号，不兼容的改动用主版本号。（这一节的命令在首次发布之后补验。）

提交前运行 `python scripts/check_repo.py`：它检查暂存区里有没有密钥、本机路径、文档和数据文件。

## 免责声明

本项目只用于收集和整理公开信息，**不构成投资建议**。预测市场交易有亏损风险；帖子里的收益数字是作者自报的，未经核实。对第三方开源项目的评估是静态分析的结果，不能保证其安全或有效。使用 X、Notion、GitHub 的接口时请遵守各自的服务条款。

## 许可证

[MIT](LICENSE)
