"""Testy funkcji v0.8.0: outline_file, .harness.json, AuditLogger, --save-profile, --validate-profiles, ps-bugfix."""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402
from harness.languages import outline_file_symbols  # noqa: E402
from harness.management import init_project_config, load_project_config, save_profile_to_file  # noqa: E402
from harness.security import AuditLogger  # noqa: E402


def quiet(*_a, **_kw) -> None:
    pass


def act(tool: str, **args) -> tuple[str, list[str]]:
    return "", [json.dumps({"tool": tool, "args": args})]


class TestOutlineFile(unittest.TestCase):
    def test_outline_python_csharp_powershell_js_html(self):
        py_src = "class Calc:\n    def add(self, a, b):\n        return a + b\n\nasync def fetch(url):\n    pass\n"
        py_out = outline_file_symbols(Path("calc.py"), py_src)
        self.assertTrue(any("class Calc" in x for x in py_out))
        self.assertTrue(any("def add(self, a, b)" in x for x in py_out))
        self.assertTrue(any("async def fetch(url)" in x for x in py_out))

        cs_src = (
            "namespace Demo.Core;\n"
            "public class OrderService\n{\n"
            "    public decimal ComputeTotal(int qty)\n    {\n        if (qty > 0) return qty;\n        return 0;\n    }\n"
            "}\n"
        )
        cs_out = outline_file_symbols(Path("OrderService.cs"), cs_src)
        self.assertTrue(any("namespace Demo.Core" in x for x in cs_out))
        self.assertTrue(any("class OrderService" in x for x in cs_out))
        self.assertTrue(any("ComputeTotal" in x for x in cs_out))
        self.assertFalse(any("if(" in x for x in cs_out))

        ps_src = "function Get-Health { 'ok' }\nDescribe 'Health' {\n    It 'returns ok' { 1 }\n}\n"
        ps_out = outline_file_symbols(Path("Health.Tests.ps1"), ps_src)
        self.assertTrue(any("function Get-Health" in x for x in ps_out))
        self.assertTrue(any("Describe 'Health'" in x for x in ps_out))

        js_src = "export class Api {}\nexport async function loadData() {}\nconst render = (x) => x;\n"
        js_out = outline_file_symbols(Path("app.js"), js_src)
        self.assertTrue(any("class Api" in x for x in js_out))
        self.assertTrue(any("function loadData" in x for x in js_out))
        self.assertTrue(any("const render" in x for x in js_out))

        html_src = '<html><head><title>App</title></head><body><main id="root"><h1>Hi</h1></main><script src="app.js"></script></body></html>'
        html_out = outline_file_symbols(Path("index.html"), html_src)
        self.assertTrue(any("<main #root>" in x for x in html_out))
        self.assertTrue(any("<script src=app.js>" in x for x in html_out))

    def test_sandbox_outline_file_tool(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mod.py").write_text("def hello(name):\n    return name\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, echo=quiet)
            res = sb.dispatch("outline_file", {"path": "mod.py"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["total_lines"], 2)
            self.assertTrue(any("def hello(name)" in s for s in res["symbols"]))


class TestProjectConfigAndWriteProtection(unittest.TestCase):
    def test_init_load_and_precedence_of_harness_json(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            ws = base / "ps_proj"
            ws.mkdir()
            (ws / "run.ps1").write_text("Write-Output 1\n", encoding="utf-8")
            (ws / "custom_cache").mkdir()
            (ws / "custom_cache" / "junk.txt").write_text("x", encoding="utf-8")

            cfg_path = init_project_config(ws, h.IGNORED_DIRS, profile="gemini")
            self.assertTrue(cfg_path.is_file())
            loaded = load_project_config(ws)
            self.assertEqual(loaded["profile"], "gemini")
            self.assertEqual(loaded["lang"], "powershell")
            self.assertTrue(loaded["allow_pwsh"])

            # Dopisz niestandardowe ignored_dirs i delay
            loaded["ignored_dirs"] = ["custom_cache"]
            loaded["min_turn_delay_seconds"] = 3.0
            loaded["cmd_policy"] = "strict"
            cfg_path.write_text(json.dumps(loaded), encoding="utf-8")

            # CLI --show-config wczytuje .harness.json, ale jawna flaga CLI wygrywa
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(ws), "--show-config", "--state-dir", str(base / "state")])
            self.assertEqual(code, 0)
            eff = json.loads(buf.getvalue())
            self.assertEqual(eff["chat"]["name"], "gemini")
            self.assertEqual(eff["chat"]["min_turn_delay_seconds"], 3.0)
            self.assertEqual(eff["sandbox"]["cmd_policy"], "strict")
            self.assertTrue(eff["sandbox"]["allow_pwsh"])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                code2 = h.main([str(ws), "--profile", "deepseek", "--min-delay", "0.2",
                                "--show-config", "--state-dir", str(base / "state")])
            self.assertEqual(code2, 0)
            eff2 = json.loads(buf2.getvalue())
            self.assertEqual(eff2["chat"]["name"], "deepseek")
            self.assertEqual(eff2["chat"]["min_turn_delay_seconds"], 0.2)

            # Agent NIE MOŻE nadpisać ani usunąć .harness.json!
            sb = h.WorkspaceSandbox(ws, extra_ignored_dirs=["custom_cache"], echo=quiet)
            self.assertFalse(sb.dispatch("write_file", {"path": ".harness.json", "content": "{}"})["ok"])
            self.assertFalse(sb.dispatch("replace_in_file", {"path": ".harness.json", "old_str": "strict", "new_str": "default"})["ok"])
            self.assertFalse(sb.dispatch("delete_file", {"path": ".harness.json"})["ok"])
            # custom_cache jest ignorowane przez list_files
            self.assertFalse(any("custom_cache" in f for f in sb.list_files(".")["files"]))


