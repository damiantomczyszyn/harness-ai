"""Testy wsparcia językowego (Python, C#/.NET, PowerShell, HTML/JS/TS), UTF-8 BOM, walidacji składni i VS Code."""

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
from harness.languages import (  # noqa: E402
    build_vscode_tasks_config,
    check_file_syntax,
    detect_multilang_tools,
    detect_workspace_languages,
    init_vscode_workspace,
    read_text_with_meta,
    write_text_with_meta,
)


def quiet(*_a, **_kw) -> None:
    pass


class TestBomAndLineEndings(unittest.TestCase):
    def test_preserves_utf8_bom_and_crlf_for_csharp_and_powershell(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ps1 = root / "deploy.ps1"
            cs = root / "Program.cs"
            raw_ps = b"\xef\xbb\xbffunction Get-Status {\r\n    return 'OK'\r\n}\r\n"
            raw_cs = b"\xef\xbb\xbfpublic class App {\r\n    public int Value => 1;\r\n}\r\n"
            ps1.write_bytes(raw_ps)
            cs.write_bytes(raw_cs)

            text, nl, bom = read_text_with_meta(ps1)
            self.assertTrue(bom)
            self.assertEqual(nl, "\r\n")
            self.assertFalse(text.startswith("\ufeff"))

            sb = h.WorkspaceSandbox(root, echo=quiet)
            res1 = sb.replace_in_file("deploy.ps1", "return 'OK'", "return 'DONE'")
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["syntax"]["ok"])
            out_ps = ps1.read_bytes()
            self.assertTrue(out_ps.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", out_ps)
            self.assertIn(b"return 'DONE'", out_ps)

            res2 = sb.replace_in_file("Program.cs", "Value => 1;", "Value => 42;")
            self.assertTrue(res2["ok"])
            self.assertTrue(res2["syntax"]["ok"])
            out_cs = cs.read_bytes()
            self.assertTrue(out_cs.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"Value => 42;\r\n", out_cs)

            # Zwykły plik bez BOM nie dostaje BOM
            py = root / "plain.py"
            write_text_with_meta(py, "x = 1\n", newline="\n", has_bom=False)
            self.assertFalse(py.read_bytes().startswith(b"\xef\xbb\xbf"))


class TestMultiLanguageDetection(unittest.TestCase):
    def test_csharp_project_detection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "App.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>'
                '<ItemGroup><PackageReference Include="xunit" Version="2.9.0" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            (root / "Program.cs").write_text("Console.WriteLine(1);\n", encoding="utf-8")
            (root / "bin").mkdir()
            (root / "bin" / "ignored.cs").write_text("// ignored\n", encoding="utf-8")

            langs, tools = detect_multilang_tools(root, h.IGNORED_DIRS)
            self.assertIn("csharp", langs)
            joined = " ".join(tools)
            self.assertIn("net8.0", joined)
            self.assertIn("xunit", joined)

            sb = h.WorkspaceSandbox(root, echo=quiet)
            env_prompt = "\n".join(sb.describe_environment())
            self.assertIn("csharp", env_prompt)

    def test_powershell_project_detection_with_and_without_allow_pwsh(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Utils.psm1").write_text("function Invoke-Ping { 'pong' }\n", encoding="utf-8")
            (root / "Utils.Tests.ps1").write_text("Describe 'Ping' { It 'works' { 1 | Should -Be 1 } }\n", encoding="utf-8")

            langs, tools_off = detect_multilang_tools(root, h.IGNORED_DIRS, allow_pwsh=False)
            self.assertIn("powershell", langs)
            self.assertIn("--allow-pwsh", " ".join(tools_off))

            with mock.patch("shutil.which", return_value="C:\\Program Files\\PowerShell\\7\\pwsh.exe"):
                _l, tools_on = detect_multilang_tools(root, h.IGNORED_DIRS, allow_pwsh=True)
            self.assertIn("Invoke-Pester", " ".join(tools_on))

    def test_web_html_js_ts_project_detection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "index.html").write_text("<!doctype html><html><body><h1>Hi</h1></body></html>\n", encoding="utf-8")
            (root / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
            (root / "package.json").write_text(json.dumps({
                "scripts": {"test": "vitest run", "lint": "eslint .", "build": "vite build"},
                "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.0.0", "eslint": "^9.0.0"},
            }), encoding="utf-8")

            langs, tools = detect_multilang_tools(root, h.IGNORED_DIRS)
            self.assertIn("web", langs)
            joined = " ".join(tools)
            self.assertIn("npx vitest run", joined)
            self.assertIn("npx tsc --noEmit", joined)
            self.assertIn("npx eslint .", joined)
            self.assertIn("`npm test`", joined)

    def test_polyglot_workspace_detects_all_four(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "a.cs").write_text("class A {}\n", encoding="utf-8")
            (root / "a.ps1").write_text("Write-Output 1\n", encoding="utf-8")
            (root / "index.html").write_text("<div>ok</div>\n", encoding="utf-8")
            self.assertEqual(set(detect_workspace_languages(root, h.IGNORED_DIRS)),
                             {"python", "csharp", "powershell", "web"})


class TestZeroShellSyntaxCheckers(unittest.TestCase):
    def test_python_json_xml_html_csharp_ps_js(self):
        self.assertTrue(check_file_syntax(Path("a.py"), "def f():\n    return 1\n")["ok"])
        self.assertFalse(check_file_syntax(Path("a.py"), "def f(:\n    pass\n")["ok"])

        self.assertTrue(check_file_syntax(Path("a.json"), '{"a": [1, 2]}')["ok"])
        self.assertFalse(check_file_syntax(Path("a.json"), '{"a": [1, }')["ok"])

        self.assertTrue(check_file_syntax(Path("App.csproj"), "<Project><PropertyGroup /></Project>")["ok"])
        self.assertFalse(check_file_syntax(Path("App.csproj"), "<Project><PropertyGroup></Project>")["ok"])

        self.assertTrue(check_file_syntax(Path("index.html"), "<html><body><img src='a.png'><div>ok</div></body></html>")["ok"])
        self.assertFalse(check_file_syntax(Path("index.html"), "<div><span>oops</div></span>")["ok"])
        self.assertFalse(check_file_syntax(Path("index.html"), "<html><body><script>const x=1;</body></html>")["ok"])

        # C# / PowerShell / JS bilans nawiasów z ignorowaniem stringów i komentarzy
        self.assertTrue(check_file_syntax(Path("A.cs"), 'class A { string s = "{ not a brace"; /* } */ }')["ok"])
        self.assertFalse(check_file_syntax(Path("A.cs"), "class A { void M() { return; }")["ok"])

        self.assertTrue(check_file_syntax(Path("s.ps1"), '<# } #>\nfunction F { $s = "{" }\n')["ok"])
        self.assertFalse(check_file_syntax(Path("s.ps1"), "function F {\n  Write-Host 'hi'\n")["ok"])

        self.assertTrue(check_file_syntax(Path("app.js"), "const fn = () => { return `{`; }; // }\n")["ok"])
        self.assertFalse(check_file_syntax(Path("app.js"), "const fn = () => { return [1, 2; };")["ok"])

        # Zwykły plik tekstowy nie ma walidatora
        self.assertIsNone(check_file_syntax(Path("notes.txt"), "dowolny tekst {{{"))

    def test_write_file_reports_syntax_warning_in_result(self):
        with tempfile.TemporaryDirectory() as td:
            sb = h.WorkspaceSandbox(Path(td), echo=quiet)
            res = sb.write_file("broken.py", "def bad(:\n    pass\n")
            self.assertTrue(res["ok"])
            self.assertFalse(res["syntax"]["ok"])
            self.assertIn("SyntaxError", res["syntax"]["error"])


class TestVsCodeIntegration(unittest.TestCase):
    def test_init_vscode_generates_tasks_and_respects_force(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            tasks_path = init_vscode_workspace(ws, REPO, force=False)
            self.assertTrue(tasks_path.is_file())
            data = json.loads(tasks_path.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], "2.0.0")
            labels = [t["label"] for t in data["tasks"]]
            self.assertTrue(any("Check CDP" in lb for lb in labels))
            self.assertTrue(any("PowerShell" in lb for lb in labels))
            self.assertTrue(any("Statystyki" in lb for lb in labels))

            with self.assertRaises(FileExistsError):
                init_vscode_workspace(ws, REPO, force=False)
            init_vscode_workspace(ws, REPO, force=True)

        # CLI --init-vscode
        with tempfile.TemporaryDirectory() as td, mock.patch("sys.stdout"):
            code = h.main([td, "--init-vscode"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(td) / ".vscode" / "tasks.json").is_file())

    def test_build_vscode_tasks_has_inputs(self):
        cfg = build_vscode_tasks_config(REPO)
        ids = {i["id"] for i in cfg["inputs"]}
        self.assertEqual(ids, {"harnessProfile", "harnessCmdPolicy"})


if __name__ == "__main__":
    unittest.main()
