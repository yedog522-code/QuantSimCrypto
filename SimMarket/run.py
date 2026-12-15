#!/usr/bin/env python3
"""SimMarket 启动入口。

用法：
    python run.py                启动服务并自动打开浏览器
    python run.py --no-open      只启动服务
    python run.py --port 8811    指定端口

不需要安装任何第三方库，Python 3.9 及以上即可运行。
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    parser = argparse.ArgumentParser(description="SimMarket 模拟币交所")
    parser.add_argument("--port", type=int, default=None, help="监听端口，默认 8810")
    parser.add_argument("--host", default=None, help="监听地址，默认 127.0.0.1")
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()

    if sys.version_info < (3, 9):
        print(f"Python 版本过低：{sys.version.split()[0]}，需要 3.9 或更高。")
        return 1

    from backend import config
    from backend.server import serve

    host = args.host or config.HOST
    port = args.port or config.PORT
    try:
        serve(host, port, open_browser=not args.no_open)
    except OSError as exc:
        print(f"\n启动失败：端口 {port} 可能被占用（{exc}）。")
        print("可以换一个端口，例如： python run.py --port 8811")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
