# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。
开发中的改动先写在「未发布」下，发布时用 `python scripts/release.py prepare <版本号>` 移到新版本。

## [未发布]

## [1.1.0] - 2026-12-24

### 新增功能
- 可选的“本机会话后端”（默认关闭）：没有官方 API 令牌时，可以通过本机已安装的 OpenCLI 或 twitter-cli，用自己已登录的 X 会话只读地读取。
  接入方式参考 x-hotspots-daily 的采集部分。
  - `pm-info x search --source cli`：按关键词检索，本地过滤的规则与链接清单相同；另写一份只含命中链接的 `search_links.txt`，
    可以交给 `x verify-links` 独立核对。新增参数 `--source auto|links|api|cli`、`--save matched|all|none`、`--since YYYY-MM-DD`。
  - `pm-info x save <链接> --adapter cli`：读单条帖子；正文只有一个短链接（长文）时再读一次长文正文。
  - 站内搜索不可用时先换另一个工具，再不行改读配置里公开账号的最近帖子并在本地过滤；终端输出和结果表的 `source` 列都如实标明这不是全站搜索。
  - 只能发出固定的几种只读命令，启动进程前再核对一次；X 登录信息只传给 twitter-cli 子进程，不进命令行、不写文件；
    子进程拿不到本项目的其他令牌；调用之间有间隔，一条命令有调用次数上限，不重试、不并发，遇到限流就停。
  - “没有结果”和“出错”分开处理：第三方工具的输出看不懂时报错，不当成 0 条。
- `pm-info x collect`：经本机会话后端采集并整理成要点清单。按检索词和账号采集 → 按帖子编号去重 → 去掉转推、时间窗以外的和噪声 →
  按正则归类 → 按互动加权分排序并兼顾作者多样性，输出 `digest.json`、`digest.md`、`collect_summary.json`。
  内容处理流程迁移自 x-hotspots-daily；定时执行用系统的 cron，README 里有示例。
- `pm-info doctor` 增加“X 本机后端”一行：未启用时不查找工具、不启动进程；启用后也不读任何帖子；这一行不影响结论和退出码。
- 新配置：`x.search_source`、`[x.cli]`、`[x.cli.remote_queries]`、`[x.collect]`。新环境变量：`TWITTER_AUTH_TOKEN`、`TWITTER_CT0`
  （只有用 twitter-cli 时需要）、`PM_INFO_NO_AGENT_REACH`。README 的“配置与环境变量”一节给出完整清单：用途、从哪里得到、放在哪里、是否必填。
- 验证脚本 `scripts/verify_newstd.py` 增加 `--x-backend auto|opencli|twitter-cli`（默认 `off`）和可选步骤 `x-cli-search`。
- `pm-info wallets export --expand-links / --resolve-profiles / --max-links N`：钱包线索。帖子里很少直接写钱包地址，多数是放一个
  指向 Polymarket 个人主页的 `t.co` 短链接。新参数把短链接展开（只读第一跳，不访问目标网站），认出个人主页；链接里带地址的直接采用，
  是用户名的用 Polymarket 公开的用户搜索按名字查，只有恰好一个同名用户时才采用。输出 `wallet_leads.csv`（`wallet` 列可直接作为
  数据项目筛选的候选清单）、`wallet_leads.txt`、`profile_links.csv`，查询结果缓存在 `link_cache.json`。不加这些参数时行为和输出不变、不联网。
  新配置：`wallets.max_links`、`wallets.min_interval_seconds`、`wallets.profile_search_url`。

### 功能优化
- 本地资料库：完整度相同时按适配器决定保留哪一份（`html` = `api` > `cli` > `oembed`）。之后用默认适配器再存一遍，截断版不再覆盖已有的全文。
- 结果表 `search_results.csv` 末尾增加 `likes`、`views` 两列（只有本机会话后端会填，其他来源留空）。
- 配置文件和规则文件在读入时就检查类型和正则，写错了会指出是哪一项，不再等到用的时候才出错。
- GitHub 采集和 HTTP 重试的等待可以被中断：等限速重置时按 Ctrl-C 会马上退出，没开始的任务取消，已采集的记录保留。
- 评估：改名前后两个名字都在候选里时，同一个仓库只评估一次、只占一个重点项目名额；评分表里另一条写明原因。
- 上传检查脚本 `scripts/check_repo.py` 能认出更多内容：X 登录 Cookie 的各种写法、96 位以上的十六进制串、带标签的密钥或口令
  （`*_PASSWORD=…`、`private_key: …` 等，占位符除外）、`Authorization: Bearer …` 行、AWS / Slack / JWT 等常见令牌、助记词、
  带连字符的 Notion 编号、采集工具原始输出的键名、`.out` / `.err` 文件、`credentials.json` 之类的敏感文件名；UTF-16 文件先转码再检查。
  没有任何标签的 64 位十六进制私钥仍然认不出（它和交易哈希长得一样）。
  后来又补了浏览器导出的 Cookie JSON（`name` / `value` 可以不在同一行）、Netscape 格式的 cookie 文件、`--auth-token 值` / `--ct0 值`、
  元组和列表的写法；`0x` 开头的长十六进制（签名、调用数据）不再报成“疑似 X ct0”；认不出的情况列在脚本开头的说明里。
