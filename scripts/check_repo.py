#!/usr/bin/env python3
"""提交前检查：只看 git 索引里的内容（即将提交的版本）。发现问题时退出码为 1，且不打印命中的值。

正则用 re.ASCII：否则密钥紧跟在汉字后面时，\\b 不算边界，会漏检。
UTF-16 的文件先转码再检查。

认不出的情况（检查通过不等于一定没有问题）：
- 没有任何标签的 64 位十六进制私钥：它和交易哈希、条件编号长得一样。
- 采集工具的原始输出里没有标记键的那几种，例如 opencli 的长文输出只有 author / content / title / url 四个键；
  写进 .py 文件的原始输出、转义后嵌在别的 JSON 字符串里的原始输出，也不拦。
- “带标签的密钥或口令”只认 password、secret、private_key 这类标签，标签是 token、api_key 的不在其中
  （常见服务的令牌靠各自的前缀规则认，没有固定前缀的认不出）。
- 占位符词表很宽：值里含有 test、secret、your、example、sample 等字样的一律当成占位符放行，哪怕它是真的口令；
  值里有 # 之类不在字符表里的符号时，只按符号前面那一段判断。
- 没有 BOM、以中文为主的 UTF-16 文件：按 UTF-8 读，内容认不出来。
- X 登录 Cookie 靠名字（auth_token、ct0）认；不带名字的只认 96 位以上的小写十六进制，更短的、大写的认不出。"""
from __future__ import annotations

import codecs
import re
import subprocess
import sys
from pathlib import PurePosixPath

DOCS_ALLOWED = {"README.md", "CHANGELOG.md", "LICENSE"}
DOC_EXT = {".md", ".rst", ".html", ".htm", ".mhtml", ".mht", ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx"}
DATA_EXT = {".csv", ".parquet", ".duckdb", ".sqlite", ".sqlite3", ".db", ".jsonl", ".gz", ".7z", ".zip", ".log",
            ".out", ".err"}
CODE_EXT = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php",
            ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".sol", ".scala"}
MAX_BYTES = 1_000_000
SENSITIVE_NAME = (r"(?i)^(?:credentials?|secrets?|tokens?|cookies?|notion_state|service[-_]?account[\w-]*)"
                  r"\.(?:json|ya?ml|toml|txt|ini|env)$|^id_(?:rsa|dsa|ecdsa|ed25519)$"
                  r"|\.(?:pem|key|p12|pfx|keystore|jks)$|^\.(?:npmrc|pypirc|netrc)$")
# 编辑器的交换文件和备份文件：开着 .env 时留下的 ..env.swp 里有密钥原文，而它的名字不以 .env 开头
EDITOR_LEFTOVER = r"^\..*\.sw[a-p]$|~$|^#.*#$"
RULES = {
    "Notion 令牌": r"\b(?:ntn_|secret_)[A-Za-z0-9]{20,}",
    "API 令牌": r"\bsk-[A-Za-z0-9_-]{24,}|\bAIza[0-9A-Za-z_-]{35}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}",
    "云服务或第三方令牌": r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])|\bxox[baprs]-[0-9A-Za-z-]{10,}"
                  r"|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|\b[sr]k_live_[0-9A-Za-z]{16,}"
                  r"|(?<![0-9])\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"
                  r"|discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}|\bnpm_[A-Za-z0-9]{36}\b"
                  r"|\bpypi-AgE[A-Za-z0-9_-]{20,}|\bya29\.[A-Za-z0-9_-]{20,}|\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}",
    "疑似 Etherscan 密钥": r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{34}\b",
    "疑似密钥或 Notion 编号（32 位十六进制）": r"(?<![0-9A-Za-z])[0-9a-fA-F]{32}(?![0-9A-Za-z])",
    "疑似 Notion 编号（带连字符）": r"(?<![0-9a-fA-F-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
                         r"-[0-9a-fA-F]{12}(?![0-9a-fA-F-])",
    "疑似交易所密钥（64 位字母数字）": r"(?<![0-9A-Za-z])(?=[0-9A-Za-z]*[G-Zg-z])(?=[0-9A-Za-z]*\d)[0-9A-Za-z]{64}(?![0-9A-Za-z])",
    "X Bearer 令牌": r"\bA{16,}[A-Za-z0-9%]{40,}",
    "Authorization 请求头": r"(?i)Authorization[\"']?\s*[:=]\s*[\"']?(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{24,}",
    "带密钥的节点地址": r"(?:infura\.io/v3|alchemy\.com/v2|quiknode\.pro)/[A-Za-z0-9_-]{16,}",
    "私钥": r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?i:private[_ ]?key)\w*[\"']?\s*[:=]\s*[\"']?(?:0x)?[0-9a-fA-F]{64}\b",
    "助记词": r"(?i)(?:mnemonic|seed(?:[ _-]?phrase)?|recovery[ _-]?phrase|助记词)\W{1,12}(?:[a-z]{3,8}[ ,]+){11,23}[a-z]{3,8}\b",
    # 两种写法并存。前一种：冒号或等号，两边空格多少都算（对齐用的长空格）。后一种：隔着几个别的分隔符——
    # 'auth_token', '…'、auth_token=['…']、cookie 文件里的制表符、--auth-token …
    "X 登录 Cookie": r"(?i)(?:auth[-_]?token|ct0)(?:[\"']?\s*[:=]\s*[\"']?|[\s:=,\"'\[\]()]{1,8})[0-9a-f]{32,}",
    # 0x 开头的不算：那是链上的签名（130 位）或调用数据
    "疑似 X ct0（96 位以上十六进制）": r"(?<![0-9a-fA-F])(?<!0[xX])[0-9a-f]{96,}(?![0-9a-fA-F])",
    "本机路径": r"(?<![\w.~-])/(?:home/[a-z]|Users/[A-Za-z]|data\d+/|tmp/claude-)|\b[A-Za-z]:\\\\?(?:Github|Users)",
    "Notion 页面链接": r"notion\.(?:so|com|site)/\S*[0-9a-f]{32}",
    "邮箱": r"\b[\w.+-]+@(?!users\.noreply\.github\.com|example\.|github\.com|mhtml\.blink)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b",
}
# 带标签的赋值：DB_PASSWORD=…、private_key: "…"、client_secret = '…'。值要同时有字母和数字，且不是占位符
LABELLED = re.compile(
    r"(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]*(?:private[_-]?key|secret[_-]?key|(?:api|client)[_-]?secret|mnemonic"
    r"|seed[_-]?phrase|passphrase|password|passwd)[A-Za-z0-9_]*[\"']?\s*[=:]\s*(?P<quote>[\"']?)"
    r"(?P<value>[A-Za-z0-9+/=_.:@!$%^&*~-]{8,})", re.ASCII)
