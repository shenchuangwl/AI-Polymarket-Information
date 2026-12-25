"""日志与脱敏。所有写到终端、日志和落盘记录里的文字都先经过 redact()。"""

from __future__ import annotations

import logging
import re
import sys
from urllib.parse import quote, quote_plus

_SECRETS: set[str] = set()

# 名字里带这些词的键，后面的值一律隐去（X_BEARER_TOKEN=…、"access_token": "…"、?key=…、ct0=…、Cookie: … 等）。
# 键和值带不带引号、带单引号还是双引号都认：JSON、Python 字典的写法（'x-csrf-token': '…'）、shell 的 KEY="…"。
# 键名是一整段字母、数字、点、横线、下划线。每一段只从开头认一次、一口气读到头（++ 不回退），所以多长的文字都只扫一遍；
# 也就不用给键名限长：限了长，超长键名后面的值会漏出来
_CHAR = r"[A-Za-z0-9_.-]"
_KEY = (rf"(?<!{_CHAR})(?={_CHAR}*?(?:api[_-]?key|apikey|token|secret|password|passwd|private[_-]?key|mnemonic|ct0|cookie|csrf))"
        rf"{_CHAR}++")
_PATTERNS = [
    (re.compile(r"(?i)(authorization\"?\s*[:=]\s*\"?(?:bearer|basic|token)\s+)[^\"\s,}]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._%~+/=-]{8,}"), r"\1***"),
    (re.compile(r"\b(?:ntn_|secret_)[A-Za-z0-9]{8,}"), "***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"), "***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"(?i)(" + _KEY + r"[\"']?\s*[=:]\s*\")[^\"]+"), r"\1***"),                         # "token": "…"、KEY="…"
    (re.compile(r"(?i)(" + _KEY + r"[\"']?\s*[=:]\s*')[^']+"), r"\1***"),                           # 'token': '…'、KEY='…'
    (re.compile(r"(?i)(" + _KEY + r"[\"']?\s*[=:]\s*)(?!\*\*\*)[^&\s\"',}]+"), r"\1***"),           # KEY=… / KEY: …
    # 元组和列表：('ct0', '…')、["x-csrf-token", "…"]。值里要有数字：一串键名的清单不算
    (re.compile(r"(?i)([\"']" + _KEY + r"[\"']\s*,\s*[\"'])(?=[^\"']*[0-9])[^\"']{8,}"), r"\1***"),
    # 浏览器导出的 Cookie：{"name": "ct0", …, "value": "…"}，两个键谁在前都算
    (re.compile(r"(?i)([\"']name[\"']\s*:\s*[\"']" + _KEY + r"[\"'][^{}]{0,400}?[\"']value[\"']\s*:\s*[\"'])[^\"']+"), r"\1***"),
    (re.compile(r"(?i)([\"']value[\"']\s*:\s*[\"'])[^\"']+([\"'][^{}]{0,400}?[\"']name[\"']\s*:\s*[\"']" + _KEY + r"[\"'])"),
     r"\1***\2"),
    # 登录 Cookie 的名字后面隔着空格、制表符或 URL 编码的等号：--ct0 …、cookie 文件、ct0%3D…。值要像密钥：16 位以上，带数字
    (re.compile(r"(?i)((?:(?:auth|csrf)[_-]?token|(?<![A-Za-z0-9])ct0)[\"']?(?:[ \t]+[\"']?|%3D))"
                r"(?=[A-Za-z%._~+/=-]*[0-9])[A-Za-z0-9%._~+/=-]{16,}"), r"\1***"),
    (re.compile(r"(?i)([?&]key=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(?i)(\"?(?:authorization|x-api-key)\"?\s*[:=]\s*\"?)(?!\*\*\*|bearer |basic |token )[^\"\s,}]+"),
     r"\1***"),
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)"), r"\1***\2"),                             # 地址里的 用户:口令@
]


def register_secret(value: str | None) -> None:
    """登记一个运行时读到的密钥值；之后任何输出里出现它（包括 URL 编码后的写法）都会被替换。"""
    if value and len(value) >= 6:
        _SECRETS.update({value, quote(value, safe=""), quote_plus(value)})


def redact(text: object, limit: int | None = None) -> str:
    """limit：只要前面这么多个字符。先换掉登记过的值再截：反过来的话，正好跨在截断处的密钥只剩半截，就认不出来了。"""
    out = str(text)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        out = out.replace(secret, "***")
    if limit is not None:
        out = out[:limit]
    for rx, repl in _PATTERNS:
        out = rx.sub(repl, out)
    return out


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def get_logger(name: str = "pm_information") -> logging.Logger:
    return logging.getLogger(name)


def setup(verbose: bool = False) -> logging.Logger:
    logger = get_logger()
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_RedactingFormatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        logger.addHandler(handler)
        logger.propagate = False
    logger.setLevel(logging.DEBUG if verbose else logging.WARNING)
    return logger