- 上传检查和 `.gitignore` 都拦住编辑器的交换文件和备份文件（`.*.swp`、`*~`、`#…#`）：编辑器开着 `.env` 时留下的 `..env.swp` 里有密钥原文，
  以前它的名字既不被忽略规则匹配，也不被“环境变量文件”规则匹配。
- 本机会话后端：传给第三方工具的环境变量再收紧，名字里带 `TOKEN`、`SECRET`、`PASSWORD`、`PASSWD`、`COOKIE`、`CREDENTIAL`、`API_KEY`、
  `APIKEY`、`PRIVATE_KEY` 的一律不传（`TWITTER_AUTH_TOKEN`、`TWITTER_CT0` 仍然只给 twitter-cli）。
- 本机会话后端：`[x.cli]` 的 `min_interval_seconds`（不低于 2）、`timeout_seconds`（大于 0）、`max_calls_per_run`（正整数）
  在使用前检查，写成 `nan`、`inf`、负数或低于下限是配置错误（退出码 2）；间隔低于 2 秒不再悄悄按 2 秒执行。
  检索词拒绝全部控制字符和 U+2028、U+2029。
- `x collect`：`digest.json` 和 `collect_summary.json` 记录成功和失败的检索次数（`search_ok`、`search_failed`）；
  `mode` 多了一个取值 `accounts_only`（检索全部出错，内容只来自点名账号的时间线），`digest.md` 抬头写明“不是全站搜索”。
  `--account` 和 `[x.collect] accounts` 点名的账号不按关键词过滤，即使它同时是后备账号；同一个账号一次运行只读一次。
- `x collect`、`x search --source cli`、`wallets export --expand-links`：按 Ctrl-C 或出现预料之外的错误时，已取回的结果和缓存先写盘再退出；
  钱包线索的缓存每新增 20 个结果写一次。
- `x search`：命令行上明确给了 `--links` 时，它优先于配置里的 `x.search_source`。
- 钱包线索：`not_found`、`ambiguous` 的缓存带查询时间，超过 `wallets.negative_cache_days`（新配置，默认 7）天重新查；
  `--max-links` 的检查提到写任何文件之前；写进 `wallet_leads.*` 的地址都校验格式。
- CSV 里以 `=`、`+`、`-`、`@` 开头的第三方文字单元格（`author`、`excerpt`、`context`、`handle`）前面加单引号，避免被表格软件当成公式；
  `digest.md` 的表格单元格转义 `[`、`]`、`!`、`<`、`>`、反引号和反斜杠。
- 验证脚本的 `x-cli-search` 步骤真的核对链接：至少一条 `ok`、没有 `error`，`not_found` 加 `unavailable` 不超过命中数的一半才算通过。
- 测试：给启动第三方工具的那个函数加了真实启动子进程的测试（执行的是 Python 自己）；自检那一条在不是 git 仓库的目录里跳过。

### 问题修复
- 脱敏：`ct0=…`、`TWITTER_CT0=…`、`twitter_ct0: …`、`Cookie: …` 里的值现在会被隐去；两个 X 登录变量在启动时就登记。
- 证据包：证据编号只取决于资料自己，资料库里加入别的资料不会再让已有编号变掉；一份资料超过 999 个块时后面的不再被丢弃；
  整合文档里 `#标签 …` 这种 `#` 后面没有空格的行不再被当成标题跳过。
