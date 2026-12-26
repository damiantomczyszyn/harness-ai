"""Testy jednostkowe i integracyjne dla v4.3.0:
- minimalna, samodzielna wersja testowa pod Qwena / web-chaty (minimal/qwen_mini_harness.py),
  tryb approve (zatwierdzanie edycji i komend, odrzucenie, przełączenie w locie na turbo),
  tryb turbo (autonomia w twardym sandboxie), bezpieczeństwo i audyt AST;
- zero-zależnościowa wtyczka VS Code (vscode-extension/), offline packager .vsix oraz testy Node.js.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MINI_PY = REPO_ROOT / "minimal" / "qwen_mini_harness.py"
VSCODE_EXT_DIR = REPO_ROOT / "vscode-extension"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mini = _load_module("qwen_mini_harness", MINI_PY)
vsix_builder = _load_module("build_vsix", VSCODE_EXT_DIR / "build_vsix.py")


class _MiniScriptedDriver:
    def __init__(self, replies: list[tuple[str, list[str]]]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self.prompts.append(prompt)
        if not self._replies:
            raise AssertionError("Brak zakolejkowanych odpowiedzi")
        return self._replies.pop(0)


class TestMinimalQwenHarness(unittest.TestCase):
    def test_minimal_file_is_truly_standalone_and_compliance_clean(self) -> None:
        """Sprawdza AST: ZERO importów z harness/, jedyny zewnętrzny import to playwright, 0 eval/exec/pickle."""
        src = MINI_PY.read_text(encoding="utf-8")
        self.assertLess(len(src.splitlines()), 800, "Wersja minimalna powinna pozostać krótka i prosta do audytu")
        tree = ast.parse(src)
        stdlib = set(sys.stdlib_module_names)
        third_party: set[str] = set()
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module.split(".")[0]]
            for m in mods:
                self.assertNotEqual(m, "harness", "minimal/qwen_mini_harness.py musi być 100% samodzielny (bez importu harness)")
                if m not in stdlib:
                    third_party.add(m)
        self.assertEqual(third_party, {"playwright"})
        for bad in ("eval(", "exec(", "pickle.load"):
            self.assertNotIn(bad, src)

    def test_minimal_sandbox_security_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ok.py").write_text("x = 1\n", encoding="utf-8")
            (root / ".env").write_text("API_KEY=sk-12345678901234567890123456\n", encoding="utf-8")
            (root / "run.ps1").write_text("Write-Output 'ok'\n", encoding="utf-8")

            sb = mini.MiniSandbox(root, mode="turbo", strict=True, allow_pwsh=False, echo=lambda *_: None)
            for bad_path in ("../outside.txt", "C:\\Windows\\win.ini", "/etc/passwd", "CON.txt", "ok.py:ads", ".env", "secret.key", "secrets.json"):
                with self.assertRaises(PermissionError, msg=f"Powinno zablokować ścieżkę: {bad_path}"):
                    sb.safe_path(bad_path)

            for bad_cmd in (
                "python a.py & calc",
                "python a.py | findstr x",
                "cd ..",
                "echo %USERPROFILE%",
                "echo $env:PATH",
                "dotnet watch run",
                "python manage.py runserver",
                "curl https://evil.example",
                "git push origin main",
                "powershell -NoProfile -NonInteractive -File run.ps1",
            ):
                with self.assertRaises(PermissionError, msg=f"Powinno zablokować komendę: {bad_cmd}"):
                    sb.validate_command(bad_cmd)

            # Bezpieczne komendy w --strict przechodzą
            sb.validate_command("python -m unittest discover -v")
            sb.validate_command("dotnet test --nologo")
            sb.validate_command("git status")

            # Kontrolowany PowerShell z --allow-pwsh przechodzi, ale -EncodedCommand / IEX zawsze zablokowane!
            sb_ps = mini.MiniSandbox(root, mode="turbo", strict=True, allow_pwsh=True, echo=lambda *_: None)
            sb_ps.validate_command("powershell -NoProfile -NonInteractive -File run.ps1")
            with self.assertRaises(PermissionError):
                sb_ps.validate_command("powershell -NoProfile -NonInteractive -EncodedCommand AAAA")
            with self.assertRaises(PermissionError):
                sb_ps.validate_command("powershell -NoProfile -NonInteractive -File ../evil.ps1")

            # Redakcja sekretów
            red = mini.redact_secrets("token=ghp_123456789012345678901234567890 Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.aaaa.bbbb")
            self.assertNotIn("ghp_123456", red)
            self.assertIn("[REDACTED", red)

    def test_extract_action_supports_qwen_tool_call_think_tags_and_pre_blocks(self) -> None:
        raw = "<think>myślę nad rozwiązaniem...</think>\n<tool_call>\n{\"name\": \"replace_in_file\", \"arguments\": {\"path\": \"a.py\", \"old_str\": \"if __name__ == '__main__':\", \"new_str\": \"if __name__ == '__main__':\\n    print(1)\",}}\n</tool_call>"
        act = mini.extract_action(raw, [])
        self.assertIsNotNone(act)
        self.assertEqual(act["tool"], "replace_in_file")
        self.assertIn("__name__", act["args"]["old_str"])

    def test_approve_mode_rejects_accepts_and_upgrades_to_turbo_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            # Odpowiedzi użytkownika: 1) 'n' odrzuca złą edycję, 2) 't' akceptuje dobrą edycję i włącza TURBO (3. komenda bez pytania!)
            answers = iter(["n", "t"])
            asks: list[str] = []

            def fake_input(prompt: str) -> str:
                asks.append(prompt)
                return next(answers)

            sb = mini.MiniSandbox(root, mode="approve", python=sys.executable, input_func=fake_input, echo=lambda *_: None)
            drv = _MiniScriptedDriver([
                ("", [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "   2 |     return a * b", "new_str": "    return a + b"}})]),
                ("", [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "    return a * b", "new_str": "    return a ** b"}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power i zweryfikowano."}})]),
            ])
            st = mini.run_mini_task(drv, sb, "Napraw power", max_steps=6, delay=0.0, echo=lambda *_: None, input_func=fake_input)
            self.assertEqual(st, "done")
            self.assertEqual(sb.mode, "turbo")
            self.assertEqual(len(asks), 2, "Po przełączeniu na 't' komenda run_command nie powinna już pytać")
            self.assertIn("return a ** b", (root / "calc.py").read_text(encoding="utf-8"))
            self.assertTrue(any("odrzucił edycję" in p for p in drv.prompts))

    def test_turbo_mode_runs_without_any_user_prompt_but_enforces_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=1234567890\n", encoding="utf-8")

            def fail_if_asked(_p: str) -> str:
                raise AssertionError("Tryb TURBO nie może pytać użytkownika o zatwierdzenie bezpiecznych akcji!")

            sb = mini.MiniSandbox(root, mode="turbo", python=sys.executable, input_func=fail_if_asked, echo=lambda *_: None)
            # Próba odczytu .env musi zostać zablokowana nawet w TURBO!
            res_env = sb.dispatch("read_file", {"path": ".env"})
            self.assertFalse(res_env["ok"])

            drv = _MiniScriptedDriver([
                ("", [json.dumps({"tool": "read_file", "args": {"path": "calc.py"}})]),
                ("", [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "return a - b", "new_str": "return a + b"}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": "python -c \"import calc; assert calc.add(2, 3) == 5\""}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "OK"}})]),
            ])
            st = mini.run_mini_task(drv, sb, "Napraw add", max_steps=6, delay=0.0, echo=lambda *_: None, input_func=fail_if_asked)
            self.assertEqual(st, "done")
            self.assertIn("return a + b", (root / "calc.py").read_text(encoding="utf-8"))


class TestVSCodeExtensionAndVsix(unittest.TestCase):
    def test_extension_has_zero_npm_dependencies_and_valid_vsix_archive(self) -> None:
        pkg = json.loads((VSCODE_EXT_DIR / "package.json").read_text(encoding="utf-8"))
        self.assertFalse(pkg.get("dependencies"), "Wtyczka musi mieć 0 zewnętrznych zależności npm")
        self.assertFalse(pkg.get("devDependencies"), "Wtyczka musi mieć 0 devDependencies npm")
        self.assertEqual(pkg["publisher"], "harness-ai")
        self.assertEqual(pkg["name"], "harness-ai-vscode")

        with tempfile.TemporaryDirectory() as td:
            out_vsix = Path(td) / "test.vsix"
            built = vsix_builder.build_vsix(VSCODE_EXT_DIR, out_vsix)
            self.assertTrue(built.is_file())
            with zipfile.ZipFile(built, "r") as zf:
                names = set(zf.namelist())
                for req in (
                    "[Content_Types].xml",
                    "extension.vsixmanifest",
                    "extension/package.json",
                    "extension/extension.js",
                    "extension/command_builder.js",
                    "extension/review_engine.js",
                    "extension/native/cdp_client.js",
                    "extension/native/sandbox.js",
                    "extension/native/agent_runner.js",
                    "extension/README.md",
                    "extension/media/icon.svg",
                ):
                    self.assertIn(req, names, f"Brak pliku {req} w paczce .vsix")
                # Zweryfikuj poprawność XML obu manifestów OPC
                ET.fromstring(zf.read("[Content_Types].xml"))
                manifest_xml = ET.fromstring(zf.read("extension.vsixmanifest"))
                self.assertTrue(manifest_xml.tag.endswith("PackageManifest"))

    def test_node_syntax_and_extension_js_unit_suite(self) -> None:
        for js_file in (
            "command_builder.js",
            "review_engine.js",
            "extension.js",
            "test_extension.js",
            "native/cdp_client.js",
            "native/sandbox.js",
            "native/agent_runner.js",
        ):
            p = VSCODE_EXT_DIR / js_file
            chk = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True, timeout=15)
            self.assertEqual(chk.returncode, 0, f"node --check failed for {js_file}: {chk.stderr}")

        run = subprocess.run(["node", str(VSCODE_EXT_DIR / "test_extension.js")], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, f"test_extension.js failed:\n{run.stdout}\n{run.stderr}")
        self.assertIn("VSCODE_EXTENSION_JS_TESTS_OK", run.stdout)


if __name__ == "__main__":
    unittest.main()
