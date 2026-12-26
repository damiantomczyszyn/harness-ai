"""Testy v3.1.0 — presety Dual-Chat, wybór kart (--list-tabs, --pick-tabs, --dev-tab/--judge-tab, --tab-mode) i --judge-cdp."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import smoke_live  # noqa: E402
import web_agent_harness as h  # noqa: E402
from harness import browser_launcher as bl  # noqa: E402
from harness.dual import DEFAULT_DUAL_PRESETS_FILE, load_dual_presets  # noqa: E402
from harness.languages import find_working_powershell  # noqa: E402


def quiet(*_a, **_kw) -> None:
    pass


class TestV310PresetsAndTabSelection(unittest.TestCase):
    def test_profile_dir_for_cdp_isolates_secondary_ports(self):
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            self.assertEqual(bl.profile_dir_for_cdp(sd, "http://127.0.0.1:9222"), sd / "browser-profile")
            self.assertEqual(bl.profile_dir_for_cdp(sd, "http://127.0.0.1:9223"), sd / "browser-profile-9223")

    def test_load_dual_presets_and_cli_listing(self):
        presets = load_dual_presets(DEFAULT_DUAL_PRESETS_FILE)
        for name in ("deepseek-dual", "qwen-dual", "openwebui-dual", "deepseek-gemini", "qwen-gemini", "gemini-dual"):
            self.assertIn(name, presets)
        self.assertEqual(presets["deepseek-dual"]["dev_profile"], "deepseek")
        self.assertEqual(presets["deepseek-dual"]["judge_profile"], "deepseek")
        self.assertEqual(presets["qwen-dual"]["dev_profile"], "qwen")
        self.assertEqual(presets["qwen-dual"]["judge_profile"], "qwen")
        self.assertEqual(presets["qwen-dual"]["prompt_style"], "compact")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = h.main(["--list-dual-presets"])
        self.assertEqual(code, 0)
        self.assertIn("deepseek-dual", buf.getvalue())
        self.assertIn("qwen-dual", buf.getvalue())

    def test_cli_list_tabs_formats_cdp_tabs(self):
        fake_tabs = [
            {"index": 1, "title": "DeepSeek Dev", "url": "https://chat.deepseek.com/a/chat/s/111"},
            {"index": 2, "title": "DeepSeek Judge", "url": "https://chat.deepseek.com/a/chat/s/222"},
        ]
        buf = io.StringIO()
        with mock.patch.object(h, "list_cdp_tabs", return_value=fake_tabs), redirect_stdout(buf):
            code = h.main(["--list-tabs", "--cdp", "http://127.0.0.1:9222"])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("1. https://chat.deepseek.com/a/chat/s/111 (DeepSeek Dev)", out)
        self.assertIn("2. https://chat.deepseek.com/a/chat/s/222 (DeepSeek Judge)", out)

    def test_driver_explicit_tab_index_and_exclusion(self):
        t1 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/1")
        t2 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/2")
        ctx = mock.MagicMock()
        ctx.pages = [t1, t2]
        browser = mock.MagicMock()
        browser.contexts = [ctx]

        cfg = h.WebChatConfig(name="deepseek", url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        dev = h.WebChatDriver(cfg, shared_browser=browser, tab_index=1, role_label="DEV", echo=quiet)
        dev.start(wait_for_user=False)
        self.assertIs(dev.page, t1)

        # Próba wybrania zajętej karty #1 dla Sędziego -> RuntimeError
        bad_judge = h.WebChatDriver(cfg, shared_browser=browser, exclude_pages=[t1], tab_index=1, role_label="JUDGE", echo=quiet)
        with self.assertRaises(RuntimeError):
            bad_judge.start(wait_for_user=False)

        # Wybór karty #2 dla Sędziego -> sukces!
        judge = h.WebChatDriver(cfg, shared_browser=browser, exclude_pages=[t1], tab_index=2, role_label="JUDGE", echo=quiet)
        judge.start(wait_for_user=False)
        self.assertIs(judge.page, t2)

    def test_driver_interactive_pick_tabs_and_existing_only_mode(self):
        t1 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/1")
        t1.title.return_value = "Wątek 1"
        t2 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/2")
        t2.title.return_value = "Wątek 2"
        t3_new = mock.MagicMock(url="https://chat.deepseek.com/")
        ctx = mock.MagicMock()
        ctx.pages = [t1, t2]
        ctx.new_page.return_value = t3_new
        browser = mock.MagicMock()
        browser.contexts = [ctx]

        cfg = h.WebChatConfig(name="deepseek", url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")

        # 1. Interaktywny wybór: najpierw błędnie wybiera zajętą kartę '1', potem '2'
        answers = iter(["1", "2"])
        drv = h.WebChatDriver(
            cfg, shared_browser=browser, exclude_pages=[t1],
            tab_mode="pick", role_label="JUDGE", input_func=lambda _p="": next(answers), echo=quiet,
        )
        drv.start(wait_for_user=False)
        self.assertIs(drv.page, t2)

        # 2. Interaktywny wybór 'N' -> otwiera nową kartę
        drv_new = h.WebChatDriver(
            cfg, shared_browser=browser, tab_mode="pick", role_label="DEV",
            input_func=lambda _p="": "N", echo=quiet,
        )
        drv_new.start(wait_for_user=False)
        self.assertIs(drv_new.page, t3_new)
        ctx.new_page.assert_called_once()

        # 3. Tryb --tab-mode existing dla nieobecnego hosta -> błąd bez otwierania nowej karty
        cfg_other = h.WebChatConfig(name="qwen", url="https://qwen.local/chat", assistant_msg_selector=".m")
        drv_ex = h.WebChatDriver(cfg_other, shared_browser=browser, tab_mode="existing", echo=quiet)
        with self.assertRaises(RuntimeError) as err:
            drv_ex.start(wait_for_user=False)
        self.assertIn("existing", str(err.exception))

    def test_shared_pw_connects_to_second_cdp_window_without_stopping_owner(self):
        p_win2 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/999")
        ctx2 = mock.MagicMock()
        ctx2.pages = [p_win2]
        browser2 = mock.MagicMock()
        browser2.contexts = [ctx2]
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser2

        cfg = h.WebChatConfig(name="deepseek", url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        judge = h.WebChatDriver(cfg, cdp_url="http://127.0.0.1:9223", shared_pw=pw, role_label="JUDGE", echo=quiet)
        judge.start(wait_for_user=False)
        pw.chromium.connect_over_cdp.assert_called_once_with("http://127.0.0.1:9223")
        self.assertIs(judge.page, p_win2)
        judge.close()
        pw.stop.assert_not_called()

    def test_project_config_and_preset_apply_deepseek_dual_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".harness.json").write_text(
                json.dumps({"dual_preset": "deepseek-dual", "dev_tab": 1, "judge_tab": 2, "judge_cdp": "http://127.0.0.1:9223"}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(root), "--show-config", "--state-dir", td])
            self.assertEqual(code, 0)
            cfg_out = json.loads(buf.getvalue())
            self.assertEqual(cfg_out["chat"]["name"], "deepseek")

    def test_harness_ps1_presets_and_dual_preset_flag(self):
        ps_bin = find_working_powershell()
        if os.name != "nt" or not ps_bin:
            self.skipTest("Test PowerShell 5.1 uruchamiany tylko na Windows")
        ps1 = REPO / "harness.ps1"
        p1 = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "presets"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("deepseek-dual", p1.stdout)
        self.assertIn("qwen-dual", p1.stdout)

        p2 = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), "smoke-dual", "ps-py-dual", "--preset", "deepseek-dual", "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("--dual-preset", p2.stdout)
        self.assertIn("--pick-tabs", p2.stdout)
        self.assertIn("--judge-cdp", p2.stdout)


if __name__ == "__main__":
    unittest.main()