- 钱包清单：区块浏览器 `/token/`、`/tx/` 链接里的地址不再被当成钱包；`0X` 大写前缀的地址也能识别。
- `github evaluate --manual`：复核文件里有不认识的结论词、或文件不是合法的 JSON 时，在改写任何输出之前报参数错误（退出码 2）。
- `github search`：检索到一半被限速时，先把已经得到的候选写进 `candidates.json`（标了 `partial`）再以退出码 3 结束。
- 退出码：链接清单不存在或不是 UTF-8（`x batch`、`x verify-links`、`x search --links`）、`x save --html` 指向的文件不存在、
  规则文件的 TOML 或正则写错、配置值类型不对，现在都是 2（原来是 1）。
- `.env`：忽略开头的 UTF-8 BOM，认 `export KEY=…`，去掉“空格加 #”后面的注释（引号里的 `#` 不动）。
- Notion：单段 2000 字符的上限改按 UTF-16 编码单元计（与 Notion 的算法一致），不会把一个字符拆成两半；超过 100 段富文本的代码块拆成多个代码块。
- “不可用”状态的说明不再写死“嵌入接口返回 403”。
- 钱包线索：展开短链接时对方返回 429、403、5xx，或给了一个没有跳转目标的页面，不再被当成“没有目标”永久写进缓存；
  只有 404、410 算“没有这个链接”。这次新展开的全部失败、或这次新查的用户名全部失败，退出码是 3（结果文件照样先写出）。
  缓存文件被改坏时不再崩溃，逐项校验后不合格的当作没有缓存；搜索接口回应的格式不认识时记 `failed`，不缓存成“没有这个人”。
  两个同名用户里只有一个有钱包地址时是 `ambiguous`（原来会采用那个地址）；地址里有反斜杠的个人主页链接不认。
- 本机会话后端：给的是长文地址而长文正文没取到时，资料标 `partial` 加 `article_link_only`（原来会标成 `full` 的普通帖），
  读长文时的工具错误写进告警；“工具说没有这篇长文”和“工具出错”分开处理。只有 x.com / twitter.com 的长文地址才触发读长文；
  列表里带媒体的纯链接帖不再标 `article_link_only`。
- 本机会话后端：工具退出码非 0、标准输出却像正常结果（例如空列表）时按出错处理，不当成 0 条或帖子不存在。
- 本机会话后端的错误分类：错误代码只是状态码（`429`、`HTTP_429`、`401`、`503` 等）时也能认出，遇到限流立刻停下；
  登录账号自己被封禁或锁定是登录问题（退出码 2），不再记成“帖子不可用”；消息里碰巧有 “not found”（找不到浏览器等）
  不再被当成“站内搜索返回 404”或“帖子不存在”。
- 本机会话后端：返回的条目字段形状不认识（列表里是对象、数字大得转不了）时计入无效条目，不再以 `TypeError` / `OverflowError` 退出；
  判断“全部无效”时不把转推算在内；引用帖的编号不是数字时丢弃这条引用并告警。
- 脱敏：错误消息先脱敏再截短（原来先截短，跨过截断位置的密钥前半截会漏出来）；按键名脱敏的规则认单引号键名和带引号的值
  （Python 字典的 `'x-csrf-token': '…'`、shell 的 `KEY="…"`）。
- `x collect`：检索全部出错、只有账号时间线读到内容时，清单和摘要里不再写成 `mode: search`。
- 证据包：同一条帖子既单独存过、又作为引用帖嵌在别的资料里时，证据只从单独存的那一份出，编号对应的片段不再随遍历顺序变。

### 其他重要变更
- README 的边界说明改了：默认仍然不抓取网页、不使用任何登录会话；但现在有一条可选途径，在使用者明确选择时会使用其本机已登录的 X 会话。
  这条途径调用的是第三方工具，不是 X 官方接口，账号和服务条款方面的风险由使用者自己判断和承担。
- 证据编号的格式变了：`E-<完整的资料编号>-<序号>`（原来是资料编号的后 6 位）。升级后请重新执行 `pm-info evidence build`；
  已有整合文档里的旧式编号在只对应一份资料时仍能通过 `evidence check`，对应多份时会提示改用完整编号。
- x-hotspots-daily 的长图渲染、二维码校验和飞书发送没有迁移。
- `.gitignore` 增加 `config/local.toml` 和 `config/*.local.toml`，用来放本机的私有配置；`.env.example` 增加两个值为空的 X 登录变量。

## [1.0.0] - 2026-12-24

