"""启动器标签页逻辑测试。

守两件事：
    1. 完整联动只自动打开 3 个标签页：量化平台 / 控制台 / 交易端，且没有别的页面
    2. 被启动器拉起的服务必须带 --no-open，服务自己不能再开标签页
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import launch  # noqa: E402


class LauncherTabsTest(unittest.TestCase):
    def test_full_mode_opens_exactly_three_tabs(self) -> None:
        tabs = launch.tabs_for_choice("2")
        self.assertEqual(
            tabs,
            [("量化平台", "http://127.0.0.1:8910"),
             ("控制台", "http://127.0.0.1:8810/admin"),
             ("交易端", "http://127.0.0.1:8810")],
        )
        self.assertEqual(len(tabs), 3)
        self.assertEqual(len({url for _, url in tabs}), 3)

    def test_other_modes_open_only_their_pages(self) -> None:
        self.assertEqual(launch.tabs_for_choice("1"),
                         [("量化平台", "http://127.0.0.1:8910")])
        self.assertEqual(launch.tabs_for_choice("3"),
                         [("控制台", "http://127.0.0.1:8810/admin"),
                          ("交易端", "http://127.0.0.1:8810")])
        self.assertEqual(launch.tabs_for_choice("0"), [])

    def test_open_tabs_dedupes_and_opens_each_once(self) -> None:
        with mock.patch.object(launch.webbrowser, "open_new_tab") as opened, \
                mock.patch.object(launch.time, "sleep"):
            result = launch.open_tabs([
                launch.TAB_QUANT, launch.TAB_ADMIN, launch.TAB_TERMINAL,
                launch.TAB_ADMIN,          # 重复地址不应再开第二个标签页
            ])
        self.assertEqual(len(result), 3)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual([c.args[0] for c in opened.call_args_list],
                         ["http://127.0.0.1:8910",
                          "http://127.0.0.1:8810/admin",
                          "http://127.0.0.1:8810"])

    def test_no_browser_skips_opening(self) -> None:
        with mock.patch.object(launch.webbrowser, "open_new_tab") as opened:
            result = launch.open_tabs(launch.tabs_for_choice("2"), enabled=False)
        self.assertEqual(result, [])
        opened.assert_not_called()

    def test_services_are_started_with_no_open(self) -> None:
        self.assertIn("--no-open", launch.exchange_args())
        self.assertIn("--no-open", launch.quant_args(use_exchange=False))
        args = launch.quant_args(use_exchange=True)
        self.assertIn("--no-open", args)
        # 接币交所时仍要带配置
        if os.path.isfile(os.path.join(launch.QUANT_DIR, "config.simmarket.json")):
            self.assertIn("--config", args)
            self.assertIn("config.simmarket.json", args)


if __name__ == "__main__":
    unittest.main()
