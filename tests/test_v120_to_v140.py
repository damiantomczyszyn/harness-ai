"""Testy funkcji v1.2.0+: repo_map, read_file(around_line), HTML dashboard, doctor, error parser, dry-run, budgets."""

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
from harness.security import AuditLogger  # noqa: E402
from harness.stats import StatsStore, TaskMetrics  # noqa: E402


def quiet(*_a, **_kw) -> None:
    pass


class TestV120RepoMapAroundLineAndHtmlDashboard(unittest.TestCase):
    def test_repo_map_covers_polyglot_workspace_and_skips_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("class Engine:\n    def run(self):\n        return 1\n", encoding="utf-8")
            (root / "src" / "Calc.cs").write_text("namespace Demo;\npublic class Calc { public int Add(int a, int b) => a + b; }\n", encoding="utf-8")
            (root / "src" / "util.ps1").write_text("function Get-Version { '1.0' }\n", encoding="utf-8")
            (root / "src" / "ui.js").write_text("export function render() {}\n", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "skip.js").write_text("function ignored() {}\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, echo=quiet)
            res = sb.dispatch("repo_map", {"path": ".", "max_files": 20})
            self.assertTrue(res["ok"])
            self.assertEqual(res["files_mapped"], 4)
            m = res["map"]
            self.assertIn("class Engine", m)
            self.assertIn("class Calc", m)
            self.assertIn("function Get-Version", m)
            self.assertIn("function render", m)
            self.assertNotIn("node_modules", m)

    def test_read_file_around_line(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "big.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 201)), encoding="utf-8")
            sb = h.WorkspaceSandbox(root, echo=quiet)
            res = sb.read_file("big.py", around_line=100, context=5)
            self.assertTrue(res["ok"])
            self.assertEqual(res["shown"], "95-105")
            self.assertIn(" 100 | line_100 = 100", res["content"])
            self.assertNotIn("line_90", res["content"])

    def test_stats_html_dashboard_and_xss_escaping(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state = base / "state"
            st = StatsStore(state / "stats.jsonl")
            m = TaskMetrics(session_id="s1", profile="qwen", workspace="<img onerror=alert(1)>", languages=["csharp"])
            m.turns = 6
            m.est_tokens_sent = 1500
            m.finish("done")
            st.record(m)
            AuditLogger(state / "audit.jsonl").record("run_command_blocked", command="cd ..", reason="..", rejected=True)

            out_html = base / "dashboard.html"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--stats-html", str(out_html), "--state-dir", str(state)])
            self.assertEqual(code, 0)
            self.assertTrue(out_html.is_file())
            doc = out_html.read_text(encoding="utf-8")
            self.assertIn("harness-ai — Dashboard statystyk", doc)
            self.assertIn("qwen", doc)
            self.assertIn("run_command_blocked", doc)
            # Brak surowego XSS z nazwy workspace
            self.assertNotIn("<img onerror=alert(1)>", doc)
            self.assertIn("&lt;img onerror=alert(1)&gt;", doc)


class TestV130ErrorParserAndDoctor(unittest.TestCase):
    def test_extract_error_locations_python_csharp_ps_js_and_ignores_outside(self):
        from harness.diagnostics import extract_error_locations

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            outside = base / "outside.py"
            outside.write_text("x = 1\n", encoding="utf-8")
            (root / "src").mkdir()
            py_f = root / "src" / "calc.py"
            cs_f = root / "src" / "Order.cs"
            ps_f = root / "deploy.ps1"
            js_f = root / "app.js"
            for f in (py_f, cs_f, ps_f, js_f):
                f.write_text("line\n" * 50, encoding="utf-8")

            log = (
                f'File "{outside}", line 99, in external\n'
                f'File "{py_f}", line 14, in div\n'
                f'{cs_f}(42,15): error CS1002: ; expected\n'
                f'At {ps_f}:12 char:5\n'
                f'    at run (file:///{js_f.as_posix()}:18:5)\n'
            )
            locs = extract_error_locations(log, root)
            pairs = {(item["path"], item["line"]) for item in locs}
            self.assertIn(("src/calc.py", 14), pairs)
            self.assertIn(("src/Order.cs", 42), pairs)
            self.assertIn(("deploy.ps1", 12), pairs)
            self.assertIn(("app.js", 18), pairs)
            # Ścieżka spoza workspace nie wycieka!
            self.assertFalse(any("outside" in item["path"] for item in locs))

    def test_run_command_attaches_error_locations_on_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "fail_mod.py").write_text("def boom():\n    return 1 / 0\nboom()\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=quiet)
            res = sb.run_command("python fail_mod.py")
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("error_locations", res)
            self.assertTrue(any(loc["path"] == "fail_mod.py" and loc["line"] == 2 for loc in res["error_locations"]))

    def test_doctor_cli_runs_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            (ws / "app.py").write_text("print(1)\n", encoding="utf-8")
            state = Path(td) / "state"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main([str(ws), "--doctor", "--cdp", "http://127.0.0.1:9", "--state-dir", str(state)])
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertIn("HARNESS-AI DOCTOR", out)
            self.assertIn("Playwright:", out)
            self.assertIn("Workspace", out)
            self.assertIn("python", out)


class TestV140DryRunBudgetsLogExportAndCSharpSmoke(unittest.TestCase):
    def test_dry_run_mode_never_mutates_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = root / "app.py"
            f.write_text("x = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, dry_run=True, echo=quiet)

            r1 = sb.replace_in_file("app.py", "x = 1", "x = 2")
            self.assertTrue(r1["ok"] and r1["dry_run"])
            self.assertTrue(r1["syntax"]["ok"])
            self.assertEqual(f.read_text(encoding="utf-8"), "x = 1\n")

            r2 = sb.multi_replace_in_file("app.py", [{"old_str": "x = 1", "new_str": "x = 3"}])
            self.assertTrue(r2["ok"] and r2["dry_run"])
            self.assertEqual(f.read_text(encoding="utf-8"), "x = 1\n")

            r3 = sb.write_file("brand_new.py", "def f():\n    return 1\n")
            self.assertTrue(r3["ok"] and r3["dry_run"])
            self.assertFalse((root / "brand_new.py").exists())

            r4 = sb.delete_file("app.py")
            self.assertTrue(r4["ok"] and r4["dry_run"])
            self.assertTrue(f.exists())

    def test_task_token_budget_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "proj"
            root.mkdir()
            sb = h.WorkspaceSandbox(root, echo=quiet)
            logger = h.RunLogger(base / "r.log")

            class EndlessDriver:
                cfg = h.WebChatConfig(url="https://a.local", assistant_msg_selector=".m")

                def send_and_receive(self, _prompt: str):
                    return "", ['{"tool": "list_files", "args": {"path": "."}}']

            m = TaskMetrics(session_id="b1", profile="qwen", workspace=str(root))
            status = h.run_agent_task(
                EndlessDriver(), sb, "zadanie", False, 20, logger,
                echo=quiet, metrics=m, max_tokens=50,
            )
            self.assertEqual(status, "budget")
            self.assertEqual(m.status, "budget")
            self.assertEqual(m.turns, 1)

    def test_export_log_to_markdown_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state = base / "state"
            log_file = state / "logs" / "sample.log"
            logger = h.RunLogger(log_file)
            tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1L2"
            logger.log("TASK", "Napraw błędy")
            logger.log("STEP 1 REPLY", f"Użyto tokenu {tok}")

            out_md = base / "transcript.md"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = h.main(["--export-log", "--export-out", str(out_md), "--state-dir", str(state)])
            self.assertEqual(code, 0)
            self.assertTrue(out_md.is_file())
            md = out_md.read_text(encoding="utf-8")
            self.assertIn("# Raport sesji harness-ai", md)
            self.assertIn("## TASK", md)
            self.assertNotIn(tok, md)
            self.assertIn("[REDACTED:GITHUB_TOKEN]", md)

    def test_smoke_live_csharp_prepare_and_verify_structure(self):
        import smoke_live

        with tempfile.TemporaryDirectory() as td:
            proj, snaps = smoke_live.prepare_workspace(REPO / "sandbox", Path(td), "csharp-bugfix")
            self.assertTrue((proj / "CalcApp.csproj").is_file())
            self.assertTrue((proj / "Program.cs").is_file())
            self.assertIn("return a * b;", snaps["Program.cs"])
            self.assertIn("TargetFramework", snaps["CalcApp.csproj"])


if __name__ == "__main__":
    unittest.main()