### 新增功能
- 命令行工具 `pm-info`：收集、整理、评估 Polymarket 策略信息，只读，不交易。
- X 帖子保存（`pm-info x save`）：三个适配器输出同一种内容模型，并如实标注完整度。
  默认用官方嵌入接口（免密钥，内容可能被截断）；`--html` 解析自己从浏览器保存的网页（.mhtml、.html 或复制的 outerHTML），
  保留标题、列表、引用帖、图片和视频的原始顺序；`--adapter api` 调用官方 API（需要令牌，按量计费）。
- 批量保存、链接检查和关键词检索（`x batch`、`x verify-links`、`x search`）：检索按周期参数化（`--timeframe 5m|15m|all`）；
  有令牌时先估算费用，超过上限拒绝执行；没有令牌时读取自己整理的链接清单，不抓取网页。
- 写入 Notion（`--to notion`）：原帖链接、原帖嵌入块、正文、元数据的固定顺序；每次请求不超过 100 个块、每段不超过 2000 字符；
  限速、按服务端提示等待、中断后续写、重复执行不新建页面；`--dry-run` 只输出将要发送的内容。
- 导入本地 Markdown（`import md`），生成证据包并检查整合文档的引用（`evidence build`、`evidence check`）。
- 策略路线归类（`routes`）和钱包地址清单（`wallets export`，输出 `wallet_mentions.csv`）。
- GitHub 开源项目检索与评估（`github search | collect | evaluate | report`）：只用 GitHub API 读取，固定到提交，
  不克隆、不安装、不运行；阶段 F 百分制初评和硬性门槛，阶段 G 的需求匹配、硬规则、恶意代码迹象（含 OSV 查询）、
  风险矩阵和推荐报告，每个得分带证据链接。
- `pm-info doctor` 检查各接口是否可用；兼容旧命令 `python x_to_notion/save_url.py "<链接>"`。

### 问题修复
发布前做了一次独立的代码审查，下面这些问题在 1.0.0 里已经修复，每一项都有回归测试：
- Notion：建页请求结果不确定时，只认标题完全相同的页面，不再把同一父页面下的其他页面当成刚建的；页面编号一拿到就记进本地状态，随后出错再重跑不会建出第二个页面；令牌被拒绝（401）和服务不可用（429、5xx）不再报成“找不到页面”。
- GitHub 采集：限速和服务端错误造成的缺口不再存成最终结果（原来会把仓库记成 `blocked` 或内容为空），这些仓库标为 `error`，重新执行时只重试它们；有仓库失败时退出码不再是 0；多线程下的请求间隔现在真正生效。
- 评估：有漏洞记录没能取到严重程度时，规则 R-07 不再判“通过”；查不到恶意包记录的详情时标为待复核，不再直接判为恶意包；依赖清单的写法出乎意料时跳过这一份，不再让整轮评估中断。
- 批量保存、链接检查、付费检索：某一条失败时，之前取到的结果照常保存并写进结果表。
- 退出码：X、Notion、GitHub 返回 429 或 5xx 时是 3（接口不可用），令牌被拒绝是 2；GitHub 搜索返回的不是 JSON 时不再报“参数错误”。
- 保存的网页：找到了帖子却没有解析出任何正文或媒体时，给出告警并把完整度标为 `partial`，不再标成 `full`。
- 链接清单里 Markdown 链接、带尖括号或句末标点的地址，现在能正确识别为帖子。
- Markdown 导入：`来源：https://…` 这类用全角冒号、值里又带冒号的行不再丢失。
- 引用检查：代码块没有结束时报告出来，不再跳过它后面的全部内容。
- 脱敏：`X_BEARER_TOKEN=…`、JSON 里的 `"token": "…"`、`Authorization: Basic …`、地址里的 `用户:口令@` 和 `?key=…` 都会被隐去；已知的密钥变量在启动时就登记，URL 编码后的写法同样隐去。
- `x_to_notion/save_url.py`：`--to=local` 这种写法现在会被识别，不会再被自动加上的 `--to notion` 覆盖。
- 新增环境变量 `PM_INFO_NO_DOTENV=1`：不读取 `.env`。验证脚本用它保证“没有令牌”的检查不会发起计费请求。

### 其他重要变更
- GitHub Actions：推送和 PR 时在 Python 3.11、3.12、3.13 上运行离线测试、上传内容检查和版本一致性检查；
  推送 `vX.Y.Z` 标签时自动发布 GitHub Release（wheel、sdist 和 SHA256SUMS.txt）。

