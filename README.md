# AI-Polymarket-Information

**收集、整理、评估 Polymarket 策略信息的命令行工具，只读，不交易。**

它把分散在 X、Notion 和 GitHub 上的 Polymarket 策略信息，变成结构统一、来源可查、可以继续加工的本地资料库，并评估开源项目是否值得采用。命令是 `pm-info`，Python 包是 `pm_information`。

## 功能与边界

能做的事：

- **保存 X 帖子**：四个适配器输出同一种内容模型，并如实标注完整度。
  - `oembed`（默认，免密钥）：作者、日期和可能被截断的文字，完整度 `partial`。
  - `html`：解析你自己从浏览器保存的网页，保留标题、列表、引用帖、图片和视频的原始顺序，完整度 `full`。
  - `api`：调用 X 官方 API（需要令牌，按量计费），完整度 `full`。
  - `cli`（可选，默认不用）：通过本机已安装的第三方命令行工具，用你自己已登录的 X 会话读取，只读。
- **检索与核对**：按关键词检索帖子（按周期参数化：5 分钟或 15 分钟涨跌市场），逐条检查链接能否打开。来源有三种：自己整理的链接清单、官方 API、可选的本机会话后端。
- **定时采集与要点清单**（`pm-info x collect`，可选）：按检索词和账号采集最近的帖子，去重、去噪、归类、按互动排序，输出一份只含摘录和链接的清单。做法迁移自同一作者的开源项目 [x-hotspots-daily](https://github.com/shenchuangwl/x-hotspots-daily)。
- **写入 Notion**：固定的页面顺序，遵守接口限制，限速、续写、重复执行不新建页面；`--dry-run` 只输出将要发送的内容。
- **证据包**：把资料库里的每段文字变成带编号的证据；检查整合文档的每条结论都有出处、数字对得上。
- **策略路线归类**（A 配对成本到期套利、B 配对成本加提前退出、C 挂单做市与返佣）和**钱包地址清单**（`wallet_mentions.csv`）。
- **GitHub 开源项目检索与评估**：阶段 F 百分制初评和硬性门槛；阶段 G 的需求匹配、硬规则、恶意代码迹象、风险矩阵和推荐报告，每个得分带证据链接（固定到提交和行号）。

不做的事：

- 不交易：不下单、不签名、不接触私钥。
- 默认不使用任何登录会话：不抓取 X 网页，不自动登录，不绕过访问限制。默认的三条途径是官方嵌入接口、你自己另存的网页、官方 API。
- 有一条**可选、默认关闭**的途径会用到你自己已登录的 X 会话（见“使用场景 5”）。不选它，本工具不会查找或启动任何第三方工具，也不会读取任何登录信息。
- 任何途径下都不发帖、不点赞、不关注、不删除，不读私信、书签和首页时间线；不破解验证码，不换账号或代理来躲限流。遇到限流时：
  - 本机会话后端立刻停；钱包线索（`wallets export` 的联网查询）对限流的那个主机立刻停。
  - 官方嵌入接口、官方 API、Notion、GitHub 等一等再试：每一条最多请求 5 次（`http.max_retries` 加 1），每次按对方给的时间等，但最多等 60 秒（GitHub 是 120 秒）。对方要求等更久时不会等满，会提前再问。次数是按每一条算的，不是按整次运行：对方一直限流时，`x batch` 清单里的每一条都会这样试一遍。
  - `github collect` 这样试过一轮还是限流，或者每小时的额度用完了，会按对方给的时间等满（最多约 1 小时）再试一轮。
- 不克隆、不安装、不运行被评估的第三方项目，只通过 GitHub API 读取文件内容。评估结论是静态分析加 AI 复核，**没有人工确认，不能证明一个项目是安全的**。
- 不做策略、回测和实盘。

## 环境要求

- Python 3.11 及以上（在 3.12 上开发）；Linux 或 macOS。
- 运行依赖只有 `httpx` 和 `beautifulsoup4`。
- 能访问 `publish.x.com`、`api.github.com`、`api.osv.dev`（用到哪项功能才需要哪个）。
- 可选：要用“本机会话后端”时，本机要装有 OpenCLI 或 twitter-cli（可以再装 Agent Reach）。它们是第三方工具，不随本项目安装。

## 安装

```bash
git clone https://github.com/shenchuangwl/AI-Polymarket-Information.git
cd AI-Polymarket-Information
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/pm-info --version
```

下面的命令都假设已经激活这个环境（`source .venv/bin/activate`），或者把 `pm-info` 换成 `.venv/bin/pm-info`。

也可以从 [Releases](https://github.com/shenchuangwl/AI-Polymarket-Information/releases) 下载 wheel 后用 `pip install <文件名>.whl` 安装。

## 快速开始

```console
$ pm-info doctor
X 嵌入接口       可用       HTTP 200
GitHub API   可用       HTTP 200；已带令牌，本小时剩余 4330 次
OSV 漏洞库      可用       HTTP 200
Notion API   未配置      没有 NOTION_TOKEN：--to notion 只能用 --dry-run
X 官方 API     未配置      只有 --adapter api 和 x search 会用到
X 本机后端       未启用      可选：用 --source cli、--adapter cli，或在自己的配置里设 [x.cli] enabled = true（会用到你已登录的 X 会话，只读）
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
| `unavailable` | 作者限制了嵌入（嵌入接口返回 403）或帖子受保护，不重试 | 0 |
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

来源用 `--source` 指定，默认 `auto`：给了 `--links` 用链接清单；否则有 `X_BEARER_TOKEN` 用官方 API；否则只有你在自己的配置里开启了本机会话后端才会用它；都没有就报错并给出三种办法。配置里的 `x.search_source` 只是默认值：命令行上给了 `--links` 而没写 `--source` 时用链接清单。

- **链接清单（`--links`）**：把你整理的帖子链接存成清单，工具逐条走官方嵌入接口，再按关键词过滤。不抓取网页。
- **官方 API（有 `X_BEARER_TOKEN`）**：调用官方“最近 7 天搜索”。执行前会打印预计费用，超过 `--max-cost-usd`（默认 1 美元）就拒绝执行。（没有令牌，这条路径未验证。）
- **本机会话后端（`--source cli`，可选）**：见“使用场景 5”。

```console
$ pm-info x search --timeframe 5m
关键词：polymarket crypto 5min；polymarket btc 5min；polymarket bitcoin 5min
参数错误：没有 X_BEARER_TOKEN，无法调用官方搜索接口（本工具默认不抓取网页，也不使用登录会话）。三种办法：
  1. 在 .env 里设置 X_BEARER_TOKEN（官方 API 按量计费，每读一条帖子约 0.005 美元）；
  2. 把你整理的帖子链接存成文本文件（每行一个），再运行：pm-info x search --links 链接清单.txt；
  3. 加 --source cli：通过本机已安装的 opencli 或 twitter-cli 检索（会使用你本机已登录的 X 会话，只读，见 README“用本机已登录的会话检索”）

$ pm-info x search --timeframe 5m --links examples/newstd_x_links_5min.txt
关键词：polymarket crypto 5min；polymarket btc 5min；polymarket bitcoin 5min
来源：链接清单（23 条，去重后 23 条帖子）→ 官方嵌入接口。能打开 23 条，命中关键词 14 条。
  polymarket crypto 5min：14 条
  polymarket btc 5min：10 条
  polymarket bitcoin 5min：10 条
结果表：out/x/search_results.csv；链接检查表：out/x/search_results_links_checked.csv
```

关键词里的每个词都要在帖子文字里出现才算命中，每个词可接受的写法在配置的 `[x.term_variants]` 里（例如 `5min` 接受 `5m`、`5-minute`、`5 分钟`，但不会把 `15min` 算进去）。嵌入接口给的文字可能被截断，所以“没命中”不等于帖子与关键词无关。

### 5. 用本机已登录的会话检索与采集（可选，默认关闭）

没有官方 API 令牌、又想按关键词直接检索时，可以让本工具调用**你本机已经装好并登录的第三方命令行工具**来读取：OpenCLI（复用浏览器里已登录的 x.com）或 twitter-cli（用你的 X Cookie）。装了 Agent Reach 时会先问它当前用的是哪一个。这些工具不是本项目的一部分，也不是 X 官方提供的接口。下文把这条途径叫“本机会话后端”。

**怎么开。** 不选它，本工具不会查找或启动这些工具，也不会读取任何登录信息。

- 单次使用：`pm-info x search --source cli`、`pm-info x save <链接> --adapter cli`、`pm-info x collect`。
- 在自己的机器上默认启用：写一个不提交的私有配置 `config/local.toml`（已被 `.gitignore` 忽略），内容是 `[x.cli]` 一节加一行 `enabled = true`，然后 `pm-info --config config/local.toml x search --timeframe 5m`。`config/config.example.toml` 里有注释掉的示例。

这一节的输出都是示意（帖子和数字是编的，格式是真实的）：

```console
$ pm-info x search --query "polymarket crypto 5min" --query "polymarket btc 5min" --source cli
关键词：polymarket crypto 5min；polymarket btc 5min
来源：本机 opencli（你已登录的 X 会话，只读）。将发起 2 次检索，相邻两次间隔 6 秒
取回 3 条帖子（去重后），命中关键词 2 条。方式：站内搜索
  polymarket crypto 5min：2 条
  polymarket btc 5min：1 条
本地资料库（--save matched）：新存 2 条，更新 0 条，没有变化 0 条，保留已有的更完整版本 0 条
结果表：out/x/search_results.csv；命中帖子的链接清单：out/x/search_links.txt

$ pm-info x save https://x.com/sample_user/status/1900000000000000101 --adapter cli
来源：本机 opencli（你已登录的 X 会话，只读）
https://x.com/sample_user/status/1900000000000000101
状态：成功；完整度：full（适配器 cli）；内容：paragraph 2，video 1
已保存。保存位置：out/store/docs/1900000000000000101.md
```

- `x search --source cli`：每个检索词调用一次工具，取回的帖子在本地按关键词过滤（规则与链接清单相同），结果表多出 `likes`、`views` 两列。`search_links.txt` 只有命中帖子的链接，可以直接交给 `x verify-links`，用官方嵌入接口独立核对。`--save matched|all|none` 决定取回的帖子存不存进本地资料库（默认只存命中的）；`--since 2026-12-01` 在本地去掉这一天以前发布的；`--max-results` 是每个检索词取回的条数（1–100）。检索到一半遇到限流、超时、按 Ctrl-C、收到 SIGTERM 或出现预料之外的错误时，标准错误里写明做完了几次检索（搜到 0 条也算）；已取回的先写进结果表再退出，并写明“结果不完整”。重新执行会从头开始。
- 想检索得更宽：发给 X 的检索词可以和本地关键词不同，在配置的 `[x.cli.remote_queries]` 里按周期各写一组（例如 `"5m" = ["polymarket 5min", "polymarket 5 minute"]`）；本地过滤仍按 `x.keywords`。检索词原样交给工具，X 的搜索运算符（`OR`、`since:` 等）是否生效取决于工具，没有验证。检索词不能以 `-` 开头，不能含控制字符（换行、制表符等），最长 500 个字符。
- `x save --adapter cli`：读一条帖子。工具带回会话里最多 20 条（回复帖前面可能排着上级帖），本工具只保存编号对得上的那一条；一条都对不上时报错，什么也不存。帖子是长文时会再调用一次读长文正文：判断依据是正文只有一个短链接且没有媒体，或展开的链接指向长文（只认 x.com / twitter.com 上的长文地址，别的网站路径里有 `/article/` 不算）；给的就是长文地址（`https://x.com/<用户>/article/<编号>`）时一定会读。`--thread` 在这个适配器下暂不支持。

**本工具只会发出下面这几种只读命令。** 命令只能从这张固定的表里拼出来，启动进程前再逐个位置核对一次；发帖、点赞、关注、删除、私信、书签、首页时间线都不在表里。白名单约束的是本工具发出的命令，不能保证第三方工具自身的行为。

| 用途 | OpenCLI | twitter-cli |
|---|---|---|
| 站内搜索 | `opencli twitter search <词> --limit N -f json` | `twitter search <词> -n N --json` |
| 某个公开账号的最近帖子 | `opencli twitter tweets <账号> --limit N -f json` | `twitter user-posts <账号> -n N --json` |
| 单条帖子 | `opencli twitter thread <编号> --limit 20 -f json` | `twitter tweet <编号> -n 20 --json` |
| 长文正文 | `opencli twitter article <编号> -f json` | `twitter article <编号> --json` |
| 是否已登录（只在 `doctor` 里） | 不查 | `twitter status --json`，只取“是否已登录” |

另有一条 `agent-reach doctor --json`（装了 Agent Reach 且 `backend = "auto"` 时执行一次），只取 `twitter.status` 和 `twitter.active_backend` 两个字段。

**登录信息。**

- OpenCLI 用的是浏览器里的登录态。本工具不读取、不传递任何 Cookie。
- twitter-cli 需要 `TWITTER_AUTH_TOKEN` 和 `TWITTER_CT0`。先看环境变量（含 `.env`），两个都有就用；否则读 `~/.agent-reach/config.yaml` 里 `twitter_auth_token`、`twitter_ct0` 两行，别的内容不读。设了 `PM_INFO_NO_AGENT_REACH=1` 或 `PM_INFO_NO_DOTENV=1` 时不读这个文件。
- 这两个值只放进 twitter-cli 子进程的环境变量：不进命令行，不写文件，不写日志。启动第三方工具时，子进程的环境里去掉了本项目的其他令牌（`X_BEARER_TOKEN`、`NOTION_TOKEN`、`NOTION_PARENT_ID`、`GITHUB_TOKEN`、`GH_TOKEN`），以及名字看起来像密钥的变量（不分大小写，例如 `.env` 里别的项目的密钥）：名字里带 `TOKEN`、`SECRET`、`PASSWORD`、`PASSWD`、`PASSPHRASE`、`PASS_PHRASE`、`COOKIE`、`CREDENTIAL`、`API_KEY`、`APIKEY`、`PRIVATE_KEY`、`PRIVATEKEY`、`MNEMONIC`、`SEED`、`WEBHOOK`、`DSN`、`DATABASE_URL` 的，以 `_KEY`、`_PASS`、`_PK` 结尾的，和名字就是 `PK` 的。其余环境变量照常传给工具，它们要靠这些才能运行：`HOME`、`PATH`、代理设置，以及读浏览器登录信息和钥匙串要用的 `XAUTHORITY`、`SSH_AUTH_SOCK`、`DBUS_SESSION_BUS_ADDRESS` 等。名字不符合上面这些写法的密钥变量认不出来，仍会传过去。

**保护账号的四个限制。** 相邻两次调用间隔 6 秒（`x.cli.min_interval_seconds`，不能低于 2）；一条命令最多调用 30 次（`x.cli.max_calls_per_run`），算下来会超过就拒绝执行；本程序对任何失败都不自动重试；全程串行。间隔和次数是每条命令各算各的，所以用到登录会话的命令（`x search --source cli`、`x collect`、`x save --adapter cli`）不要同时执行两条。这两个数和 `x.cli.timeout_seconds` 写成 `nan`、`inf`、负数或低于下限时报配置错误（退出码 2），不会带着失效的间隔去执行。遇到限流（429）、登录墙、超时、连不上，或首选工具的浏览器扩展没连上、中途断开，立刻停，已经取回的先写盘，不换另一个工具（是同一个账号）。

“不重试”只对本程序成立：twitter-cli 自己遇到限流会隔 5 到 20 多秒再试，默认最多 3 次，所以一次被限流的调用最多会向 X 发 4 次请求；读单条帖子时，它为了凑够 20 条还可能多翻一两页（依据是 0.8.5 的源码，没有实测）。

**风险。** 这是用登录会话做自动化读取。上面的限制只能降低风险，不能消除：账号可能被限流或限制。是否符合 X 的服务条款由你自己判断，风险自己承担。

**站内搜索不可用时。** 工具报告搜索接口返回 404 就算。这时的顺序是：首选工具 →（`backend = "auto"` 且装了另一个工具时）换它搜索 → 读 `x.cli.fallback_accounts` 里公开账号的最近帖子，在本地按关键词过滤。走到最后一步时会明确输出“这不是全站搜索”，结果表的 `source` 列是 `cli:<工具>:tweets` 或 `cli:<工具>:user-posts`，覆盖面很窄。没有配置后备账号，或者一个也没读到时，退出码是 3；`x collect` 点名了账号的，照样读完它们、写出清单，退出码 4。

换过来的工具自己用不了（没登录、浏览器扩展没连上、适配器没加载、启动不了）时，当作它也搜不了：输出一行说明，接着往下走，账号时间线仍由首选工具读。它遇到限流、超时、登录墙，或者报告登录的账号被封禁、锁定时，仍然立刻停。首选工具自己没登录是要你先处理的问题：不换工具，退出码 2。

明确指定了工具（`backend = "opencli"` 或 `"twitter-cli"`）时不换工具。2026-12-24 探测时，twitter-cli 的搜索返回 404，OpenCLI 的搜索可用。

**完整度。**

- 检索和时间线取回的帖子一律 `partial`，带标记 `cli_listing`：列表不保证长文正文、线程后续和媒体齐全。
- `x save --adapter cli` 读单条：编号对得上、正文非空且不像被截断时标 `full`。长文取到正文时标 `full` 并带 `order_unverified`（工具给的是纯文字，图文的先后顺序不知道）。给的是长文地址、帖子本身是长文或正文只有一个短链接，而长文正文没取到时，是 `partial` 加 `article_link_only`，请改用 `--html`；读长文时工具出的错写在告警里。帖子只是带了一个指向长文的链接：工具明确说没有这篇长文的，照普通帖保存；读它时工具出错的，是不是长文没有确认，也标 `partial`。
- 同一条帖子存过几份时，本地资料库留最完整的；完整度相同时看适配器：`html` = `api` > `cli` > `oembed`。互动数不进内容模型，所以点赞数变了不算“内容变了”。

**本机保存了什么。** 只在 `out/`（已被 `.gitignore` 忽略）里：命中关键词或入选清单的帖子的正文、作者账号名和显示名、发布时间、媒体地址（不下载媒体文件）、引用帖；结果表（140 字符以内的摘录、点赞数、浏览数）；只含链接的清单。哪里都不保存：工具的原始输出和标准错误、作者的个人简介和头像地址、没有命中的帖子（默认）、`agent-reach doctor` 的其余内容、`twitter status` 里你自己的账号信息。`--verbose` 只记命令行（检索词和公开账号名）、退出码和输出的字节数。

**版本。** 解析规则是照 OpenCLI v1.8.6、twitter-cli 0.8.5 的输出格式写的。别的版本改了输出时会报“输出格式不认识”，不会当成“没有结果”：整个输出看不懂、返回的条目全都缺字段或字段的类型不对，都算。工具以非 0 的退出码结束、标准输出却是一个看起来正常的结果（例如空列表）时，同样按出错处理，不当成“0 条”或“帖子不存在”。`opencli twitter tweets` 的输出格式没有单独探测过，按与 `search` 相同处理。

**OpenCLI 出错时。** OpenCLI 出错时标准输出是空的，原因是标准错误里的一段 YAML，退出码按错误类型定。本工具看退出码、已知的错误代码和 HTTP 状态码。代码只说明“出错了”的（`UNKNOWN`、`COMMAND_EXEC`、没见过的代码），再按里面的几种固定说法分类。标准错误里的文字只用来分类，不转述：

| OpenCLI 报告 | 本工具的处理 |
|---|---|
| 退出码 66（`EMPTY_RESULT`） | 检索和账号时间线算 0 条，不算失败；读账号时提示“账号可能受保护、被封或没有近期帖子” |
| 退出码 69、78（`BROWSER_CONNECT`、`ADAPTER_LOAD`、`CONFIG`）；`UNKNOWN` 或 `COMMAND_EXEC`，说的是扩展、守护进程或标签页中途断开 | 浏览器扩展没连上或适配器没加载：立刻停，不再启动后面的调用，退出码 3。检索时换过来的工具除外：当作它也搜不了，接着读账号 |
| `LOGIN_WALL`（登录墙、限流或风控页面）、HTTP 429；`UNKNOWN` 或 `COMMAND_EXEC`，说的是收到了网页而不是数据（`Unexpected token '<'`） | 立刻停，退出码 3 |
| 退出码 75（`TIMEOUT`、`SESSION_BUSY`）、HTTP 5xx；`UNKNOWN` 或 `COMMAND_EXEC`，说的是超时或连不上（`timed out`、`ECONNREFUSED`、`Failed to fetch`） | 立刻停，退出码 3 |
| `AUTH_REQUIRED`、HTTP 401 / 403 | 没有登录：立刻停，退出码 2。检索时换过来的工具除外，同上 |
| 检索时 HTTP 404 | 站内搜索不可用：换另一个工具，或走后备 |
| 读帖子、长文、账号时间线时 HTTP 404 | 算工具出错，不当成“帖子不存在”：多半是工具里的查询编号过期。`x save` 读不到帖子时退出码 4，只是长文没读到时写进告警。twitter-cli 同样处理 |
| 读长文时说没有长文内容 | 不是长文：照普通帖保存，不算出错 |
| 其他 | 这一次调用失败，接着做下一个检索词或账号 |

这张表的依据是 OpenCLI 1.8.6 的源码，没有用真实的出错输出核对过。

**已知限制（没有验证过的地方）。**

- OpenCLI 没登录、或浏览器扩展没连上时的处理是照它的源码写的（见上表），没有真实样本。它如果以退出码 0 输出一个空列表，本工具分不出“没有结果”和“没登录”，会照常报“取回 0 条”。不该是 0 条却是 0 条时，先跑 `pm-info doctor`（`backend = "auto"` 且装了 Agent Reach 时，“X 本机后端”一行会带上它报告的状态；否则 doctor 也判断不了 OpenCLI 的登录状态），或自己执行一次 `opencli twitter search polymarket --limit 1 -f json` 看有没有结果。
- twitter-cli 读单条帖子时，引用帖和超过 280 个字符的长帖是否取全，没有验证：解析时不读任何引用帖字段，“被截断”只凭正文以省略号结尾来判断。这两类帖子标的 `full` 不一定可靠，重要的请用 `--html` 再存一份。
- 登录会话能看到的比公开的多，例如你关注的受保护账号的帖子。两个工具的输出里都没有“受保护”的标记可以用来过滤，这类帖子可能被当成普通帖保存。保存前后建议用 `pm-info x verify-links` 核对：官方嵌入接口答 `unavailable` 或 `not_found` 的不是公开内容，不要转发，也不要提交。

#### 定时采集与要点清单：`pm-info x collect`

```console
$ pm-info --config config/local.toml x collect --timeframe 5m
检索词：polymarket 5min；polymarket updown；另读 1 个账号的最近帖子
来源：本机 opencli（你已登录的 X 会话，只读）。将发起 3 次调用，相邻两次间隔 6 秒
取回 5 条，去重后 5 条；最近 48 小时内的候选 4 条（时间窗以外 1，时间不明 0，噪声 0）
入选 4 条：做市与流动性 1，短周期策略 1，钱包与盈利 1，手续费与规则 1
本地资料库（--save matched）：新存 4 条，更新 0 条，没有变化 0 条，保留已有的更完整版本 0 条
要点清单：out/x/collect/2026-12-24/digest.md（digest.json、collect_summary.json 在同一目录；同一天再执行会覆盖）
```

流程迁移自 x-hotspots-daily：逐个检索词搜索 → 逐个账号读最近帖子 → 统一格式、按帖子编号去重（留互动分高的）→ 去掉转推、时间窗以外的、噪声 → 按正则归类 → 按互动加权分从高到低排序，兼顾作者多样性（第一轮每个作者只取一条，第二轮按分数补足）→ 取前 `item_count_max` 条。互动加权分 = 点赞 × 3 + 转推 × 5 + 回复 × 2 + 引用 × 4 + 收藏 × 3 + 浏览 × 0.001，缺的按 0。与原项目不同的两处：没有命中任何类别的帖子归“其他”排在后面，不丢弃；清单里只放摘录和链接，不放全文。长图渲染、二维码校验和飞书发送与信息整理无关，没有迁移。

设置在配置的 `[x.collect]` 里，`--query`、`--account` 可以临时覆盖：

| 键 | 默认值 | 含义 |
|---|---|---|
| `queries` | 空（用所选周期的 `x.keywords`） | 发给 X 的检索词 |
| `accounts` | 空 | 另外要读最近帖子的公开账号 |
| `hours_window` | 48 | 只保留最近多少小时内发布的帖子；发布时间不明的不要 |
| `search_limit` / `account_posts_limit` | 20 / 10 | 每个检索词、每个账号取回多少条 |
| `item_count_max` | 15 | 清单最多多少条 |
| `categories` | 短周期策略、钱包与盈利、机器人与工具、手续费与规则、做市与流动性、行情评论 | 每类一个名称和一个正则，按顺序匹配，命中第一个就归入 |
| `noise_handles` / `noise_pattern` | 空 / 抽奖、优惠码之类 | 这些账号的帖子、命中这个正则的帖子不要 |

两点说明：

- `--account` 和 `[x.collect] accounts` 点名的账号不按关键词过滤，即使它同时写在 `x.cli.fallback_accounts` 里；同一个账号（不分大小写）一次运行只读一次。
- 走后备（站内搜索不可用）时，后备账号的帖子要在本地命中某个检索词才留下。本地过滤是把检索词按空格拆开、要求每个词都出现，不理解 X 的搜索运算符（`OR`、引号、`-词`、`min_faves:` 等），带运算符的检索词在后备时几乎都不命中：`x collect` 的检索词请写普通的词。`x search --source cli` 可以把带运算符的写进 `[x.cli.remote_queries]`，它的本地过滤仍按 `x.keywords`。

输出在 `out/x/collect/<UTC 日期>/`：`digest.json`（每条：排名、类别、作者、发布时间、链接、互动数、互动分、不超过 140 字符的摘录）、`digest.md`（同样内容的表格）、`collect_summary.json`（各步计数、所用工具、是否用了后备、调用次数、耗时、这次写的是哪两个清单文件）。入选的帖子存进本地资料库（`--save` 的规则同上，`matched` 指入选清单的）。站内搜索不可用时同样会改读后备账号，并在输出和清单里写明“不是全站搜索”。

`digest.json` 和 `collect_summary.json` 里都有四项说明内容是怎么来的：`search_ok`（成功的检索次数，搜到 0 条也算成功）、`search_failed`（出错的检索词个数）、`aborted`（采集做到一半停下来的原因，空的表示做完了）和 `mode`。`mode` 是 `search`（至少一次站内搜索成功）、`timeline_fallback`（搜索不可用，改读了后备账号）或 `accounts_only`（检索一次都没有成功，内容只来自点名账号的时间线）；后两种 `mode`、有检索词出错、采集中止，`digest.md` 的抬头都会写明。

采集做到一半停下来（限流、超时、工具用不了、按 Ctrl-C、收到 SIGTERM、预料之外的错误）时，已取回的先整理写盘，抬头写“这次采集中止（原因），清单不完整”。当天目录里已经有一份没有中止的清单时不去盖它，残缺的这份写到 `digest.aborted.json`、`digest.aborted.md`；没有时写正常的文件名。`collect_summary.json` 的 `digest_files` 写明这次写的是哪两个文件。一条都没取回就停下来时不写任何文件。重新执行是从头开始，不会接着上次的做。

退出码：有结果是 0（站内搜索不可用、改读了后备账号的也是，清单抬头会写明）；时间窗内一条都没有也是 0，输出里写“入选 0 条”；工具没装、首选工具没登录、调用次数会超过上限是 2；限流、登录墙、超时、连不上、首选工具的浏览器扩展没连上或中途断开是 3；一部分调用失败是 4（检索一次都没有成功、只读到了点名账号的时间线也是 4）；按 Ctrl-C、收到 SIGTERM 或出现预料之外的错误是 1。

定时执行交给系统的 cron，本工具不内置调度器。每天一次、日志追加到文件的例子（同一天重复执行会覆盖当天目录里的清单）：

```cron
10 8 * * * cd /path/to/AI-Polymarket-Information && .venv/bin/pm-info --config config/local.toml x collect --timeframe 5m >> x_collect.log 2>&1
```

cron 的环境里没有图形界面和你的 shell 配置：先在同一台机器上手工执行一遍这条命令，确认工具找得到、登录有效。外面套了 `timeout`、用 `kill` 结束或机器关机时，程序收到的是 SIGTERM：收尾与按 Ctrl-C 相同，正在执行的第三方工具也会结束。

### 6. 写入 Notion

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
- 每次请求最多 100 个子块，单段富文本最多 2000 字符（按 UTF-16 编码单元计，与 Notion 的算法一致，不会把一个字符拆成两半），超出自动拆分；一个块超过 100 段富文本时拆成多个块，代码块也一样；保留粗体、斜体和链接。
- 平均每秒不超过 3 次请求；遇到 429、529 按 `Retry-After` 等待后重试（每次最多等 60 秒，每个请求最多发 5 次）；写入时遇到 5xx 或断线，先查询页面上已有的块数，确认没写进去才重发。
- 写入中断后重新执行会从没写的块继续；同一帖子重复执行不会产生第二个页面（本地记录在 `out/store/notion_state.json`）；两条命令同时推送同一条内容时例外。
- `NOTION_PARENT_ID` 可以是页面，也可以是数据库（按数据源接口写入）。请选一个没有公开分享的位置。

### 7. 导入 Markdown、证据包与整合文档检查

```console
$ pm-info import md tests/fixtures/sample_note.md
created    md-1af77b43980f sample_note.md（7 个块，来源 https://example.org/notes/pair-cost）

$ pm-info evidence build
证据 18 条，来自 5 份资料。文件：out/evidence/evidence.jsonl
```

Markdown 文件开头可以写元数据（两行 `---` 之间，每行 `键: 值`）：`source`（原文网址）、`author`、`handle`、`date`、`title`。Notion 导出的页面、另存的官方文档段落、自己的笔记都可以这样导入。

`evidence.jsonl` 每行一条证据：

```json
{"id": "E-1900000000000000001-003", "doc_id": "1900000000000000001", "source_url": "https://x.com/sample_user/status/1900000000000000001", "source_type": "x_article", "author": "sample_user", "published_at": "2026-03-02T09:30:00.000Z", "completeness": "full", "block_type": "bulleted", "snippet": "两侧平均成本合计低于 0.99"}
```

证据编号是 `E-<资料编号>-<序号>`，只取决于资料自己：资料库里多了或少了别的资料，已有的编号不变。同一条帖子既单独存过、又作为引用帖嵌在别的帖子里时，证据只从单独存的那一份出，嵌入的副本（常常是缩短的）不另出证据。一份资料超过 999 个块时，后面的序号是四位数。1.0.0 生成的旧式编号（资料编号的后 6 位，如 `E-000001-003`）在只对应一份资料时仍然能通过检查；对应多份时会提示改用完整编号。

整合文档由你（或 AI）依据证据包来写，写法约定：

- 标题（1–6 个 `#` 后面跟空格）、空行、代码块、表头不检查；以 `> ` 开头的行是编者说明，不算结论。`#标签 …` 这种 `#` 后面没有空格的行算结论。
- 其余每一行（段落、列表项、表格行）都是结论，必须带至少一个 `[E-…]` 编号。
- 结论里的数字必须能在所引的片段里找到。紧贴在字母后面的数字（`top10`、`x5` 这类）不检查。

```console
$ pm-info evidence check 整合文档.md
结论 2 条，引用 2 处，问题 0 个
引用检查通过：每条结论都有编号，编号都存在，数字都能在所引片段里找到
```

把 0.99 写成 0.95 再检查，会得到 `第 5 行：数字 0.95 在所引片段里找不到`，退出码 4。

### 8. 策略路线归类与钱包清单

```console
$ pm-info routes
A  A      样例长文：一个虚构的短周期配对思路
X  X      一条自己构造的普通帖： 带一张图、一个视频和一条引用帖。 引用帖的文字留在它自己
A  A、B    样例笔记：配对成本的算法
共 3 份资料。归类表：out/routes/routes.md

$ pm-info wallets export
钱包 1 个，出处 1 条。文件：out/wallets/wallet_mentions.csv
```

帖子里很少直接写钱包地址，更常见的是放一个指向 Polymarket 个人主页的短链接。加上 `--expand-links`、`--resolve-profiles` 可以把这些线索也找出来（要联网，只读公开内容，不用登录）：

```console
$ pm-info wallets export --resolve-profiles
钱包 4 个，出处 5 条。文件：out/wallets/wallet_mentions.csv
短链接 258 个：新展开 258 个，用缓存 0 个，失败 0 个
个人主页 57 个：链接里直接带地址的 8 个，用户名 49 个（查到钱包 44 个，没查到 4 个，同名多个 0 个，查询失败 1 个；查询失败的不进缓存，再执行一次会接着查）
钱包线索 55 个（正文里写明的 4，主页链接里带地址的 8，按用户名查到的 44；同一个钱包可能有几种来源）。文件：out/wallets/wallet_leads.csv（另有 wallet_leads.txt、profile_links.csv）
```

（上面的数字来自 2026-12-24 的一次真实运行：先用 `x search --source cli --save all` 存了 234 条帖子。那时还没有“被拒绝”这一类，现在再跑，各类的个数会不一样。）

- `--expand-links`：对资料库里每个 `t.co` 短链接发一次请求，只读第一跳指向哪里，不去访问它指向的网站。指向 `polymarket.com/profile/<地址>` 或 `polymarket.com/@<地址>-<数字>` 的，地址就在链接里。
- `--resolve-profiles`（隐含上一项）：指向 `polymarket.com/@<用户名>` 的，用 Polymarket 公开的用户搜索按名字查；只有恰好一个名字完全相同的用户时才采用它的钱包地址，没有或不止一个都不猜，原样记在 `profile_links.csv` 的 `status` 列：`resolved`、`not_found`、`ambiguous`、`refused`（对方拒绝了这一个）、`failed`（这次没有查成）、`handle_not_resolved`（没有查）。先数同名的人、再看钱包：两个同名用户里只有一个有钱包地址，也算不止一个。搜索接口一次最多回 20 条。接口回应的格式不认识时记 `refused`，不当成“没有这个人”。
- 展开和查询的结果存在 `out/wallets/link_cache.json`，再执行不会重复请求。`--max-links N` 限制一次新展开多少个（0 表示这次不展开）。
  - 短链接只有对方明确回答“没有这个链接”（404、410）才记成没有目标。
  - 对方整体不答（限流 429、403、5xx、连不上）算失败：失败的不进缓存，再执行一次会接着试。遇到限流立刻停；403、5xx、连不上，连续 3 次也停（中间只要有一条得到回答就重新数）。短链接（`t.co`）和用户搜索是两个主机：哪个停了就只停这个主机，另一个的查询照常进行。已经问到的写进缓存，结果文件照常写出，终端写明原因和对方给的等待时间（Retry-After）。429 和 5xx 不重试；连不上的，每一条先重试几次（`http.max_retries`）再算失败。
  - 每次先问没问过的，上次没问成的排到最后、轮着来：几个对方固定不答的条目，挡不住新加的。没问成的名单记在 `link_cache.json` 的 `failed` 一栏，用来排先后和分清新旧，不当成查询结果。其中看得出是条目自己有问题、不是对方不可用的，另记在 `own_fault` 一栏：它没问成的那一次，同一个主机答过别的条目（让这个主机停下来的那连续 3 次里，头一回没问成的不算：对方可能正是从那时起谁都不答了）。
  - 某个主机这次一个回答都没给、又不是被限流时，再拿一个以前答过的条目问它一次（只多一个请求，结果不进缓存）：它答了，说明主机是好的，没问成的是条目自己的问题；它也不答，就是主机现在不可用。
  - 只是这一条被拒绝（其他 4xx、返回了页面却没有跳转目标、跳转目标不是能用的地址、内容解不开或格式不认识）记成 `refused`，接着问下一条，不影响退出码。这次新问的（3 个以上）全部被拒绝时，标准错误里会提醒：可能是对方在拦截，或者接口改了格式。想提前重问，删掉 `link_cache.json` 里对应的条目。
  - 用户名同理：查询失败的不进缓存，再执行一次会接着查。`not_found`、`ambiguous`、`refused` 这几种结果带着查询时间，超过 `wallets.negative_cache_days`（默认 7）天会重新问（对方以后可能改名、注册，或者不再拒绝）。
  - 缓存每新增 20 个结果写一次盘，每问 50 个输出一行进度；按 Ctrl-C、收到 SIGTERM 或中途出错时，已经问到的也先写进去，重新执行会接着做。缓存文件读回来时逐项校验，被改坏的条目当作没有缓存。
- 退出码是 3 的有三种，结果文件都照样先写出：
  - 被限流，不论前面成功过多少；
  - 有这次新问的条目没问成，并且那个主机停了下来（连续 3 次），同样不论前面成功过多少；
  - 这次问到的某个主机，一个回答都没给，拿来对照的那个以前答过的条目也不答。另一个主机答过什么，说明不了这个主机可用：它连着几天不可用，就每天都是 3。

  没问成的全是上次就没问成的旧条目、而同一个主机这次答了别的条目（或对照的那一个）时是 0：这多半是它们自己的问题，终端会写明有几个。只有几个新条目没问成、或者只是有几条被拒绝，也是 0。

  缓存里还没有任何答过的条目时没有东西可以对照：没问成的都在 `own_fault` 里、而另一个主机这次有回答的是 0，其余分不清的先按对方不可用算（3）。提示里会写明是哪一种，结果文件都照常可用。
- `/@0x<地址>-<数字>` 这种形式的用户名直接当成钱包地址（`status` 是 `wallet_in_link`），没有经过接口核对。如果 Polymarket 允许用户自己起这样的名字，线索会指向别人的地址：用之前请核实。用户名能不能这样起、是否不分大小写唯一，没有验证。
- `wallet_leads.csv` 的 `wallet` 列可以直接交给数据项目做筛选的候选清单：写进去的每个地址都校验过格式（`0x` 加 40 位小写十六进制）。线索只说明“有人在帖子里提到过这个钱包”，是否真的盈利要用成交数据核实。

- 路线规则在 `routes.toml`（包内默认，可用配置覆盖）：每条规则是一个正则，命中计权重，得分达到阈值才归入。`X` 不是策略路线，用来放钱包线索、工具发布这类内容。归类表会列出每份资料命中的规则和原文片段。
- `wallet_mentions.csv` 的列：`wallet, source_url, source_type, author, published_at, context, first_seen_at`。只收 0x（或 0X）开头的 40 位地址，统一成小写；交易哈希、已知合约地址、区块浏览器 `/token/` 和 `/tx/` 链接里的地址不会混进来。这个文件可以直接交给 AI-Polymarket-Data 作为候选钱包清单。

### 9. GitHub 开源项目检索与评估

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

- **检索**：两组查询（策略类、数据获取类），与配置里的种子清单和 `--seed-file` 合并去重。策略类的检索词随周期变化（`polymarket 5m`、`polymarket crypto 5min`……）。改名的仓库会跟随跳转并记下原名，改名前后两个名字都在候选里时只评估一次；已归档、已返回 404 的会标出来；已归档的官方客户端会指出替代仓库。检索到一半被限速时，已经得到的候选先写进 `candidates.json`（标了 `partial`），退出码 3。
- **采集**：只用 GitHub API 读元数据、文件树、README、许可证、依赖清单、CI 配置、最近的 CI 结论和少量源码文件，固定到一个提交。**不克隆、不安装、不运行。** 已采集的记录会复用，`--refresh` 强制重采。
- **阶段 F 初评**（满分 100）：功能匹配 35 + 活跃度 20 + 维护 15 + 许可证 15 + 测试 10 + 集成难度 5；A ≥ 80，B 70–79，C 60–69，D < 60。硬性门槛（已归档、没有许可证或与商用冲突、超过 365 天没更新、仓库里完全没有出现 Polymarket）命中任一条就淘汰并记录原因。
- **重点项目**：策略类取阶段 F 前 10 个、数据类前 5 个（可配置）。策略类另有一个前提：找得到 Polymarket 接口的证据，并且与所选周期的涨跌市场有关联（关联度 ≥ 0.5），否则会选出通用交易库。`--focus` 点名的仓库不论排名和门槛都会深评。
- **阶段 G 深评**：
  - 匹配分 = 100 × Σ(权重 × min(s / t, 1)) / Σ权重 × 置信系数。`s` 是证据强度（没有 0；只在描述或标签里 0.5；README 写出 0.75；有对应代码 0.9；代码和测试都有 1.0），必须项 `t = 0.82`，加分项 `t = 0.75`，置信系数 0.9–1.05。必须项覆盖率 ≥ 90% 且匹配分 ≥ 78 才进入推荐。
  - 硬规则 R-01 至 R-07：许可证、必须功能、180 天内有维护、可测试、技术栈、风控扩展点、没有未修复的高危漏洞（查询 OSV）。
  - 恶意代码迹象：依赖包在 OSV 有 `MAL-` 记录、安装钩子、依赖名与常用包高度相似、读取主目录或密钥文件、向外部地址发送、仓库很新但星标异常集中。确凿命中判 `fail`；疑似标为待复核，由人或 AI 读相关源码后用 `--manual` 给出结论和理由。结论只能写 `clean`、`review`、`fail`，写了别的词会在评估开始前报参数错误。
  - 风险矩阵（可能性 × 影响）、综合分（匹配 30、规则稳定度 20、工程成熟度 15、策略适配 20、集成成本 10、可观测性 5）和复核清单。全部硬规则都通过才会标“推荐”，有一条是 conditional 就最多“有条件推荐”。
- **输出**（`out/github/`）：`F-01_project_scores.csv`、`F-02_tech_stack.md`、`G-01_match_scores.csv`、`G-02_rule_results.csv`、`G-03_review.md`、`G-04_recommendation.md`、`G-05_risks.md`，以及 `projects/` 下每个重点项目的五段评估（基本信息、适合的路线、功能、开箱可用程度、部署建议）。

需求清单在 `requirements.toml`，可以换成自己的（见“配置与环境变量”）。

### 10. 兼容旧命令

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
| `pm-info doctor` | 检查 X 嵌入接口、GitHub、OSV、Notion（有令牌时）是否可用；另有一行报告可选的本机会话后端（不影响结论和退出码） |
| `pm-info x save 链接 [--html 文件] [--adapter oembed\|html\|api\|cli] [--thread] [--to local\|notion] [--dry-run]` | 保存一条帖子。默认 `oembed`；给了 `--html` 就用 `html`；`api` 会产生费用，`cli` 会用到你已登录的 X 会话，都只在明确写出时使用 |
| `pm-info x batch 清单.txt [--out 结果.csv]` | 按清单批量保存 |
| `pm-info x verify-links 清单.txt [--out 结果.csv]` | 逐条检查链接，输出 CSV |
| `pm-info x search [--query 词]… [--timeframe 5m\|15m\|all] [--links 清单] [--source auto\|links\|api\|cli] [--save matched\|all\|none] [--since 日期] [--max-cost-usd N] [--max-results N] [--out 结果.csv]` | 关键词检索。`--save`、`--since` 只对 `--source cli` 有效 |
| `pm-info x collect [--timeframe …] [--query 词]… [--account 账号]… [--save matched\|all\|none]` | 经本机会话后端采集并整理成要点清单（可选功能） |
| `pm-info import md 文件… [--source-url 网址] [--author …] [--handle …] [--published-at …]` | 导入本地 Markdown |
| `pm-info github search [--timeframe …] [--seed-file 文件]…` | 检索并合并候选 |
| `pm-info github collect [--refresh] [--limit N]` | 采集静态内容 |
| `pm-info github evaluate [--timeframe …] [--focus 仓库]… [--focus-file 文件] [--manual 复核.json] [--offline]` | 初评与深评 |
| `pm-info github report [--baseline 文件] [--baseline-label 名称] [--audit-notes 文件]` | 生成报告 |
| `pm-info evidence build [--out 文件]` / `evidence check 文档 [--evidence 文件]` | 证据包与引用检查 |
| `pm-info routes [--out 文件]` | 策略路线归类 |
| `pm-info wallets export [--out 文件] [--expand-links] [--resolve-profiles] [--max-links N]` | 钱包清单；后三个参数联网找出短链接和个人主页背后的钱包 |

退出码：`0` 成功；`1` 运行错误，或被中断（Ctrl-C、SIGTERM）；`2` 参数错误或缺少前提（例如没有令牌、令牌被拒绝、输入文件不存在或不是 UTF-8、配置或规则文件写错、本机工具没装或没登录）；`3` 接口不可用（连不上、一直超时，对方返回 429、5xx 或没法用的回应，或本机工具被限流、遇到登录墙、浏览器扩展没连上）；`4` 检查未通过或部分条目失败。

## 配置与环境变量

密钥只从环境变量或当前目录下的 `.env` 读取；已有的环境变量优先。`.env` 每行 `KEY=VALUE`（前面可以写 `export`，值可以带引号，“空格加 `#`”后面是注释）。`.env` 和 `.env.*` 已被 `.gitignore` 忽略；仓库里只有值为空的 `.env.example`，复制成 `.env` 后填写。日志和错误信息里的密钥会被替换成 `***`。**本项目不内置任何密钥，下面每一项都由你自己提供，全部可选。**

| 配置项 | 用途 | 从哪里得到 | 建议放在哪里 | 是否必填 |
|---|---|---|---|---|
| `X_BEARER_TOKEN` | X 官方 API：`--adapter api`、`x search` 的官方来源 | X 开发者平台，按量计费 | `.env` 或环境变量 | 否。不填就用默认适配器、链接清单或本机会话后端 |
| `NOTION_TOKEN` | `--to notion` 真实写入 | 在 Notion 里新建一个内部集成（Integration），复制它的令牌 | `.env` 或环境变量 | 否。不填只能 `--dry-run` |
| `NOTION_PARENT_ID` | 写到哪个页面或数据库 | 目标页面或数据库链接里的编号；要先在它的“连接”里加上这个集成 | `.env` 或环境变量 | 否。与 `NOTION_TOKEN` 一起用 |
| `GITHUB_TOKEN` | GitHub API（只读） | GitHub 设置里的个人访问令牌（不需要写权限），或 `gh auth token` | `.env`、环境变量，或临时传入 | 否。但不带令牌每小时只有 60 次请求，跑不完评估 |
| `TWITTER_AUTH_TOKEN`、`TWITTER_CT0` | 本机会话后端用 twitter-cli 时的 X 登录信息 | 浏览器里已登录的 x.com 的两个 Cookie：`auth_token` 和 `ct0` | 可以不放：装了 Agent Reach 并配置过时，程序会从 `~/.agent-reach/config.yaml` 读。要自己放，就放 `.env` 或环境变量 | 否。只有用 twitter-cli 时才需要；用 OpenCLI 不需要 |
| OpenCLI 的浏览器登录态 | 本机会话后端用 OpenCLI 时 | 按 OpenCLI 的说明在浏览器里登录 x.com | 在浏览器里，不是文件里的密钥；本工具不读取 | 否。确认办法：启用后 `pm-info doctor` 的“X 本机后端”一行，或自己执行一次 `opencli twitter search polymarket --limit 1 -f json` 看有没有结果 |
| `PM_INFO_NO_DOTENV` | 设为 `1` 时不读当前目录的 `.env`，也不读 Agent Reach 的配置文件（只用环境变量）。想确认“没有令牌”时的行为、又不想动 `.env` 时用 | 自己设置 | 环境变量 | 否 |
| `PM_INFO_NO_AGENT_REACH` | 设为 `1` 时不读 `~/.agent-reach/config.yaml` | 自己设置 | 环境变量 | 否 |

其余设置在 TOML 配置里。包内默认值是 `src/pm_information/defaults/config.toml`；自己的配置只写要改的键，示例见 `config/config.example.toml`：

```bash
pm-info --config my.toml x search --links 链接清单.txt
```

只属于自己这台机器的设置（例如默认启用本机会话后端、要采集的账号）写进 `config/local.toml` 或 `config/<名字>.local.toml`：这两种文件名已被 `.gitignore` 忽略，不会提交。

常用的键：`x.default_timeframe`、`x.keywords`、`x.term_variants`、`x.max_cost_usd`、`x.search_source`、`x.cli.enabled`、`x.cli.backend`、`x.cli.min_interval_seconds`、`x.cli.max_calls_per_run`、`x.cli.fallback_accounts`、`x.cli.remote_queries`、`x.collect.*`、`notion.version`、`github.per_query`、`github.key_strategy`、`github.key_data`、`github.key_min_relevance`、`github.seeds`、`wallets.exclude`、`wallets.max_links`、`wallets.negative_cache_days`。配置和规则文件在读入时就检查：类型不对（该写数字的地方写了字符串）、正则写错、TOML 写错，都会指出是哪一项，退出码 2。要换路线规则或评估需求，在配置里写：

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
| `out/x/search_results.csv` | `query, url, post_id, status, author, published_at, matched, matched_terms, excerpt, completeness, source, checked_at, likes, views`（后两列只有本机会话后端会填；`source` 是 `links+oembed`、`x_api_recent` 或 `cli:<工具>:<子命令>`） |
| `out/x/search_links.txt` | `x search --source cli` 命中的帖子链接，每行一个 |
| `out/x/collect/<UTC 日期>/` | `x collect` 的 `digest.json`、`digest.md`、`collect_summary.json`（元数据里的 `mode`、`search_ok`、`search_failed`、`aborted` 见“使用场景 5”）；采集中止而当天已有完整清单时另写 `digest.aborted.json`、`digest.aborted.md` |
| `out/evidence/evidence.jsonl` | `id, doc_id, source_url, source_type, author, published_at, completeness, block_type, snippet` |
| `out/routes/routes.md`、`routes.json` | 每份资料的主路线、全部路线、得分和依据 |
| `out/wallets/wallet_mentions.csv` | `wallet, source_url, source_type, author, published_at, context, first_seen_at` |
| `out/wallets/wallet_leads.csv` | `wallet, via, handle, profile_url, short_link, source_url, author, published_at`；`via` 是 `text`（正文里写明）、`link`（主页链接里带地址）或 `profile`（按用户名查到） |
| `out/wallets/wallet_leads.txt`、`profile_links.csv`、`link_cache.json` | 去重后的钱包地址（每行一个）；每个个人主页的查询结果（`profile_url, handle, wallet, status, short_link, source_url`）；短链接和用户名的查询缓存（`failed` 一栏是上次没有问成的名单，`own_fault` 一栏是其中看得出是条目自己有问题的，见“使用场景 8”） |
| `out/github/` | 候选清单、原始采集记录（`raw/`）、评估结果和报告（见上文） |

几条命令可以同时执行，写同一个输出目录（例如定时采集还没做完，又手工执行 `x batch`）：资料库（正文、`manifest.json` 和 `notion_state.json`）是加了文件锁再改的，谁的条目都不会丢。锁文件 `out/store/.lock` 是空的，不用管；进程结束或被杀掉，锁自动放开。`out/store/` 以外的文件每次整份重写，写到同一个文件时留下后写完的那一份，要都留就用 `--out` 分开写。下面几种仍然不要同时执行：

- 用到登录会话的命令（`x search --source cli`、`x collect`、`x save --adapter cli`）：调用间隔是每条命令各算各的，见“使用场景 5”。
- 两条带 `--expand-links` 或 `--resolve-profiles` 的 `wallets export`：同样的条目会各问一遍，`link_cache.json` 只留后写完的那一份。
- 把同一条内容推送到 Notion 的两条命令：会建出两个页面。
- 没有文件锁的地方（Windows 上没有 `fcntl`，有的网络盘不支持）的任何两条命令：那里不加锁，清单会丢条目。

CSV 里来自帖子或别人主页的文字列（`author`、`excerpt`、`context`、`handle`）如果以 `=`、`+`、`-`、`@` 开头，前面会加一个单引号：表格软件会把这样的单元格当成公式执行。钱包地址、链接、编号和数字列不动。`digest.md` 的表格单元格里，`|`、`[`、`]`、`!`、`<`、`>`、反引号和反斜杠前面加了反斜杠，帖子里的 Markdown 和 HTML 不会被渲染。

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
.venv/bin/python scripts/verify_newstd.py --skip-github --x-backend auto   # 可选：另外用本机已登录的 X 会话检索一遍
```

脚本逐步打印结果，并把计数和状态写到 `out/verify_newstd/verify_newstd_summary.json`。退出码：0 是必做步骤全部通过，1 是有步骤未通过（`failed`），4 是没有未通过的、但有步骤是 `degraded`（见下），不能当成通过。一次完整运行的结果样例见 `examples/newstd_verify_summary.json`（v1.1.0，2026-12-24，带 `--x-backend auto`：九个步骤全部通过）。帖子和仓库随时可能被删除或改名，所以数量会变化；判定标准是每一步都成功执行并有明确状态，不是数量与样例相同。

说明：X 的关键词检索没有令牌时走“链接清单”路径。`examples/newstd_x_links_5min.txt` 里的链接是 2026-12-24 用通用搜索引擎检索这两个关键词得到的，只含公开帖子的链接。

`--x-backend auto|opencli|twitter-cli` 增加一个可选步骤 `x-cli-search`：经本机会话后端检索同样两个关键词，再用官方嵌入接口逐条核对命中的链接。核对命令正常结束、核对的条数等于命中的条数、至少一条 `ok`、没有 `error`，`not_found` 加 `unavailable` 不超过命中数的一半才算通过（后端返回的帖子，官方接口说不存在或看不了的不能占多数）；各状态的数量写在摘要的 `link_statuses` 里。开始前会删掉这一步上一次留下的结果文件。默认是 `off`，别人照这一节跑验证时不会在不知情的情况下用到自己的登录会话。本机确实没有可用的工具（没装，或装着的都没登录）时，这一步才记为跳过；站内搜索不可用时不会记为跳过，也不会记为通过。`auto` 选中的工具没登录、另一个却能用，记为未通过；指定的工具没装或没登录、本机却还装着另一个，也记为未通过，不会擅自去用另一个的登录会话。检索到一半才报没登录的，工具已经用上了（哪怕前面几个词都是 0 条），同样是未通过。摘要里只有计数、工具名和方式：`"mode": "search"` 是站内搜索；`"mode": "timeline_fallback"` 是站内搜索不可用、改读了账号时间线加本地过滤，这时别的条件都满足也只记 `degraded`，不记 `passed`，整体结果同样是 `degraded`，退出码 4。

## 常见问题

- **为什么保存下来的文字不全？** 默认适配器用的是官方嵌入接口，长帖会被截断，长文只有一个短链接。按“使用场景 2”保存网页后用 `--html`。
- **视频为什么没有下载地址？** 浏览器保存的网页里只有内部地址（`blob:`）。只有官方 API 会给出 mp4 地址。
- **`unavailable` 是什么？** 作者限制了嵌入（嵌入接口返回 403），或帖子受保护。这是正常结果，不会重试；可以自己保存网页后用 `--html`。
- **本机会话后端会不会替我发帖或读私信？** 不会。本工具只能发出“使用场景 5”表里那几种只读命令，别的在启动进程前就被拦下。但它调用的是第三方工具，白名单管不到工具自身的行为，账号风险见那一节。
- **为什么 `x search` 没有自动用本机的 OpenCLI？** 这条途径默认关闭。加 `--source cli`，或在自己的配置里设 `[x.cli] enabled = true`。
- **官方 API 要花多少钱？** 按量计费，写作时每读一条帖子约 0.005 美元。`x search` 会先估算，超过上限拒绝执行。
- **评估结果能直接照着用吗？** 不能。它是静态证据加 AI 复核，用来缩小范围。要用哪个项目，先在隔离环境里自己读代码、核对依赖。
- **5 分钟和 15 分钟怎么切换？** `x search`、`x collect` 和 `github search/evaluate` 都有 `--timeframe 5m|15m|all`。

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| `接口不可用：… 无法连接`，退出码 3 | 网络或代理问题。先跑 `pm-info doctor`；检查 `HTTPS_PROXY` |
| `这个文件是“网页，仅 HTML”保存的空壳` | 换成“网页，单个文件 (.mhtml)”重新保存 |
| `文件里没有编号为 … 的帖子` | 链接和保存的网页不是同一条帖子 |
| `正文被折叠（显示更多）` 的告警 | 在浏览器里展开全文后重新保存 |
| GitHub 步骤很慢或提示额度用完 | 设置 `GITHUB_TOKEN`；额度用完时工具会按接口给的重置时间等待。等待中按 Ctrl-C 会马上退出，已采集的记录保留 |
| `没有找到可用的 X 本机工具`，退出码 2 | 本机没装 OpenCLI 或 twitter-cli。按提示装一个，或改用 `--links` |
| `… 没有登录或会话已失效`、`twitter-cli 需要 TWITTER_AUTH_TOKEN 和 TWITTER_CT0`，退出码 2 | OpenCLI：在浏览器里重新登录 x.com。twitter-cli：更新这两个值（见“配置与环境变量”） |
| `站内搜索不可用 … 也没有配置后备账号`，退出码 3（`x collect` 读到了点名的账号时是 4） | 这个工具的搜索接口目前不能用。换另一个工具，或配置 `x.cli.fallback_accounts`，或改用 `--links` |
| `twitter-cli 也搜不了：没有登录或会话已失效`、`opencli 也搜不了：浏览器扩展没连上或适配器没加载` | 首选工具的站内搜索不可用，换过来的另一个工具也没准备好。命令照常做完，但内容只来自账号时间线，不是全站搜索。想恢复站内搜索，把那个工具登录好或打开浏览器再执行 |
| `被限流了，已停止`、`遇到了登录墙、限流或风控页面，已停止`，退出码 3 | 在浏览器里打开 x.com 看一眼是否正常，过一段时间再试。不要调小间隔，也不要换账号重试 |
| `opencli 现在用不了 …，已停止：浏览器扩展没连上或适配器没加载`，退出码 3 | 打开装了 OpenCLI 扩展的浏览器，确认扩展已启用。先运行 `pm-info doctor`；还不行就运行 OpenCLI 自己的诊断命令 `opencli doctor`。这不是版本问题，不用换版本。做到一半才报的：扩展、浏览器或它用的那个标签页中途关掉了 |
| `opencli … 超时、连不上、浏览器会话被占用或对方服务端出错，已停止`，退出码 3 | 看一眼浏览器：x.com 能不能正常打开，有没有弹窗把页面挡住，是不是还有别的 `opencli` 命令在跑。处理好、过一段时间再执行 |
| `… 的接口返回 404：可能是工具的查询编号过期，也可能是帖子不存在`，退出码 4 | 先用默认适配器存同一条链接：能打开，说明帖子还在，是工具的接口过期了，等它更新或换另一个工具；默认适配器也说不存在，才是真的没有了 |
| `… 报告登录的账号被封禁、锁定或受限`，退出码 2 | 工具用的那个 X 账号自己被封禁或锁定了（不是某条帖子不可见）。在浏览器里登录 x.com 处理 |
| `… 以退出码 N 结束，标准输出里却没有错误说明` | 工具自己报告失败，但没有说原因。先单独执行一次同样的工具命令看它的提示；常见原因是没登录或浏览器扩展没连上 |
| `x.cli.min_interval_seconds 要写成不小于 2 的数` 之类，退出码 2 | `[x.cli]` 里的数值超出范围（间隔不能低于 2 秒，超时要大于 0，调用上限要是正整数） |
| `… 的输出格式不认识（退出码 N …）` | 退出码是 0：多半是第三方工具升级后改了输出，换回“使用场景 5”里写的版本。退出码不是 0：工具没能正常运行，单独执行一次同样的工具命令看它的提示。已取回的结果照常保留 |
| `opencli 启动失败（退出码 127）…`、`twitter-cli 启动失败（FileNotFoundError）` | 工具装着，但运行它的 node 或 Python 找不到了：cron 的 PATH 里没有 node，或者它的虚拟环境被删、Python 升级过。把 node 所在的目录加进 cron 的 PATH，或重新安装这个工具 |
| `展开短链接时被限流了 …，已停止` / `查用户名时连续 3 次没有问成，已停止`，退出码 3 | `wallets export --expand-links / --resolve-profiles` 问到一半，t.co 或 Polymarket 的用户搜索开始限流，或者暂时不可用。只停这一个主机，另一个的查询照常进行。已经问到的都写下来了，按提示里的时间等一等再执行，会接着做。提示出现了、退出码却是 0：没问成的只是上次就没问成的那几个，而且看得出是它们自己的问题（见“使用场景 8”里退出码的说明） |
| `短链接一个也没有展开` / `用户名查询全部失败`，退出码 3 | 这次问的只有一两个，都没有问成（403、5xx 或连不上）。结果文件已经写出，失败的没有进缓存，过一会儿重新执行会接着做。提示里写着“又拿一个以前答过的条目问了一次，也没有问成”的，是对方现在不可用；写着“分不清是它不可用，还是这几个自己的问题”的，是缓存里还没有答过的条目可以对照，先当作对方不可用，过一段时间再执行 |
| `这条命令最多要调用本机工具 N 次，超过上限` | 减少检索词或账号，或在自己的配置里调大 `x.cli.max_calls_per_run` |
| `配置文件 … 的 … 应该是数字，实际是字符串` 之类，退出码 2 | 配置或规则文件写错了，提示里有具体是哪一项 |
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
- 用本机会话后端时，检索词和账号列得越少越好，不要调小间隔；定时采集一天一次足够。它取回的帖子是 `partial`，重要的再用 `--html` 补一份完整的。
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

推送标签会触发 `.github/workflows/release.yml`：检查版本一致 → 跑 CI → 构建 wheel 和 sdist → 生成 `SHA256SUMS.txt` → 创建 Release（标题是标签名，正文首行是发布日期，其后是更新日志的对应章节）。已发布的标签和 Release 不修改、不删除；要修正就发新的补丁版本。修复用补丁号，兼容的新功能用次版本号，不兼容的改动用主版本号。

提交前运行 `python scripts/check_repo.py`：它检查暂存区里有没有密钥、本机路径、文档和数据文件。它认不出的情况（没有标签的私钥、没有标记键的工具原始输出、标签是 `token` / `api_key` 的值、看起来像占位符的真口令等）列在脚本开头的说明里：检查通过不等于一定没有问题。

## 免责声明

本项目只用于收集和整理公开信息，**不构成投资建议**。预测市场交易有亏损风险；帖子里的收益数字是作者自报的，未经核实。对第三方开源项目的评估是静态分析的结果，不能保证其安全或有效。使用 X、Notion、GitHub 的接口时请遵守各自的服务条款。可选的本机会话后端会调用第三方工具并使用你自己的 X 登录会话：它是否符合 X 的服务条款、账号可能受到的限制，由使用者自己判断和承担。

## 许可证

[MIT](LICENSE)
