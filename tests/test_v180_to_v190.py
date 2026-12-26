"""Testy funkcji v1.8.0+: read_files (odczyt partii plików), test_command/build_command w .harness.json, /verify."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402
from harness.management import handle_slash_command, init_project_config  # noqa: E402
from harness.security import AuditLogger  # noqa: E402
from harness.stats import StatsStore  # noqa: E402


class TestV180BatchReadFilesAndProjectTestCmd(unittest.TestCase):
    def test_read_files_reads_batch_blocks_traversal_and_secrets_and_redacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "a.cs").write_text("public class A {}\n", encoding="utf-8")
            (root / "b.ps1").write_text("$token = 'sk-proj-1234567890abcdefghijklmnop'\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (root / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
            audit = AuditLogger(Path(td) / "audit.jsonl")

            sb = h.WorkspaceSandbox(root, audit_logger=audit, echo=lambda *_a, **_k: None)
            res = sb.dispatch("read_files", {
                "paths": ["a.cs", "b.ps1", ".env", "../outside.txt", "bin.dat", "missing.txt", "extra7.txt"],
                "max_lines_per_file": 50,
            })
            self.assertTrue(res["ok"])
            self.assertIn("warning", res)  # >6 plików przycięte do 6
            self.assertEqual(len(res["files"]), 6)
            by_path = {item["path"]: item for item in res["files"]}

            self.assertTrue(by_path["a.cs"]["ok"])
            self.assertIn("public class A", by_path["a.cs"]["content"])

            self.assertTrue(by_path["b.ps1"]["ok"])
            self.assertNotIn("sk-proj-1234567890", by_path["b.ps1"]["content"])
            self.assertIn("[REDACTED", by_path["b.ps1"]["content"])
            self.assertGreaterEqual(res.get("secrets_redacted", 0), 1)

            self.assertFalse(by_path[".env"]["ok"])
            self.assertFalse(by_path["../outside.txt"]["ok"])
            self.assertFalse(by_path["bin.dat"]["ok"])
            self.assertFalse(by_path["missing.txt"]["ok"])

            # Próba odczytu .env i ../outside.txt musi trafić do audit.jsonl jako rejected
            rejected = audit.load(only_rejected=True)
            self.assertGreaterEqual(len(rejected), 2)

    def test_project_config_test_and_build_commands_in_prompt_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "csapp"
            root.mkdir()
            (root / "MyApp.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>", encoding="utf-8")
            (root / "Program.cs").write_text("class P {}\n", encoding="utf-8")

            cfg_file = init_project_config(root, h.IGNORED_DIRS, profile="deepseek")
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(data["build_command"], "dotnet build --nologo")
            self.assertEqual(data["test_command"], "dotnet test --nologo")

            # Sprawdź wstrzyknięcie do promptu systemowego
            sb = h.WorkspaceSandbox(root, test_command=data["test_command"], build_command=data["build_command"])
            prompt = h.build_system_prompt(sb, style="standard")
            self.assertIn("dotnet test --nologo", prompt)
            self.assertIn("dotnet build --nologo", prompt)
            self.assertIn("read_files", prompt)

            # Sprawdź nadpisanie z CLI --test-cmd nad .harness.json
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(root), "--test-cmd", "dotnet test --filter Unit", "--show-config", "--state-dir", td])
            self.assertEqual(code, 0)
            eff = json.loads(buf.getvalue())
            self.assertEqual(eff["sandbox"]["test_command"], "dotnet test --filter Unit")
            self.assertEqual(eff["sandbox"]["build_command"], "dotnet build --nologo")

    def test_slash_verify_runs_configured_test_cmd_and_blocks_unsafe_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_one(self): self.assertEqual(1+1, 2)\n",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(
                root,
                auto_approve_cmd=True,
                python=sys.executable,
                test_command="python -m unittest discover -v",
                echo=lambda *_a, **_k: None,
            )
            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            stats_store = StatsStore(Path(td) / "stats.jsonl")

            class DummyDriver:
                def current_url(self):
                    return "https://chat.deepseek.com"

            lines: list[str] = []
            res1 = handle_slash_command(
                "/verify", cfg, DummyDriver(), sb, stats_store, [],
                reset_context_cb=lambda: None, echo=lines.append,
            )
            self.assertEqual(res1, "handled")
            self.assertTrue(any("[VERIFY OK]" in ln for ln in lines), lines)

            # /verify musi także egzekwować validate_command (blokuje && i ..)
            lines.clear()
            res2 = handle_slash_command(
                "/verify python -c 1 && dir ..", cfg, DummyDriver(), sb, stats_store, [],
                reset_context_cb=lambda: None, echo=lines.append,
            )
            self.assertEqual(res2, "handled")
            self.assertTrue(any("[VERIFY FAIL]" in ln for ln in lines), lines)


class TestV190SecurityHardening(unittest.TestCase):
    def test_windows_ads_paths_blocked_in_safe_path_and_sensitive_check(self):
        from harness.security import is_sensitive_path
        self.assertIsNotNone(is_sensitive_path(".env::$DATA"))
        self.assertIsNotNone(is_sensitive_path("certs/app.pfx:stream"))
        if h.IS_WINDOWS:
            with tempfile.TemporaryDirectory() as td:
                sb = h.WorkspaceSandbox(Path(td))
                for bad in ("app.py:hidden", ".env::$DATA", "sub/file.txt:zone.identifier"):
                    with self.subTest(bad=bad):
                        with self.assertRaises(PermissionError):
                            sb.safe_path(bad)

    def test_new_secret_redaction_patterns_powershell_azure_nuget(self):
        from harness.security import redact_secrets
        sample = (
            'DefaultEndpointsProtocol=https;AccountName=demo;AccountKey=AbCdEfGhIjKlMnOpQrStUvWxYz0123456789==;\n'
            '$sec = ConvertTo-SecureString -String "SuperSecretPass99!" -AsPlainText -Force\n'
            '<add key="ClearTextPassword" value="NuGetFeedSecret123" />\n'
        )
        redacted, count = redact_secrets(sample)
        self.assertEqual(count, 3)
        self.assertNotIn("AbCdEfGhIjKlMnOpQrSt", redacted)
        self.assertNotIn("SuperSecretPass99!", redacted)
        self.assertNotIn("NuGetFeedSecret123", redacted)
        self.assertIn("[REDACTED:AZURE_KEY]", redacted)
        self.assertIn("[REDACTED:PS_SECRET]", redacted)
        self.assertIn("[REDACTED:NUGET_PWD]", redacted)

    def test_strict_policy_blocks_publish_global_and_pip_install_but_allows_dev_cmds(self):
        with tempfile.TemporaryDirectory() as td:
            sb = h.WorkspaceSandbox(Path(td), cmd_policy="strict")
            for allowed in [
                "dotnet build --nologo",
                "dotnet test --nologo",
                "dotnet run --nologo",
                "npm test",
                "npm run build",
                "pip list",
                "python -m pip show playwright",
            ]:
                with self.subTest(allowed=allowed):
                    sb.validate_command(allowed)

            for blocked in [
                "dotnet nuget push pkg.nupkg",
                "dotnet tool install -g dotnetsay",
                "npm publish",
                "npm install -g typescript",
                "pnpm publish",
                "pip install requests",
                "python -m pip install evilpkg",
            ]:
                with self.subTest(blocked=blocked):
                    with self.assertRaises(PermissionError):
                        sb.validate_command(blocked)

    def test_select_page_prefers_path_prefix_on_shared_intranet_host(self):
        from unittest import mock
        p_jira = mock.MagicMock(url="https://intranet.local/jira/issue/1")
        p_qwen = mock.MagicMock(url="https://intranet.local/qwen/chat/99")
        page, kind = h.select_page([p_jira, p_qwen], "https://intranet.local/qwen")
        self.assertIs(page, p_qwen)
        self.assertEqual(kind, "prefix")

    def test_missing_workspace_fails_before_launching_browser(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(h, "launch_cdp_browser") as launcher, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            missing = Path(td) / "nieistniejacy_projekt"
            code = h.main([str(missing), "--launch-browser", "--state-dir", td])
        self.assertEqual(code, 2)
        self.assertIn("Katalog projektu nie istnieje", err.getvalue())
        launcher.assert_not_called()

    def test_harness_ps1_single_extra_flag_is_not_split_into_chars(self):
        import os
        import subprocess
        from harness.languages import find_working_powershell

        if os.name != "nt":
            self.skipTest("Test PowerShell 5.1 uruchamiany tylko na Windows")
        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak PowerShell")
        ps1 = REPO / "harness.ps1"
        # Dokładny przypadek regresji: 2 argumenty pozycyjne + DOKŁADNIE 1 dodatkowa flaga (--help)
        proc = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), "smoke", "csharp-bugfix", "deepseek", "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--launch-browser", proc.stdout)
        self.assertIn("--prompt-style", proc.stdout)
        self.assertNotIn("unrecognized arguments", proc.stderr)


if __name__ == "__main__":
    unittest.main()
