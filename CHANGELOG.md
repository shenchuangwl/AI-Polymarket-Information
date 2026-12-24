# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。
开发中的改动先写在「未发布」下，发布时用 `python scripts/release.py prepare <版本号>` 移到新版本。

## [未发布]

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

### 其他重要变更
- GitHub Actions：推送和 PR 时在 Python 3.11、3.12、3.13 上运行离线测试、上传内容检查和版本一致性检查；
  推送 `vX.Y.Z` 标签时自动发布 GitHub Release（wheel、sdist 和 SHA256SUMS.txt）。

