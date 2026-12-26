"""Testy jednostkowe i integracyjne dla v4.2.0:
- nowe komendy /slash: /rounds <0-20|until>, /criteria, /autocommit, /compliance,
- szybki onboarding projektów (--init-criteria + --init-project-config),
- eksport compliance w formacie JSON (--compliance-json),
- rozbudowa kreatora --wizard (tryb strict-full + --until-approved),
- obsługa --until-approved / --criteria / --auto-commit w smoke_live.py,
- świeżość i spójność całej dokumentacji v4.2 (w tym docs/USER_MANUAL.md).
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import smoke_live
import web_agent_harness as h
from harness.dual import AcceptanceCriterion, load_dual_presets
from harness.git_auto import GitAutoCommitter
from harness.management import handle_slash_command, init_criteria_file
from harness.stats import StatsStore
from harness.wizard import build_launch_command, run_config_wizard


class _DummyDriver:
    def current_url(self) -> str:
        return "https://chat.deepseek.com/a/chat/s/demo"

    def list_open_tabs(self) -> list[str]:
        return [self.current_url()]


class TestV420InteractiveSlashCommands(unittest.TestCase):
    def test_rounds_criteria_autocommit_and_compliance_slash_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, echo=lambda *_: None)
            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            drv = _DummyDriver()
            stats = StatsStore(root / "stats.jsonl")
            dual_state = {"judge_cfg": cfg, "judge_driver": drv, "max_rounds": 3, "until_approved": False, "judge_test_only": True}
            criteria_list: list[AcceptanceCriterion] = []
            committer = GitAutoCommitter(root, enabled=False, echo=lambda *_: None)

            def run_slash(cmd: str) -> str:
                out: list[str] = []
                res = handle_slash_command(
                    cmd, cfg, drv, sb, stats, [], reset_context_cb=lambda: None,
                    echo=out.append, dual_state=dual_state,
                    criteria_list=criteria_list, auto_committer=committer,
                )
                self.assertEqual(res, "handled")
                return "\n".join(out)

            # 1) /rounds until oraz /rounds 0 włączają --until-approved; /rounds 5 ustawia limit
            out_until = run_slash("/rounds until")
            self.assertTrue(dual_state["until_approved"])
            self.assertEqual(dual_state["max_rounds"], 0)
            self.assertIn("--until-approved", out_until)

            out_5 = run_slash("/rounds 5")
            self.assertFalse(dual_state["until_approved"])
            self.assertEqual(dual_state["max_rounds"], 5)
            self.assertIn("max_rounds=5", out_5)

            out_0 = run_slash("/rounds 0")
            self.assertTrue(dual_state["until_approved"])
            self.assertIn("max_rounds=∞", out_0)

            # 2) /criteria add, list, save, clear
            self.assertIn("Brak aktywnych", run_slash("/criteria"))
            run_slash("/criteria add Wszystkie testy przechodzą")
            run_slash("/criteria add Obsługa wartości ujemnych")
            self.assertEqual(len(criteria_list), 2)
            out_list = run_slash("/criteria list")
            self.assertIn("AC-1", out_list)
            self.assertIn("AC-2", out_list)

            out_save = run_slash("/criteria save")
            self.assertIn("CRITERIA.md", out_save)
            saved_md = (root / "CRITERIA.md").read_text(encoding="utf-8")
            self.assertIn("AC-1: Wszystkie testy przechodzą", saved_md)
            self.assertIn("AC-2: Obsługa wartości ujemnych", saved_md)

            run_slash("/criteria clear")
            self.assertEqual(criteria_list, [])

            # 3) /autocommit status, on <branch>, status, off
            self.assertIn("WYŁĄCZONY", run_slash("/autocommit"))
            out_on = run_slash("/autocommit on harness/live")
            self.assertTrue(committer.enabled)
            self.assertEqual(committer.branch, "harness/live")
            self.assertIn("harness/live", out_on)

            out_status = run_slash("/status")
            self.assertIn("auto_commit=ON", out_status)
            self.assertIn("kryteria=0", out_status)

            run_slash("/autocommit off")
            self.assertFalse(committer.enabled)

            # 4) /compliance wewnątrz sesji
            out_comp = run_slash("/compliance")
            self.assertIn("WERDYKT COMPLIANCE: PASS", out_comp)


class TestV420OnboardingComplianceJsonWizardAndSmoke(unittest.TestCase):
    def test_cli_compliance_json_outputs_valid_pass_json(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = h.main(["--compliance-json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["all_commercial_free"])
        self.assertEqual(data["third_party_imports"], {"playwright": ["harness/driver.py"]})
        self.assertEqual(data["dangerous_calls"], [])
        self.assertTrue(data["version"].startswith("4."))

    def test_init_project_config_and_init_criteria_together(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Program.cs").write_text("class P {}\n", encoding="utf-8")
            (ws / "App.csproj").write_text("<Project />\n", encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = h.main([str(ws), "--init-project-config", "--init-criteria"])
            self.assertEqual(rc, 0)
            self.assertTrue((ws / ".harness.json").is_file())
            self.assertTrue((ws / "CRITERIA.md").is_file())

            crit_txt = (ws / "CRITERIA.md").read_text(encoding="utf-8")
            self.assertIn("AC-1:", crit_txt)
            self.assertIn("dotnet", crit_txt)

            # Bez --force zwraca błąd przy próbie nadpisania
            with self.assertRaises(FileExistsError):
                init_criteria_file(ws, h.IGNORED_DIRS, force=False)
            # Z --force nadpisuje poprawnie
            p2 = init_criteria_file(ws, h.IGNORED_DIRS, force=True)
            self.assertEqual(p2.resolve(), (ws / "CRITERIA.md").resolve())

    def test_wizard_strict_full_mode_and_until_approved_launch_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "proj"
            ws.mkdir()
            state = Path(td) / "state"
            # dual (1) -> preset 1 -> pick tabs (2) -> strict-full (4) -> rounds='until' -> zapis projektu ('y')
            answers = iter(["1", "1", "2", "4", "until", "y"])
            plan = run_config_wizard(
                profiles=h.DEFAULT_PROFILES,
                presets=load_dual_presets(),
                workspace=ws,
                input_func=lambda _p: next(answers),
                echo=lambda *_: None,
                state_dir=state,
            )
            self.assertTrue(plan["dual"])
            self.assertEqual(plan["cmd_policy"], "strict")
            self.assertTrue(plan["auto_verify"])
            self.assertTrue(plan["auto_commit"])
            self.assertEqual(plan["auto_commit_branch"], "harness/work")
            self.assertTrue(plan["until_approved"])
            self.assertEqual(plan["max_rounds"], 0)

            cmd = build_launch_command(plan, ws)
            self.assertIn("--until-approved", cmd)
            self.assertIn("--auto-commit", cmd)
            self.assertIn("--auto-commit-branch harness/work", cmd)
            self.assertIn("--cmd-policy strict", cmd)

            saved = json.loads((ws / ".harness.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["until_approved"])
            self.assertTrue(saved["auto_commit"])
            self.assertEqual(saved["auto_commit_branch"], "harness/work")

    def test_smoke_live_parser_accepts_v420_dual_flags(self) -> None:
        parser = smoke_live.build_arg_parser()
        ns = parser.parse_args([
            "--dual", "--dual-preset", "deepseek-dual",
            "--until-approved", "--max-stagnation-rounds", "4",
            "--criteria", "Test 1", "--criteria", "Test 2",
            "--auto-commit", "--auto-commit-branch", "harness/smoke",
        ])
        self.assertTrue(ns.dual)
        self.assertTrue(ns.until_approved)
        self.assertEqual(ns.max_stagnation_rounds, 4)
        self.assertEqual(ns.criteria, ["Test 1", "Test 2"])
        self.assertTrue(ns.auto_commit)
        self.assertEqual(ns.auto_commit_branch, "harness/smoke")

    def test_all_docs_exist_and_are_updated_to_v42(self) -> None:
        required_docs = [
            "README.md",
            "pyproject.toml",
            "CHANGELOG.md",
            "docs/CLI_REFERENCE.md",
            "docs/USER_MANUAL.md",
            "docs/ARCHITECTURE.md",
            "docs/CONFIGURATION.md",
            "docs/OPERATIONS.md",
            "docs/VERSIONS.md",
        ]
        for rel in required_docs:
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Brak pliku dokumentacji: {rel}")
            txt = p.read_text(encoding="utf-8")
            self.assertGreater(len(txt), 800, f"Dokument {rel} jest zbyt krótki")

        # Każdy główny dokument powinien wskazywać aktualną serię v4.6 w nagłówku (pierwsze 10 linii)
        for rel in ("README.md", "docs/CLI_REFERENCE.md", "docs/USER_MANUAL.md", "docs/ARCHITECTURE.md", "docs/CONFIGURATION.md", "docs/OPERATIONS.md"):
            head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:10])
            self.assertIn("v4.6", head, f"Nieaktualny nagłówek w {rel}:\n{head}")

        manual = (REPO_ROOT / "docs" / "USER_MANUAL.md").read_text(encoding="utf-8")
        for needle in (
            ".\\harness.ps1 init",
            ".\\harness.ps1 compliance --json",
            "--until-approved",
            "--auto-commit",
            "CRITERIA.md",
            "/criteria",
            "/autocommit",
            "/rounds",
            "--cmd-policy strict",
            "Qwen 3.8",
        ):
            self.assertIn(needle, manual, f"Brak '{needle}' w docs/USER_MANUAL.md")


if __name__ == "__main__":
    unittest.main()