PLACEHOLDER = re.compile(r"(?i)^[<$%{*]|your|example|sample|dummy|fake|test|placeholder|change_?me|secret|passw|xxx|\.\.\.")
# 第三方采集工具原始输出里才有的键名：这类文件带着别人的帖子和账号信息，不能提交（用 Python 现造的测试样例不算）
RAW_OUTPUT = re.compile(r"\"(?:media_posters|createdAtLocal|profileImageUrl|retweetedBy|quoted_tweet)\"\s*:")
# 浏览器导出的 Cookie（JSON）：同一个对象里 name 是 auth_token / ct0，value 是一长串十六进制。两个键常常不在同一行
_HEX_VALUE = r"\"value\"\s*:\s*\"[0-9a-fA-F]{32,}\""
_COOKIE_NAME = r"\"name\"\s*:\s*\"(?:auth_token|ct0)\""
COOKIE_EXPORT = re.compile(_COOKIE_NAME + r"[^{}]{0,400}?" + _HEX_VALUE + "|" + _HEX_VALUE + r"[^{}]{0,400}?" + _COOKIE_NAME,
                           re.ASCII)


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def decode(body: bytes) -> str:
    """UTF-16（有没有 BOM 都算）先转码；其余按 UTF-8 读，读不了的字节跳过。"""
    if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return body.decode("utf-16", "ignore")
    head = body[:4096]
    if len(head) >= 8:
        even, odd = head[0::2].count(0), head[1::2].count(0)
        if odd > len(head) // 4 > even:                    # 西文为主的 UTF-16：每隔一个字节是 0
            return body.decode("utf-16-le", "ignore")
        if even > len(head) // 4 > odd:
            return body.decode("utf-16-be", "ignore")
    return body.decode("utf-8-sig", "ignore")


def labelled_secret(line: str, code: bool) -> bool:
    for m in LABELLED.finditer(line):
        value = m.group("value")
        if code and not m.group("quote"):                  # 代码里等号后面多半是表达式：只认带引号的字面量
            continue
        if PLACEHOLDER.search(value) or not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
            continue
        return True
    return False


def check_file(name: str, body: bytes) -> list[str]:
    problems = []
    path = PurePosixPath(name)
    suffix = path.suffix.lower()
    fixture = name.startswith("tests/fixtures/")
    if suffix in DOC_EXT and name not in DOCS_ALLOWED and not fixture:
        problems.append(f"{name}: 文档不在白名单内")
    if suffix in DATA_EXT and not fixture:
        problems.append(f"{name}: 数据或归档文件")
    if path.name.startswith(".env") and path.name != ".env.example":
        problems.append(f"{name}: 环境变量文件")
    if re.search(SENSITIVE_NAME, path.name):
        problems.append(f"{name}: 敏感文件名")
    if re.search(EDITOR_LEFTOVER, path.name):
        problems.append(f"{name}: 编辑器交换或备份文件")
    if len(body) > MAX_BYTES:
        problems.append(f"{name}: 超过 {MAX_BYTES} 字节")
    if name == "scripts/check_repo.py":
        return problems
    text = decode(body)
    for m in COOKIE_EXPORT.finditer(text):                 # 报在值所在的那一行
        value = re.search(_HEX_VALUE, m.group(0), re.ASCII)
        problems.append(f"{name}:{text.count(chr(10), 0, m.start() + value.start()) + 1}: X 登录 Cookie")
    for no, line in enumerate(text.splitlines(), 1):
        problems += [f"{name}:{no}: {label}" for label, rx in RULES.items() if re.search(rx, line, re.ASCII)]
        if labelled_secret(line, suffix in CODE_EXT):
            problems.append(f"{name}:{no}: 带标签的密钥或口令")
        if suffix != ".py" and RAW_OUTPUT.search(line):
            problems.append(f"{name}:{no}: X 采集工具的原始输出")
    return problems


def main() -> int:
    problems = []
    for name in filter(None, git("ls-files", "-z").decode().split("\0")):
        problems += check_file(name, git("show", f":{name}"))
    print("\n".join(problems) or "ok: 索引内没有发现禁止上传的内容")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
