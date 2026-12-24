#!/usr/bin/env python3
"""兼容旧命令：python x_to_notion/save_url.py "<帖子链接>"（链接可以带 ?s=20 之类的参数）。

内部调用 pm_information：默认保存到本地资料库；设置了 NOTION_TOKEN 和 NOTION_PARENT_ID 时同时写入 Notion。
需要先安装本项目（pip install -e .），并在仓库目录运行。其余参数原样传给 `pm-info x save`。
"""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    try:
        from pm_information.cli import main as cli_main
        from pm_information.config import load_env_file
    except ImportError:
        print("找不到 pm_information：请先在仓库目录执行 pip install -e .", file=sys.stderr)
        return 1
    if os.environ.get("PM_INFO_NO_DOTENV", "").strip().lower() not in ("1", "true", "yes"):
        load_env_file(".env")
    args = ["x", "save", *argv]
    chose = any(a == "--to" or a.startswith("--to=") for a in argv)       # 两种写法都算用户自己选了去向
    if not chose and os.environ.get("NOTION_TOKEN") and os.environ.get("NOTION_PARENT_ID"):
        args += ["--to", "notion"]
    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
