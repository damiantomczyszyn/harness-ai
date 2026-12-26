"""Testy jednostkowe v3.0.0 — tryb Dual-Chat (Developer + niezależny Sędzia/Tester, PowerShell + Python)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import smoke_live  # noqa: E402
import web_agent_harness as h  # noqa: E402
from harness.dual import (  # noqa: E402
    build_judge_system_prompt,
    is_judge_test_path,
    make_judge_write_guard,
    run_dual_task,
    run_judge_task,
)
from harness.languages import find_working_powershell  # noqa: E402
from harness.stats import StatsStore  # noqa: E402


def quiet(*_a, **_kw) -> None:
    pass


class FakeDualDriver:
    def __init__(self, name: str, replies: list[tuple[str, list[str]]], style: str = "standard") -> None:
        self.cfg = h.WebChatConfig(
            name=name,
            url=f"https://{name}.example.local/chat",
            assistant_msg_selector=".msg",
            prompt_style=style,
        )
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.last_delay_waited = 0.0
        self.last_retries = 0
        self.last_payload_trimmed = False

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self.prompts.append(prompt)
        if not self._replies:
            raise AssertionError(f"Brak zaplanowanej odpowiedzi dla {self.cfg.name} (prompt #{len(self.prompts)})")
        return self._replies.pop(0)

    def current_url(self) -> str:
        return self.cfg.url


class TestV300JudgeGuardsAndSharedBrowser(unittest.TestCase):
    def test_is_judge_test_path_allows_tests_and_blocks_production_files(self):
        for ok in (
            "test_judge.ps1",
            "Math.Tests.ps1",
            "tests/verify_calc.ps1",
            "test_judge.py",
            "tests/test_edge_cases.py",
            "calc_test.py",
            "CalcTests.cs",
            "tests/calc.test.js",
            "test_calc.mjs",
        ):
            with self.subTest(ok=ok):
                self.assertTrue(is_judge_test_path(ok))

        for prod in (
            "calc.py",
            "math.psm1",
            "Program.cs",
            "src/app.js",
            ".harness.json",
            "README.md",
        ):
            with self.subTest(prod=prod):
                self.assertFalse(is_judge_test_path(prod))

    def test_judge_sandbox_write_guard_blocks_production_edit_but_allows_ps1_and_py_tests(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(
                root,
                allow_pwsh=True,
                write_guard=make_judge_write_guard(allow_all_writes=False),
                echo=quiet,
            )
            # Zapis do kodu produkcyjnego -> ODRZUCONY
            r_prod = sb.dispatch("write_file", {"path": "calc.py", "content": "hacked"})
            self.assertFalse(r_prod["ok"])
            self.assertIn("pliki testowe", r_prod["error"])

            # Zapis testu PowerShell i testu Python obok kodu -> DOZWOLONY
            r_ps = sb.dispatch("write_file", {"path": "test_judge.ps1", "content": "Write-Output 'OK'\n"})
            r_py = sb.dispatch("write_file", {"path": "test_judge.py", "content": "assert 1 == 1\n"})
            self.assertTrue(r_ps["ok"], r_ps)
            self.assertTrue(r_py["ok"], r_py)

    def test_shared_browser_and_exclude_pages_give_distinct_tabs_without_stopping_owner_pw(self):
        tab1 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/1")
        tab2 = mock.MagicMock(url="https://chat.deepseek.com/a/chat/s/2")
        ctx = mock.MagicMock()
        ctx.pages = [tab1]
        ctx.new_page.return_value = tab2
        browser = mock.MagicMock()
        browser.contexts = [ctx]

        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser
        factory = mock.MagicMock()
        factory.return_value.start.return_value = pw

        cfg = h.WebChatConfig(name="deepseek", url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        dev = h.WebChatDriver(cfg, playwright_factory=factory, role_label="DEV", echo=quiet)
        dev.start(wait_for_user=False)
        self.assertIs(dev.page, tab1)

        # Sędzia na tym samym hoście z shared_browser + exclude_pages=[tab1] -> otwiera NOWĄ kartę tab2
        judge = h.WebChatDriver(
            cfg,
            shared_browser=dev._browser,
            exclude_pages=[dev.page],
            role_label="JUDGE",
            echo=quiet,
        )
        judge.start(wait_for_user=False)
        self.assertIs(judge.page, tab2)
        self.assertIsNot(dev.page, judge.page)
        factory.assert_called_once()  # brak drugiego sync_playwright().start()!

        # Zamknięcie judge NIE zatrzymuje Playwrighta właściciela
        judge.close()
        pw.stop.assert_not_called()
        dev.close()
        pw.stop.assert_called_once()

    def test_judge_cannot_rubber_stamp_without_running_passing_tests(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_1(self): self.assertEqual(2, 2)\n",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(
                root, auto_approve_cmd=True, python=sys.executable,
                write_guard=make_judge_write_guard(), echo=quiet,
            )
            # Krok 1: Sędzia próbuje od razu zatwierdzić bez run_command -> zostaje popchnięty!
            # Krok 2: Uruchamia unittest -> exit_code 0
            # Krok 3: Wydaje verdict(approved=True) -> tym razem zaakceptowane!
            drv = FakeDualDriver("gemini", [
                ("", [json.dumps({"tool": "verdict", "args": {"approved": True, "score": 9, "summary": "Wygląda ok"}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]),
                ("", [json.dumps({"tool": "verdict", "args": {"approved": True, "score": 10, "summary": "Testy przeszły"}})]),
            ])
            verdict = run_judge_task(
                driver=drv,
                sandbox=sb,
                review_prompt="Sprawdź kod",
                first_turn_in_chat=True,
                max_steps=6,
                logger=h.RunLogger(Path(td) / "judge.log"),
                helpers=h._dual_helpers(),
                echo=quiet,
            )
            self.assertTrue(verdict.approved)
            self.assertEqual(verdict.score, 10)
            self.assertIn("ODMOWA ZATWIERDZENIA", drv.prompts[1])


class TestV300DualOrchestratorPowerShellAndPython(unittest.TestCase):
    def test_two_round_dev_and_judge_hybrid_powershell_and_python_loop(self):
        ps_bin = find_working_powershell()
        if os.name != "nt" or not ps_bin:
            self.skipTest("Test hybrydowy PowerShell + Python wymaga Windows PowerShell")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws, _before = smoke_live.prepare_workspace(REPO / "sandbox", tmp, "ps-py-dual")
            report_md = tmp / "dual_report.md"
            stats_store = StatsStore(tmp / "stats.jsonl")
            bk_dir = tmp / "backups"

            dev_sb = h.WorkspaceSandbox(
                ws, auto_approve_cmd=True, allow_pwsh=True, python=sys.executable,
                backup_dir=bk_dir, echo=quiet,
            )
            judge_sb = h.WorkspaceSandbox(
                ws, auto_approve_cmd=True, allow_pwsh=True, python=sys.executable,
                backup_dir=bk_dir, write_guard=make_judge_write_guard(allow_all_writes=False), echo=quiet,
            )

            # Sprawdź, że prompt Sędziego zawiera oba środowiska: PowerShell i Python
            jp = build_judge_system_prompt(judge_sb, style="standard")
            self.assertIn("PowerShell", jp)
            self.assertIn("Python", jp)

            ps_dev_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"
            ps_judge_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_judge.ps1"
            py_judge_cmd = "python -m unittest test_judge.py -v"

            # DEVELOPER:
            # Runda 1: naprawia math.psm1 i power(), ale ZAPOMINA o safe_div(a, 0) -> done!
            # Runda 2 (po feedbacku Sędziego): naprawia safe_div(), puszcza testy Sędziego -> done!
            dev_drv = FakeDualDriver("deepseek", [
                # Runda 1
                ("", [json.dumps({"tool": "replace_in_file", "args": {
                    "path": "math.psm1", "old_str": "return $Number + $Number", "new_str": "return $Number * $Number",
                }})]),
                ("", [json.dumps({"tool": "replace_in_file", "args": {
                    "path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b",
                }})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": ps_dev_cmd}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "Naprawiono Get-Square i power()."}})]),
                # Runda 2
                ("", [json.dumps({"tool": "replace_in_file", "args": {
                    "path": "calc.py",
                    "old_str": "def safe_div(a, b):\n    return a / b",
                    "new_str": "def safe_div(a, b):\n    if b == 0:\n        raise ValueError('zero')\n    return a / b",
                }})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "Naprawiono safe_div(a, 0) -> ValueError; testy Sędziego przechodzą."}})]),
            ])

            # SĘDZIA / TESTER:
            # Runda 1: pisze niezależny test PowerShell (test_judge.ps1) + Python (test_judge.py),
            #          uruchamia oba -> PS PASS, Python FAIL (ZeroDivisionError zamiast ValueError) -> verdict(approved=False)!
            # Runda 2: uruchamia ponownie oba testy (PS + Python) -> oba EXIT 0 -> verdict(approved=True, score=10)!
            judge_ps_test = (
                "$ErrorActionPreference = 'Stop'\n"
                "Import-Module (Join-Path $PSScriptRoot 'math.psm1') -Force\n"
                "if ((Get-Square -Number 0) -ne 0) { exit 1 }\n"
                "if ((Get-Square -Number -4) -ne 16) { exit 1 }\n"
                "Write-Output 'JUDGE PS OK'\n"
            )
            judge_py_test = (
                "import unittest\n"
                "from calc import power, safe_div\n"
                "class TestJudge(unittest.TestCase):\n"
                "    def test_power_zero(self): self.assertEqual(power(5, 0), 1)\n"
                "    def test_safe_div_zero(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            safe_div(10, 0)\n"
            )
            judge_drv = FakeDualDriver("gemini", [
                # Runda 1
                ("", [json.dumps({"tool": "write_file", "args": {"path": "test_judge.ps1", "content": judge_ps_test}})]),
                ("", [json.dumps({"tool": "write_file", "args": {"path": "test_judge.py", "content": judge_py_test}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": ps_judge_cmd}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})]),
                ("", [json.dumps({"tool": "verdict", "args": {
                    "approved": False,
                    "score": 5,
                    "summary": "PowerShell ok, ale safe_div(10, 0) rzuca ZeroDivisionError zamiast ValueError.",
                    "issues": ["calc.py: safe_div(a, 0) musi rzucać ValueError"],
                    "tests_written": ["test_judge.ps1", "test_judge.py"],
                    "tests_passed": False,
                }})]),
                # Runda 2
                ("", [json.dumps({"tool": "run_command", "args": {"command": ps_judge_cmd}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})]),
                ("", [json.dumps({"tool": "verdict", "args": {
                    "approved": True,
                    "score": 10,
                    "summary": "Oba niezależne testy (PowerShell test_judge.ps1 i Python test_judge.py) przeszły z exit_code 0.",
                    "issues": [],
                    "tests_written": ["test_judge.ps1", "test_judge.py"],
                    "tests_passed": True,
                }})]),
            ])

            res = run_dual_task(
                dev_driver=dev_drv,
                judge_driver=judge_drv,
                dev_sandbox=dev_sb,
                judge_sandbox=judge_sb,
                task=smoke_live.SCENARIO_PROMPTS["ps-py-dual"],
                max_rounds=3,
                dev_max_steps=10,
                judge_max_steps=10,
                logger=h.RunLogger(tmp / "dual.log"),
                helpers=h._dual_helpers(),
                stats_store=stats_store,
                report_path=report_md,
                echo=quiet,
            )

            self.assertEqual(res.status, "approved")
            self.assertEqual(len(res.rounds), 2)
            self.assertFalse(res.rounds[0].judge_verdict.approved)
            self.assertTrue(res.rounds[1].judge_verdict.approved)
            self.assertEqual(res.rounds[1].judge_verdict.score, 10)
            self.assertTrue((ws / "test_judge.ps1").is_file())
            self.assertTrue((ws / "test_judge.py").is_file())
            self.assertTrue(report_md.is_file())
            rep_txt = report_md.read_text(encoding="utf-8")
            self.assertIn("APPROVED", rep_txt)
            self.assertIn("test_judge.ps1", rep_txt)
            self.assertIn("test_judge.py", rep_txt)
            # Statystyki zapisały oba modele (2 rundy x 2 role = 4 rekordy)
            self.assertEqual(len(stats_store.load()), 4)

    def test_harness_ps1_dual_and_smoke_dual_route_flags_cleanly(self):
        ps_bin = find_working_powershell()
        if os.name != "nt" or not ps_bin:
            self.skipTest("Test PowerShell 5.1 uruchamiany tylko na Windows")
        ps1 = REPO / "harness.ps1"
        p1 = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), "smoke-dual", "ps-py-dual", "deepseek", "gemini", "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("--dual", p1.stdout)
        self.assertIn("--judge-profile", p1.stdout)
        self.assertIn("--judge-python", p1.stdout)
        self.assertNotIn("unrecognized arguments", p1.stderr)


if __name__ == "__main__":
    unittest.main()
