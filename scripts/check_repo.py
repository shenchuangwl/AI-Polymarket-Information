#!/usr/bin/env python3
"""提交前检查：只看 git 索引里的内容（即将提交的版本）。发现问题时退出码为 1，且不打印命中的值。

正则用 re.ASCII：否则密钥紧跟在汉字后面时，\\b 不算边界，会漏检。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import PurePosixPath

DOCS_ALLOWED = {"README.md", "CHANGELOG.md", "LICENSE"}
DOC_EXT = {".md", ".rst", ".html", ".htm", ".mhtml", ".mht", ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx"}
DATA_EXT = {".csv", ".parquet", ".duckdb", ".sqlite", ".sqlite3", ".db", ".jsonl", ".gz", ".7z", ".zip", ".log"}
MAX_BYTES = 1_000_000
RULES = {
    "Notion 令牌": r"\b(?:ntn_|secret_)[A-Za-z0-9]{20,}",
    "API 令牌": r"\bsk-[A-Za-z0-9_-]{24,}|\bAIza[0-9A-Za-z_-]{35}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}",
    "疑似 Etherscan 密钥": r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{34}\b",
    "疑似密钥或 Notion 编号（32 位十六进制）": r"(?<![0-9A-Za-z])[0-9a-fA-F]{32}(?![0-9A-Za-z])",
    "疑似交易所密钥（64 位字母数字）": r"(?<![0-9A-Za-z])(?=[0-9A-Za-z]*[G-Zg-z])(?=[0-9A-Za-z]*\d)[0-9A-Za-z]{64}(?![0-9A-Za-z])",
    "X Bearer 令牌": r"\bA{16,}[A-Za-z0-9%]{40,}",
    "带密钥的节点地址": r"(?:infura\.io/v3|alchemy\.com/v2|quiknode\.pro)/[A-Za-z0-9_-]{16,}",
    "私钥": r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?i:private[_ ]?key)\w*[\"']?\s*[:=]\s*[\"']?(?:0x)?[0-9a-fA-F]{64}\b",
    "X 登录 Cookie": r"\b(?:auth_token|ct0)\b[\"']?\s*[:=]\s*[\"']?[0-9a-f]{32,}",
    "本机路径": r"(?<![\w.~-])/(?:home/[a-z]|Users/[A-Za-z]|data\d+/|tmp/claude-)|\b[A-Za-z]:\\\\?(?:Github|Users)",
    "Notion 页面链接": r"notion\.(?:so|com|site)/\S*[0-9a-f]{32}",
    "邮箱": r"\b[\w.+-]+@(?!users\.noreply\.github\.com|example\.|github\.com|mhtml\.blink)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b",
}


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def main() -> int:
    problems = []
    for name in filter(None, git("ls-files", "-z").decode().split("\0")):
        path, body = PurePosixPath(name), git("show", f":{name}")
        fixture = name.startswith("tests/fixtures/")
        if path.suffix.lower() in DOC_EXT and name not in DOCS_ALLOWED and not fixture:
            problems.append(f"{name}: 文档不在白名单内")
        if path.suffix.lower() in DATA_EXT and not fixture:
            problems.append(f"{name}: 数据或归档文件")
        if path.name.startswith(".env") and path.name != ".env.example":
            problems.append(f"{name}: 环境变量文件")
        if len(body) > MAX_BYTES:
            problems.append(f"{name}: 超过 {MAX_BYTES} 字节")
        if name == "scripts/check_repo.py":
            continue
        for no, line in enumerate(body.decode("utf-8", "ignore").splitlines(), 1):
            problems += [f"{name}:{no}: {label}" for label, rx in RULES.items() if re.search(rx, line, re.ASCII)]
    print("\n".join(problems) or "ok: 索引内没有发现禁止上传的内容")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