class TestAuditAndProfileManagement(unittest.TestCase):
    def test_audit_logger_records_mutations_and_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
            state = base / "state"
            audit = AuditLogger(state / "audit.jsonl")

            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, audit_logger=audit, echo=quiet)
            sb.write_file("a.py", "x = 1\n")
            sb.run_command("cd ..")
            sb.dispatch("read_file", {"path": ".env"})

            all_entries = audit.load(limit=20)
            self.assertEqual(len(all_entries), 3)
            rejected_only = audit.load(limit=20, only_rejected=True)
            self.assertEqual(len(rejected_only), 2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--audit", "10", "--audit-rejected", "--state-dir", str(state)])
            self.assertEqual(code, 0)
            self.assertIn("run_command_blocked", buf.getvalue())
            self.assertIn("sensitive_file_blocked", buf.getvalue())

    def test_save_profile_and_validate_profiles(self):
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "profiles.json"
            pfile.write_text(json.dumps({"qwen": {"url": "", "stability_seconds": 4.0}}), encoding="utf-8")

            save_profile_to_file(
                pfile, "qwen",
                {"url": "https://qwen.local/chat", "assistant_msg_selector": ".qwen-md", "input_selector": "textarea"},
            )
            self.assertTrue((Path(td) / "profiles.json.bak").is_file())
            saved = json.loads(pfile.read_text(encoding="utf-8"))
            self.assertEqual(saved["qwen"]["url"], "https://qwen.local/chat")
            self.assertEqual(saved["qwen"]["stability_seconds"], 4.0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--validate-profiles", "--profiles-file", str(pfile)])
            self.assertEqual(code, 0)
            self.assertIn("[OK]   qwen", buf.getvalue())

    def test_smoke_live_ps_bugfix_scenario(self):
        from harness.languages import find_working_powershell

        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak działającego PowerShell w PATH")
        import smoke_live

        replies = [
            act("run_command", command=f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"),
            act("read_file", path="math.psm1"),
            act("replace_in_file", path="math.psm1", old_str="return $Number + $Number", new_str="return $Number * $Number"),
            act("run_command", command=f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"),
            act("done", summary="Naprawiono Get-Square w math.psm1"),
        ]

        class PsMockDriver:
            def __init__(self, *_a, **_kw):
                self.replies = list(replies)
                self.cfg = h.WebChatConfig(url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")

            def start(self, **_kw):
                pass

            def close(self):
                pass

            def send_and_receive(self, _prompt: str):
                return self.replies.pop(0)

        cfg = h.config_from_profile("deepseek", h.load_profiles(None))
        with tempfile.TemporaryDirectory() as td:
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="ps-bugfix",
                wait_for_user=False,
                log_file=Path(td) / "ps.log",
                driver_factory=PsMockDriver,
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)


class TestV090HardeningMultiReplaceAndCsv(unittest.TestCase):
    def test_windows_reserved_device_names_and_trailing_dot_space_bypasses(self):
        from harness.security import is_sensitive_path, is_windows_reserved_name, is_write_protected_path

        for name in ["CON", "nul", "PRN.txt", "sub/AUX.log", "COM1", "LPT9.cs"]:
            with self.subTest(name=name):
                self.assertIsNotNone(is_windows_reserved_name(name))
        self.assertIsNone(is_windows_reserved_name("console.py"))
        self.assertIsNone(is_windows_reserved_name("nullable.cs"))

        # Próby ominięcia ochrony przez końcową spację / kropkę (NTFS!)
        for tricky in [".env ", ".env.", "secrets.json.", "server.key "]:
            with self.subTest(tricky=tricky):
                self.assertIsNotNone(is_sensitive_path(tricky))
        for tricky_cfg in [".harness.json.", ".harness.json "]:
            with self.subTest(tricky_cfg=tricky_cfg):
                self.assertIsNotNone(is_write_protected_path(tricky_cfg))

        if h.IS_WINDOWS:
            with tempfile.TemporaryDirectory() as td:
                sb = h.WorkspaceSandbox(Path(td), echo=quiet)
                with self.assertRaises(PermissionError):
                    sb.safe_path("NUL")
                with self.assertRaises(PermissionError):
                    sb.safe_path("sub/CON.txt")

    def test_extract_action_ignores_think_tags(self):
        raw = (
            '<think>Najpierw rozważałem {"tool": "delete_file", "args": {"path": "calc.py"}} '
            'ale lepiej tylko przeczytać.</think>\n'
            '{"tool": "read_file", "args": {"path": "calc.py"}}'
        )
        action = h.extract_action(raw, [])
        self.assertEqual(action["tool"], "read_file")

        # Także gdy surowy blok zawiera fragment kończący się </think>
        blk = 'myślę {"tool": "delete_file", "args": {"path": "x"}}\n</think>\n{"tool": "list_files", "args": {}}'
        self.assertEqual(h.extract_action("", [blk])["tool"], "list_files")

    def test_multi_replace_in_file_atomic_and_preserves_bom(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            cs = root / "Service.cs"
            cs.write_bytes(b"\xef\xbb\xbfpublic class Svc {\r\n    int a = 1;\r\n    int b = 2;\r\n}\r\n")
            sb = h.WorkspaceSandbox(root, backup_dir=base / "bak", echo=quiet)

            # Atomowość: druga edycja błędna -> plik pozostaje nietknięty
            fail_res = sb.multi_replace_in_file("Service.cs", [
                {"old_str": "int a = 1;", "new_str": "int a = 10;"},
                {"old_str": "nie istnieje", "new_str": "x"},
            ])
            self.assertFalse(fail_res["ok"])
            self.assertIn(b"int a = 1;", cs.read_bytes())

            # Poprawne 2 edycje w jednej turze z zachowaniem BOM + CRLF i walidacją składni
            ok_res = sb.multi_replace_in_file("Service.cs", [
                {"old_str": "int a = 1;", "new_str": "int a = 10;"},
                {"old_str": "int b = 2;", "new_str": "int b = 20;"},
            ])
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["applied"], 2)
            self.assertTrue(ok_res["syntax"]["ok"])
            raw_after = cs.read_bytes()
            self.assertTrue(raw_after.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"int a = 10;\r\n    int b = 20;\r\n", raw_after)

    def test_stats_csv_export_cli(self):
        from harness.stats import StatsStore, TaskMetrics

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state = base / "state"
            st = StatsStore(state / "stats.jsonl")
            m = TaskMetrics(session_id="s1", profile="qwen", workspace="C:\\proj", languages=["csharp", "powershell"])
            m.turns = 4
            m.finish("done")
            st.record(m)

            csv_out = base / "report.csv"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--stats-export", str(csv_out), "--state-dir", str(state)])
            self.assertEqual(code, 0)
            self.assertTrue(csv_out.is_file())
            txt = csv_out.read_text(encoding="utf-8-sig")
            self.assertIn("profile", txt)
            self.assertIn("qwen", txt)
            self.assertIn("csharp,powershell", txt)


if __name__ == "__main__":
    unittest.main()
