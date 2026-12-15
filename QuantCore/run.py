#!/usr/bin/env python3
"""QuantCrypto 启动入口。

用法：
    python run.py                启动服务并自动打开浏览器
    python run.py --no-open      只启动服务，不打开浏览器
    python run.py --port 8911    指定端口
    python run.py --check        只做环境自检，不启动服务

不需要安装任何第三方库，Python 3.9 及以上即可运行。
"""
from __future__ import annotations

import argparse
import os
import sys

# 保证从任意目录运行都能找到包
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    parser = argparse.ArgumentParser(description="QuantCrypto 虚拟货币量化验证平台")
    parser.add_argument("--port", type=int, default=None, help="监听端口，默认 8910")
    parser.add_argument("--host", default=None, help="监听地址，默认 127.0.0.1")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--check", action="store_true", help="只做自检，不启动服务")
    parser.add_argument("--config", default=None,
                        help="指定配置文件，默认读根目录 config.json")
    args = parser.parse_args()

    if sys.version_info < (3, 9):
        print(f"Python 版本过低：{sys.version.split()[0]}，需要 3.9 或更高。")
        return 1

    from quantcore import config

    cfg = config.load(args.config)
    if args.port:
        cfg["port"] = args.port
    if args.host:
        cfg["host"] = args.host

    if args.check:
        return self_check(cfg)

    from quantcore.api.app import App
    from quantcore.api.server import serve

    app = App(cfg)
    try:
        serve(app, cfg.get("host", "127.0.0.1"), int(cfg.get("port", 8910)),
              open_browser=not args.no_open and bool(cfg.get("auto_open_browser", True)))
    except OSError as exc:
        print(f"\n启动失败：端口 {cfg.get('port')} 可能被占用（{exc}）。")
        print("可以换一个端口，例如： python run.py --port 8911")
        return 1
    return 0


def self_check(cfg: dict) -> int:
    """逐项检查依赖与模块，输出人能看懂的结果。"""
    print("=" * 58)
    print("  QuantCrypto 环境自检")
    print("=" * 58)

    ok = True

    # 1) Python 版本
    version = sys.version.split()[0]
    print(f"[1/7] Python 版本：{version}  {'OK' if sys.version_info >= (3, 9) else '过低'}")
    ok = ok and sys.version_info >= (3, 9)

    # 2) 各模块导入
    checks = [
        ("配置模块", "quantcore.config"),
        ("数据模型", "quantcore.core.models"),
        ("账户账本", "quantcore.core.portfolio"),
        ("撮合引擎", "quantcore.core.matching"),
        ("技术指标", "quantcore.engine.indicators"),
        ("数据源", "quantcore.data"),
        ("交易通道", "quantcore.brokers"),
        ("策略库", "quantcore.strategies"),
        ("风控模块", "quantcore.engine.risk"),
        ("绩效统计", "quantcore.engine.metrics"),
        ("回测引擎", "quantcore.engine.backtest"),
        ("实盘引擎", "quantcore.engine.live"),
        ("接口服务", "quantcore.api.server"),
    ]
    print("[2/7] 模块导入：")
    for label, module in checks:
        try:
            __import__(module)
            print(f"        {label:8s} OK")
        except Exception as exc:
            print(f"        {label:8s} 失败：{exc}")
            ok = False

    # 3) 策略是否齐全
    symbols: list[dict] = []
    try:
        from quantcore.strategies import list_strategies
        items = list_strategies()
        print(f"[3/7] 已加载策略：{len(items)} 档（含自定义）")
        for item in items:
            tag = "自定义" if item.get("custom") else "内置"
            print(f"        · {item['name']}（{item['key']}，{tag}）")
        ok = ok and len(items) >= 3
    except Exception as exc:
        print(f"[3/7] 策略加载失败：{exc}")
        ok = False

    # 4) 行情源
    source = None
    try:
        from quantcore.data import build_source
        source = build_source(cfg)
        source.connect()
        symbols = source.list_symbols()
        quotes = source.get_quotes(None)
        print(f"[4/7] 行情源：{source.label}｜标的 {len(symbols)} 个｜"
              f"报价 {len(quotes)} 条  {'OK' if quotes else '无数据'}")
        ok = ok and bool(quotes)
    except Exception as exc:
        message = getattr(exc, "message", str(exc))
        print(f"[4/7] 行情源异常：{message}")
        ok = False

    # 5) 回测跑一遍
    try:
        from quantcore import config as cfg_mod
        from quantcore.engine.backtest import BacktestEngine
        from quantcore.strategies import get_strategy
        sample = [item["symbol"] for item in symbols[:6]]
        bars_map = {}
        for symbol in sample:
            bars = source.get_bars(symbol, limit=400)
            if bars:
                bars_map[symbol] = bars
        names = {item["symbol"]: item.get("name", "") for item in symbols}
        result = BacktestEngine(cfg.get("risk"), cfg.get("fees"),
                                cfg_mod.bars_per_year(cfg)).run(
            get_strategy("ma_cross"), bars_map, float(cfg.get("capital", 100000)), names)
        if not result.get("ok"):
            raise RuntimeError(result.get("message") or "回测没有跑出结果")
        metrics = result["metrics"]
        print(f"[5/7] 回测自检：{len(bars_map)} 个标的｜"
              f"收益 {metrics['total_return']}%｜"
              f"最大回撤 {metrics['max_drawdown']}%｜"
              f"{metrics['trade_count']} 笔成交  OK")
    except Exception as exc:
        print(f"[5/7] 回测自检失败：{exc}")
        ok = False

    # 6) 撮合引擎
    try:
        from quantcore.core.matching import MatchingEngine
        from quantcore.core.models import Quote
        matcher = MatchingEngine(cfg.get("fees", {}))
        book = matcher.book(Quote(symbol="BTC/USDT", last=96000.0, ts=0))
        result = matcher.match("BTC/USDT", "buy", 0.05, Quote(symbol="BTC/USDT", last=96000.0, ts=0),
                               "market")
        filled = result["filled"]
        print(f"[6/7] 撮合自检：盘口 {len(book.bids)} 档｜"
              f"0.05 BTC 市价买入成交 {filled:.6f} 个  "
              f"{'OK' if filled > 0 else '未成交'}")
        ok = ok and filled > 0
    except Exception as exc:
        print(f"[6/7] 撮合自检失败：{exc}")
        ok = False

    # 7) 前端文件
    frontend = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontend")
    missing = [name for name in ("index.html", "app.js", "style.css", "tokens.css")
               if not os.path.isfile(os.path.join(frontend, name))]
    print(f"[7/7] 前端文件：{'齐全' if not missing else '缺少 ' + ', '.join(missing)}")
    ok = ok and not missing

    print("=" * 58)
    print("  自检结果：" + ("全部通过，可以启动。" if ok else "存在问题，请检查上面标红的项。"))
    print("=" * 58)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
