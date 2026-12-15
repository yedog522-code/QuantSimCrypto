#!/usr/bin/env python3
"""一键启动器：中文菜单 + 启动两个服务。

为什么菜单不写在 .bat 里
------------------------
Windows 批处理对编码极其敏感：
    * 必须是 CRLF 换行，用 LF 会让 goto 找不到标签、整行被拼坏
    * 中文在 GBK 控制台和 UTF-8 控制台下显示效果不同，很容易变乱码
    * 乱码一旦混进命令里，cmd 会把半行中文当成命令去执行

所以 .bat 只保留纯英文的「找 Python、调用本文件」两件事，
所有中文和进程管理都放在这里 —— Python 处理编码是可靠的。

用法（一般由 一键启动.bat 调用）：
    python tools/launch.py
    python tools/launch.py --no-browser   # 只起服务，不自动开标签页

浏览器标签页由本文件统一打开
----------------------------
服务自己也会「启动后开浏览器」，如果两边都开就会多出重复标签页。
所以被本文件拉起的服务一律带 --no-open，标签页只在这里按菜单开：

    完整联动（选项 2）→ 只开 3 个：量化平台、控制台、交易端
    离线演示（选项 1）→ 只开 1 个：量化平台
    只开币交所（选项 3）→ 只开 2 个：控制台、交易端
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUANT_DIR = os.path.join(BASE, "QuantCore")
EXCHANGE_DIR = os.path.join(BASE, "SimMarket")

QUANT_URL = "http://127.0.0.1:8910"
EXCHANGE_URL = "http://127.0.0.1:8810"
ADMIN_URL = EXCHANGE_URL + "/admin"

# 允许自动打开的标签页只有这三个页面
TAB_QUANT = ("量化平台", QUANT_URL)
TAB_ADMIN = ("控制台", ADMIN_URL)
TAB_TERMINAL = ("交易端", EXCHANGE_URL)


def tabs_for_choice(choice: str) -> list[tuple[str, str]]:
    """某个菜单选项对应要打开的标签页（顺序固定，且不含任何其他页面）。"""
    if choice == "1":
        return [TAB_QUANT]
    if choice == "2":
        return [TAB_QUANT, TAB_ADMIN, TAB_TERMINAL]
    if choice == "3":
        return [TAB_ADMIN, TAB_TERMINAL]
    return []


def open_tabs(tabs: list[tuple[str, str]], enabled: bool = True) -> list[str]:
    """按顺序打开标签页；同一地址只开一次，返回实际打开的地址列表。"""
    unique: list[tuple[str, str]] = []
    seen: set[str] = set()
    for label, url in tabs:
        if url in seen:
            continue
        seen.add(url)
        unique.append((label, url))
    if not unique:
        return []

    say("  打开页面：")
    for label, url in unique:
        say(f"    {label}  {url}")
    if not enabled:
        say("  （--no-browser：跳过自动打开浏览器，请手动访问上面的地址）")
        return []

    opened: list[str] = []
    for label, url in unique:
        try:
            webbrowser.open_new_tab(url)
            opened.append(url)
        except Exception as exc:
            say(f"  [提示] 没能自动打开{label}（{url}）：{exc}，请手动复制到浏览器")
        time.sleep(0.25)
    return opened


def exchange_args() -> list[str]:
    """启动 SimMarket 的参数：必须带 --no-open，标签页由启动器统一开。"""
    return ["run.py", "--no-open"]


def quant_args(use_exchange: bool) -> list[str]:
    """启动 QuantCore 的参数：同样带 --no-open。"""
    args = ["run.py", "--no-open"]
    if use_exchange:
        conf = os.path.join(QUANT_DIR, "config.simmarket.json")
        if os.path.isfile(conf):
            args += ["--config", "config.simmarket.json"]
        else:
            say("  [提示] 没找到 config.simmarket.json，改用默认配置启动。")
    return args


# ---------------------------------------------------------------- 控制台
def setup_console() -> None:
    """把控制台切到 UTF-8，保证中文不乱码。"""
    if os.name == "nt":
        os.system("chcp 65001 >nul")
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def say(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------- 健康检查
def healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return bool(data.get("ok"))
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_healthy(url: str, seconds: float = 25.0, label: str = "服务") -> bool:
    say(f"  等待{label}就绪…")
    deadline = time.time() + seconds
    while time.time() < deadline:
        if healthy(url):
            say(f"  {label}已就绪：{url}")
            return True
        time.sleep(0.6)
    return False


# ---------------------------------------------------------------- 启动进程
def spawn(title: str, cwd: str, args: list[str]) -> subprocess.Popen:
    """在新窗口里启动一个服务，本窗口关掉也不影响它。"""
    say(f"  启动 {title} …")
    kwargs = {"cwd": cwd}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    return subprocess.Popen([sys.executable] + args, **kwargs)


def start_exchange() -> bool:
    if healthy(EXCHANGE_URL):
        say("  模拟币交所已经在运行，直接复用。")
        return True
    if not os.path.isfile(os.path.join(EXCHANGE_DIR, "run.py")):
        say(f"  [错误] 找不到 {os.path.join(EXCHANGE_DIR, 'run.py')}")
        return False
    spawn("SimMarket 模拟币交所", EXCHANGE_DIR, exchange_args())
    if wait_healthy(EXCHANGE_URL, 30, "模拟币交所"):
        return True
    say("  [错误] 模拟币交所没能启动。请看那个新窗口里的报错，")
    say("         最常见的原因是端口 8810 被占用，或 Python 版本低于 3.9。")
    return False


def start_quant(use_exchange: bool) -> bool:
    if healthy(QUANT_URL):
        say("  量化平台已经在运行，直接复用。")
        return True
    if not os.path.isfile(os.path.join(QUANT_DIR, "run.py")):
        say(f"  [错误] 找不到 {os.path.join(QUANT_DIR, 'run.py')}")
        return False

    args = quant_args(use_exchange)

    spawn("QuantCrypto 量化平台", QUANT_DIR, args)
    if wait_healthy(QUANT_URL, 30, "量化平台"):
        return True
    say("  [错误] 量化平台没能启动。请看那个新窗口里的报错，")
    say("         最常见的原因是端口 8910 被占用，或 Python 版本低于 3.9。")
    return False


# ---------------------------------------------------------------- 菜单
def show_menu() -> None:
    say("=" * 60)
    say("  QuantCrypto 虚拟货币量化验证平台")
    say("=" * 60)
    say("")
    say("  [1] 离线演示    只启动量化平台，用内置模拟行情（最省事）")
    say("  [2] 完整联动    先启动模拟币交所，再启动量化平台连上去")
    say("  [3] 只启动模拟币交所（SimMarket）")
    say("  [0] 退出")
    say("")


def main() -> int:
    setup_console()

    if not os.path.isdir(QUANT_DIR) and not os.path.isdir(EXCHANGE_DIR):
        say("  [错误] 没有找到 QuantCore / SimMarket 目录。")
        say("         请把本文件和这两个文件夹放在同一个目录里。")
        return 1

    show_menu()
    try:
        choice = input("请输入数字后回车：").strip()
    except (EOFError, KeyboardInterrupt):
        say("")
        return 0

    say("")
    ok = True
    if choice == "1":
        ok = start_quant(use_exchange=False)
    elif choice == "2":
        ok = start_exchange() and start_quant(use_exchange=True)
    elif choice == "3":
        ok = start_exchange()
    elif choice == "0":
        return 0
    else:
        say("没有这个选项，请重新运行本文件。")
        return 1

    say("")
    if ok:
        say("已启动。服务窗口都不要关，关掉就等于停止服务。")
        if choice in ("1", "2"):
            say(f"  量化平台    {QUANT_URL}")
        if choice in ("2", "3"):
            say(f"  控制台      {ADMIN_URL}")
            say(f"  交易端      {EXCHANGE_URL}")
        say("")
        no_browser = "--no-browser" in sys.argv[1:]
        opened = open_tabs(tabs_for_choice(choice), enabled=not no_browser)
        if opened:
            say(f"  已打开 {len(opened)} 个标签页。")
            say("")
        if choice in ("2", "3"):
            say("提示：想用「时间加速」，需要把管理员密码填进")
            say(r"      QuantCore\config.simmarket.json 的 admin_password。")
            say(r"      密码在 SimMarket\data\admin_password.txt，")
            say("      第一次启动 SimMarket 时也会打印在窗口里。")
    else:
        say("有服务没能启动，请按上面的提示检查。")

    say("")
    try:
        input("按回车关闭本窗口（服务会继续运行）…")
    except (EOFError, KeyboardInterrupt):
        pass
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
