"""Testy v3.2.0 — kreator konfiguracji (--wizard), dual /status /tabs /rounds, dashboard SVG i UX --pick-tabs."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402
from harness.dual import load_dual_presets  # noqa: E402
from harness.management import handle_slash_command  # noqa: E402
from harness.stats import StatsStore  # noqa: E402
from harness.wizard import build_launch_command, run_config_wizard  # noqa: E402


class TestV320WizardDualSlashAndDashboard(unittest.TestCase):
    def test_wizard_dual_two_windows_saves_project_config_and_builds_command(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            profiles = h.load_profiles(h.DEFAULT_PROFILES_FILE)
            presets = load_dual_presets()
            # 1=Dual, 1=deepseek-dual, 4=2 osobne okna Edge (9222+9223), 2=strict, 4=max_rounds, y=zapisz .harness.json
            answers = iter(["1", "1", "4", "2", "4", "y"])
            lines: list[str] = []
            plan = run_config_wizard(
                profiles=profiles,
                presets=presets,
                workspace=ws,
                input_func=lambda _p="": next(answers),
                echo=lines.append,
            )
            self.assertTrue(plan["dual"])
            self.assertEqual(plan["dual_preset"], "deepseek-dual")
            self.assertEqual(plan["judge_cdp"], "http://127.0.0.1:9223")
            self.assertEqual(plan["cmd_policy"], "strict")
            self.assertEqual(plan["max_rounds"], 4)
            self.assertIn("--preset deepseek-dual", plan["command"])
            self.assertIn("--judge-cdp http://127.0.0.1:9223", plan["command"])
            self.assertIn("--launch-browser", plan["command"])

            cfg_file = ws / ".harness.json"
            self.assertTrue(cfg_file.is_file())
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["dual_preset"], "deepseek-dual")
            self.assertEqual(saved["judge_cdp"], "http://127.0.0.1:9223")
            self.assertEqual(saved["max_rounds"], 4)

    def test_wizard_single_chat_custom_command(self):
        cmd = build_launch_command(
            {"dual": False, "profile": "qwen", "tab_mode": "pick", "allow_pwsh": True, "prompt_style": "compact", "dry_run": True},
            Path(r"C:\My Projects\App"),
        )
        self.assertIn('".\\harness.ps1"' if False else ".\\harness.ps1 run \"C:\\My Projects\\App\"", cmd)
        self.assertIn("--profile qwen", cmd)
        self.assertIn("--pick-tabs", cmd)
        self.assertIn("--prompt-style compact", cmd)
        self.assertIn("--dry-run", cmd)

    def test_dual_slash_status_tabs_and_rounds(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sb = h.WorkspaceSandbox(root, echo=lambda *_a, **_k: None)
            dev_cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            judge_cfg = h.config_from_profile("gemini", h.DEFAULT_PROFILES)
            stats_store = StatsStore(Path(td) / "stats.jsonl")

            dev_drv = mock.MagicMock()
            dev_drv.current_url.return_value = "https://chat.deepseek.com/a/chat/s/111"
            dev_drv.list_open_tabs.return_value = [
                "https://chat.deepseek.com/a/chat/s/111",
                "https://gemini.google.com/app/222",
            ]
            judge_drv = mock.MagicMock()
            judge_drv.current_url.return_value = "https://gemini.google.com/app/222"

            dual_state = {
                "judge_cfg": judge_cfg,
                "judge_driver": judge_drv,
                "max_rounds": 3,
                "judge_test_only": True,
            }
            out: list[str] = []
            handle_slash_command("/status", dev_cfg, dev_drv, sb, stats_store, [], lambda: None, echo=out.append, dual_state=dual_state)
            self.assertIn("[DUAL] Sędzia=gemini", "\n".join(out))

            out.clear()
            handle_slash_command("/tabs", dev_cfg, dev_drv, sb, stats_store, [], lambda: None, echo=out.append, dual_state=dual_state)
            tabs_txt = "\n".join(out)
            self.assertIn("[DEV]", tabs_txt)
            self.assertIn("[JUDGE]", tabs_txt)

            out.clear()
            handle_slash_command("/rounds 5", dev_cfg, dev_drv, sb, stats_store, [], lambda: None, echo=out.append, dual_state=dual_state)
            self.assertEqual(dual_state["max_rounds"], 5)

    def test_pick_tabs_skips_redundant_enter_when_existing_tab_chosen(self):
        t1 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/1")
        t1.title.return_value = "Wątek 1"
        ctx = mock.MagicMock()
        ctx.pages = [t1]
        browser = mock.MagicMock()
        browser.contexts = [ctx]

        prompts_seen: list[str] = []

        def fake_input(p: str = "") -> str:
            prompts_seen.append(p)
            return "1"

        cfg = h.WebChatConfig(name="deepseek", url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        drv = h.WebChatDriver(
            cfg, shared_browser=browser, tab_mode="pick", role_label="DEV",
            input_func=fake_input, echo=lambda *_a, **_k: None,
        )
        drv.start(wait_for_user=True)
        # Tylko 1 pytanie (wybór karty) — zero zbędnego drugiego "naciśnij ENTER"!
        self.assertEqual(len(prompts_seen), 1)
        self.assertIs(drv.page, t1)

    def test_dashboard_html_has_inline_svg_charts_role_badges_and_handles_load_oserror(self):
        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "dash.html"
            recs = [
                {
                    "timestamp_start": "2026-12-25 16:30:00",
                    "session_id": "dual_1_r1_dev",
                    "profile": "deepseek",
                    "status": "done",
                    "workspace": r"C:\proj\DemoApp",
                    "languages": ["powershell", "python"],
                    "turns": 6,
                    "duration_s": 30.0,
                    "est_tokens_sent": 1500,
                    "protocol_errors": 0,
                    "commands_rejected": 0,
                    "secrets_redacted": 1,
                },
                {
                    "timestamp_start": "2026-12-25 16:31:00",
                    "session_id": "dual_1_r1_judge",
                    "profile": "gemini",
                    "status": "done",
                    "workspace": r"C:\proj\DemoApp",
                    "languages": ["powershell", "python"],
                    "turns": 5,
                    "duration_s": 20.0,
                    "est_tokens_sent": 1200,
                    "protocol_errors": 0,
                    "commands_rejected": 0,
                    "secrets_redacted": 0,
                },
            ]
            n = StatsStore.export_html(recs, out_html)
            self.assertEqual(n, 2)
            body = out_html.read_text(encoding="utf-8")
            self.assertIn("<svg viewBox=", body)
            self.assertIn("roleFilter", body)
            self.assertIn("role-dev", body)
            self.assertIn("role-judge", body)
            self.assertIn("s/tura", body)
            self.assertIn("tok/t", body)

            # StatsStore.load() przy OSError (np. zablokowany plik) zwraca [] zamiast rzucać wyjątek
            st = StatsStore(Path(td) / "locked.jsonl")
            st.path.write_text("{}", encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
                self.assertEqual(st.load(), [])


if __name__ == "__main__":
    unittest.main()
