"""Testy jednostkowe v4.4.0:
- reguła strict dla PowerShell: w --cmd-policy strict PowerShell ZAWSZE wymaga ręcznej zgody [y/N] (nawet w TURBO / --auto-cmd),
- blokada edycji jednego pliku (--only-file) w Full i Minimal,
- tryb propozycji (--dry-run --proposal-out) dla podglądu Diff + CodeLens w VS Code,
- przenośny .vscode/tasks.json (0 osobistych ścieżek) oraz komplet plików publikacji GitHub (LICENSE, requirements.txt, publish_github.ps1).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_agent_harness as h
from harness.languages import init_vscode_workspace
from harness.security import AuditLogger

spec = importlib.util.spec_from_file_location("qwen_mini_v440", str(REPO_ROOT / "minimal" / "qwen_mini_harness.py"))
assert spec and spec.loader
mini = importlib.util.module_from_spec(spec)
sys.modules["qwen_mini_v440"] = mini
spec.loader.exec_module(mini)


class TestV440StrictPwshOnlyFileAndProposals(unittest.TestCase):
    def test_strict_policy_always_requires_manual_approval_for_powershell_even_in_turbo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "hello.ps1").write_text("Write-Output 'PWSH_OK'\n", encoding="utf-8")
            asks: list[str] = []
            answers = iter(["n", "y", "n"])  # 1. PS odrzucone, 2. PS zaakceptowane, 3. PS nadal pyta i odrzucone!

            def fake_input(prompt: str) -> str:
                asks.append(prompt)
                return next(answers)

            audit = AuditLogger(Path(td) / "audit.jsonl")
            sb = h.WorkspaceSandbox(
                root=root,
                auto_approve_cmd=True,  # TURBO / --auto-cmd włączone!
                cmd_policy="strict",
                allow_pwsh=True,
                python=sys.executable,
                audit_logger=audit,
                input_func=fake_input,
                echo=lambda *_: None,
            )

            # 1) Zwykła bezpieczna komenda Python w strict + TURBO działa BEZ pytania
            r_py = sb.run_command('python -c "print(123)"')
            self.assertTrue(r_py["ok"], r_py)
            self.assertEqual(len(asks), 0)

            # 2) Polecenie PowerShell w strict ZAWSZE pyta ręcznie (mimo auto_approve_cmd=True!)
            r_ps1 = sb.run_command("powershell -NoProfile -NonInteractive -File hello.ps1")
            self.assertFalse(r_ps1["ok"])
            self.assertTrue(r_ps1.get("rejected"))
            self.assertEqual(len(asks), 1)
            self.assertIn("[STRICT", asks[0])

            # 3) Ręczna zgoda 'y' pozwala wykonać raz...
            r_ps2 = sb.run_command("powershell -NoProfile -NonInteractive -File hello.ps1")
            self.assertTrue(r_ps2["ok"], r_ps2)
            self.assertIn("PWSH_OK", r_ps2["stdout"])
            self.assertEqual(len(asks), 2)

            # 4) ...a kolejne wywołanie PowerShell NADAL pyta ręcznie (nigdy nie przechodzi w auto)!
            r_ps3 = sb.run_command("powershell -NoProfile -NonInteractive -File hello.ps1")
            self.assertFalse(r_ps3["ok"])
            self.assertEqual(len(asks), 3)

    def test_minimal_strict_turbo_also_forces_manual_approval_for_powershell(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ok.ps1").write_text("Write-Output 'MINI_PS'\n", encoding="utf-8")
            asks: list[str] = []
            sb = mini.MiniSandbox(
                root, mode="turbo", strict=True, allow_pwsh=True,
                python=sys.executable,
                input_func=lambda p: (asks.append(p) or "n"),
                echo=lambda *_: None,
            )
            r = sb.run_command("powershell -NoProfile -NonInteractive -File ok.ps1")
            self.assertFalse(r["ok"])
            self.assertTrue(r.get("rejected"))
            self.assertEqual(len(asks), 1)
            self.assertIn("[STRICT", asks[0])

    def test_only_file_blocks_all_other_files_in_full_and_minimal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "b.py").write_text("y = 2\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, only_file="a.py", echo=lambda *_: None)
            # Odczyt b.py jest nadal dozwolony dla kontekstu!
            self.assertTrue(sb.read_file("b.py")["ok"])
            # Zapis do a.py działa
            self.assertTrue(sb.replace_in_file("a.py", "x = 1", "x = 42")["ok"])
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "x = 42\n")
            # Zapis lub usunięcie b.py MUSI zostać zablokowane
            res_b = sb.dispatch("replace_in_file", {"path": "b.py", "old_str": "y = 2", "new_str": "y = 9"})
            self.assertFalse(res_b["ok"])
            self.assertIn("--only-file", res_b["error"])
            self.assertEqual((root / "b.py").read_text(encoding="utf-8"), "y = 2\n")

            # To samo w wersji minimalnej
            msb = mini.MiniSandbox(root, mode="turbo", only_file="a.py", echo=lambda *_: None)
            res_mb = msb.replace_in_file("b.py", "y = 2", "y = 99")
            self.assertFalse(res_mb["ok"])
            self.assertIn("--only-file", res_mb["error"])

    def test_proposal_out_writes_json_without_touching_disk_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
            prop_json = Path(td) / "proposal.json"

            sb = h.WorkspaceSandbox(root, dry_run=True, only_file="app.py", proposal_file=prop_json, echo=lambda *_: None)
            res = sb.replace_in_file("app.py", "return 1", "return 2")
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            # Plik na dysku NIE został zmieniony!
            self.assertIn("return 1", (root / "app.py").read_text(encoding="utf-8"))
            # Ale plik propozycji JSON zawiera pełny oryginał i propozycję dla VS Code!
            data = json.loads(prop_json.read_text(encoding="utf-8"))
            self.assertEqual(data["only_file"], "app.py")
            self.assertEqual(len(data["proposals"]), 1)
            self.assertIn("return 2", data["proposals"][0]["updated"])

    def test_portable_vscode_tasks_and_github_publish_kit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_sim = Path(td)
            out = init_vscode_workspace(repo_sim, repo_sim, force=True)
            txt = out.read_text(encoding="utf-8")
            self.assertIn("${workspaceFolder}/web_agent_harness.py", txt)
            self.assertNotIn(str(repo_sim), txt)

        self.assertTrue((REPO_ROOT / "LICENSE").is_file())
        self.assertIn("MIT License", (REPO_ROOT / "LICENSE").read_text(encoding="utf-8"))
        self.assertTrue((REPO_ROOT / "requirements.txt").is_file())
        self.assertIn("playwright", (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8"))
        self.assertTrue((REPO_ROOT / "publish_github.ps1").is_file())


if __name__ == "__main__":
    unittest.main()
