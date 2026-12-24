"""日志与脱敏。所有写到终端、日志和落盘记录里的文字都先经过 redact()。"""

from __future__ import annotations

import logging
import re
import sys

_SECRETS: set[str] = set()

_PATTERNS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._%~+/=-]{8,}"), r"\1***"),
    (re.compile(r"\b(?:ntn_|secret_)[A-Za-z0-9]{8,}"), "***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"), "***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"(?i)\b((?:api[_-]?key|apikey|access[_-]?token|token|secret|password)=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(?i)(\"?(?:authorization|x-api-key)\"?\s*[:=]\s*\"?)[^\"\s,}]+"), r"\1***"),
]


def register_secret(value: str | None) -> None:
    """登记一个运行时读到的密钥值；之后任何输出里出现它都会被替换。"""
    if value and len(value) >= 6:
        _SECRETS.add(value)


def redact(text: object) -> str:
    out = str(text)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        out = out.replace(secret, "***")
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
