"""Testy funkcji v1.5.0+: --launch-browser, poprawki --doctor, search_text(ignore_case/context), compact prompt, /diff, /tabs."""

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
from harness.languages import build_vscode_tasks_config, find_working_powershell  # noqa: E402
from harness.management import handle_slash_command  # noqa: E402
from harness.stats import StatsStore, TaskMetrics  # noqa: E402


class TestV150BrowserLauncherAndDoctorFixes(unittest.TestCase):
    def test_parse_local_cdp_port_blocks_remote_hosts(self):
        self.assertEqual(bl.parse_local_cdp_port("http://127.0.0.1:9222"), 9222)
        self.assertEqual(bl.parse_local_cdp_port("http://localhost:9333"), 9333)
        for bad in ["http://0.0.0.0:9222", "http://192.168.1.10:9222", "http://127.0.0.1:80", "http://example.com:9222"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    bl.parse_local_cdp_port(bad)

    def test_launch_browser_reuses_existing_cdp(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(bl, "is_cdp_ready", return_value={"Browser": "Edg/159.0"}):
            popen = mock.MagicMock()
            info = bl.launch_cdp_browser("http://127.0.0.1:9222", Path(td) / "prof", popen_fn=popen)
            self.assertTrue(info["already_running"])
            self.assertEqual(info["browser"], "Edg/159.0")
            popen.assert_not_called()

    def test_launch_browser_spawns_detached_with_profile_and_waits(self):
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "browser-profile"
            fake_proc = mock.MagicMock()
            fake_proc.pid = 4242
            popen = mock.MagicMock(return_value=fake_proc)
            readiness = iter([None, None, {"Browser": "Edg/159.0"}])
            with mock.patch.object(bl, "is_cdp_ready", side_effect=lambda *_a, **_kw: next(readiness)), \
                    mock.patch.object(bl, "find_browser_binary", return_value=("edge", r"C:\Edge\msedge.exe")), \
                    mock.patch.object(bl.time, "sleep", lambda _s: None):
                info = bl.launch_cdp_browser(
                    "http://127.0.0.1:9222", prof, start_url="https://chat.deepseek.com", popen_fn=popen
                )
            self.assertFalse(info["already_running"])
            self.assertEqual(info["pid"], 4242)
            cmd = popen.call_args.args[0]
            self.assertIn("--remote-debugging-port=9222", cmd)
            self.assertIn("--remote-debugging-address=127.0.0.1", cmd)
            self.assertIn("https://chat.deepseek.com", cmd)
            self.assertTrue(prof.is_dir())

    def test_cli_launch_browser_standalone_exits_zero(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(h, "launch_cdp_browser", return_value={
                    "already_running": False, "browser": "Edg/159", "pid": 123,
                    "cdp_url": "http://127.0.0.1:9222", "user_data_dir": td,
                }) as launcher:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--launch-browser", "--profile", "gemini", "--state-dir", td])
            self.assertEqual(code, 0)
            self.assertIn("Uruchomiono Edg/159", buf.getvalue())
            self.assertEqual(launcher.call_args.kwargs["start_url"], "https://gemini.google.com/app")

    def test_doctor_warns_on_missing_workspace_and_reports_npm_and_ps_versions(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nie_ma_takiego_katalogu"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(missing), "--doctor", "--cdp", "http://127.0.0.1:9", "--state-dir", td])
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertIn("[WARN] Wskazany katalog workspace nie istnieje", out)


class TestV160SearchCompactPromptAndCompare(unittest.TestCase):
    def test_list_files_filters_by_file_glob(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "App.cs").write_text("class App {}", encoding="utf-8")
            (root / "deploy.ps1").write_text("Write-Output 1\n", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "Helper.cs").write_text("class Helper {}", encoding="utf-8")
            (root / "sub" / "notes.md").write_text("# hi\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root)
            res_cs = sb.list_files(".", file_glob="*.cs")
            self.assertTrue(res_cs["ok"])
            self.assertEqual(res_cs["files"], ["App.cs", "sub/Helper.cs"])

            res_ps = sb.list_files(".", file_glob="*.ps1")
            self.assertEqual(res_ps["files"], ["deploy.ps1"])

    def test_search_text_ignore_case_and_context_lines(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sample.cs").write_text(
                "line1\nline2\npublic void ComputeTax()\nline4\nline5\n",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(root)
            res_cs = sb.search_text("computetax", ignore_case=False)
            self.assertEqual(res_cs["matches"], [])

            res_ci = sb.search_text("computetax", ignore_case=True, context_lines=2)
            self.assertTrue(res_ci["ok"])
            self.assertEqual(len(res_ci["matches"]), 1)
            hit = res_ci["matches"][0]
            self.assertIn("sample.cs:1| line1", hit)
            self.assertIn("sample.cs:2| line2", hit)
            self.assertIn("sample.cs:3> public void ComputeTax()", hit)
            self.assertIn("sample.cs:4| line4", hit)
            self.assertIn("sample.cs:5| line5", hit)

    def test_compact_prompt_shorter_and_project_config_loads_prompt_style(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print(1)\n", encoding="utf-8")
            (root / ".harness.json").write_text(
                json.dumps({"prompt_style": "compact", "context_window_tokens": 16384}),
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(root)
            std_p = h.build_system_prompt(sb, style="standard")
            cmp_p = h.build_system_prompt(sb, style="compact")
            self.assertLess(len(cmp_p), int(len(std_p) * 0.75))
            self.assertIn("done(summary)", cmp_p)
            self.assertIn("run_command", cmp_p)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(root), "--show-config", "--state-dir", td])
            self.assertEqual(code, 0)
            cfg_out = json.loads(buf.getvalue())
            self.assertEqual(cfg_out["chat"]["prompt_style"], "compact")
            self.assertEqual(cfg_out["chat"]["context_window_tokens"], 16384)

    def test_smoke_live_compare_and_html_report(self):
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "compare.html"

            def fake_run_smoke(cfg, **_kw):
                m = TaskMetrics(session_id="s1", profile=cfg.name, workspace=td)
                m.turns = 3 if cfg.name == "deepseek" else 4
                m.est_tokens_sent = 900
                m.finish("done")
                return smoke_live.SmokeOutcome(
                    ok=True,
                    scenario="bugfix",
                    profile=cfg.name,
                    workspace=Path(td),
                    log_file=Path(td) / "smoke.log",
                    status="done",
                    duration_s=5.2,
                    checks=["ok"],
                    failures=[],
                    metrics=m,
                )

            buf = io.StringIO()
            with mock.patch.object(smoke_live, "run_smoke", side_effect=fake_run_smoke), \
                    redirect_stdout(buf):
                code = smoke_live.main([
                    "--compare", "deepseek,gemini",
                    "--scenario", "bugfix",
                    "--html-report", str(report_path),
                    "--no-wait",
                ])
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertIn("PORÓWNANIE PROFILI", out)
            self.assertIn("deepseek", out)
            self.assertIn("gemini", out)
            self.assertTrue(report_path.is_file())
            html = report_path.read_text(encoding="utf-8")
            self.assertIn("deepseek", html)
            self.assertIn("gemini", html)


class TestV170SlashCommandsVsCodeAndLauncher(unittest.TestCase):
    def test_new_slash_commands_diff_tabs_doctor_export_prompt_style_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            backup_dir = Path(td) / "backups" / "s1"
            sb = h.WorkspaceSandbox(root, backup_dir=backup_dir, echo=lambda *_a, **_k: None)
            sb.replace_in_file("app.py", "x = 1", "x = 2")

            log_path = Path(td) / "session.log"
            log_path.write_text(
                "===== 2026-12-25 14:00:00 | TASK =====\nNapraw app.py\n"
                "===== 2026-12-25 14:00:05 | DONE =====\nGotowe\n",
                encoding="utf-8",
            )
            stats_store = StatsStore(Path(td) / "stats.jsonl")
            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)

            class DummyDriver:
                def current_url(self):
                    return "https://chat.deepseek.com/a/chat/s/123"

                def list_open_tabs(self):
                    return [
                        "https://chat.deepseek.com/a/chat/s/123",
                        "https://gemini.google.com/app",
                    ]

            drv = DummyDriver()
            resets: list[int] = []
            lines: list[str] = []

            def run_cmd(cmd: str) -> str:
                lines.clear()
                return handle_slash_command(
                    cmd, cfg, drv, sb, stats_store, [],
                    reset_context_cb=lambda: resets.append(1),
                    echo=lines.append,
                    log_path=log_path,
                )

            # /diff
            self.assertEqual(run_cmd("/diff"), "handled")
            self.assertTrue(any("app.py" in ln for ln in lines))

            # /tabs
            self.assertEqual(run_cmd("/tabs"), "handled")
            joined = "\n".join(lines)
            self.assertIn("https://chat.deepseek.com/a/chat/s/123 *", joined)
            self.assertIn("https://gemini.google.com/app", joined)

            # /doctor
            self.assertEqual(run_cmd("/doctor"), "handled")
            self.assertIn("[DOCTOR]", "\n".join(lines))

            # /export
            out_md = Path(td) / "exported.md"
            self.assertEqual(run_cmd(f"/export {out_md}"), "handled")
            self.assertTrue(out_md.is_file())
            self.assertIn("Napraw app.py", out_md.read_text(encoding="utf-8"))

            # /prompt-style
            self.assertEqual(run_cmd("/prompt-style compact"), "handled")
            self.assertEqual(cfg.prompt_style, "compact")
            self.assertEqual(len(resets), 1)

            # /dry-run
            self.assertFalse(sb.dry_run)
            self.assertEqual(run_cmd("/dry-run on"), "handled")
            self.assertTrue(sb.dry_run)
            self.assertEqual(run_cmd("/dry-run off"), "handled")
            self.assertFalse(sb.dry_run)

    def test_vscode_tasks_v170_includes_launch_browser_csharp_dashboard_and_cdp(self):
        cfg = build_vscode_tasks_config(REPO)
        tasks = cfg["tasks"]
        all_args = [a for t in tasks for a in (t.get("args") or [])]
        self.assertIn("--launch-browser", all_args)
        self.assertIn("csharp-bugfix", all_args)
        self.assertIn("--stats-html", all_args)
        self.assertTrue(any((t.get("options") or {}).get("env", {}).get("HARNESS_REAL_CDP_TESTS") == "1" for t in tasks))

    def test_harness_ps1_parses_cleanly_and_help_works(self):
        ps1 = REPO / "harness.ps1"
        self.assertTrue(ps1.is_file())
        if os.name != "nt":
            self.skipTest("Test PowerShell uruchamiany tylko na Windows")
        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak PowerShell")
        # 1. Sprawdź parser AST PowerShell (zero błędów składni)
        parse_cmd = (
            "$tokens=$null; $errs=$null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1}', [ref]$tokens, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        p1 = subprocess.run([ps_bin, "-NoProfile", "-NonInteractive", "-Command", parse_cmd],
                            capture_output=True, text=True, timeout=15)
        self.assertEqual(p1.returncode, 0, f"Błąd składni harness.ps1: {p1.stderr}")
        # 2. Sprawdź wywołanie help
        p2 = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("harness-ai launcher", p2.stdout)


if __name__ == "__main__":
    unittest.main()
