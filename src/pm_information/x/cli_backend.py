"""可选的“本机会话后端”：通过本机已安装的第三方命令行工具（OpenCLI 或 twitter-cli），
用使用者自己已登录的 X 会话读取内容。默认关闭；只有使用者明确选择时才会启动这些工具。

- 只读：能发出的命令只有 COMMANDS 表里的几种，表外的在启动进程之前就被拦下。
- 登录信息只放进 twitter-cli 子进程的环境，不进命令行、不写文件、不写回本进程的环境。
- 工具的标准错误和原始输出不转发、不记日志、不落盘。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

AGENT_REACH_CONFIG = Path.home() / ".agent-reach" / "config.yaml"


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], dict[str, str], float], Completed]      # (argv, env, timeout)


def default_runner(argv: list[str], env: dict[str, str], timeout: float) -> Completed:
    """真正启动子进程的唯一位置。不经过 shell；标准输入接空设备，工具想交互式提问时立即失败，不会挂住。"""
    p = subprocess.run(argv, env=env, timeout=timeout, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, shell=False)
    return Completed(p.returncode, p.stdout or "", p.stderr or "")


def default_which(name: str) -> str | None:
    return shutil.which(name)
