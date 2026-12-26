"""Testy statystyk (TaskMetrics, StatsStore), zarządzania harnesem (CLI) i komend /slash."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402
from harness.management import (  # noqa: E402
    clean_old_logs,
    handle_slash_command,
    list_log_files,
    rollback_backup_session,
    tail_latest_log,
)
from harness.stats import StatsStore, TaskMetrics  # noqa: E402


def quiet(*_a, **_kw) -> None:
    pass


def act(tool: str, **args) -> tuple[str, list[str]]:
    return "", [json.dumps({"tool": tool, "args": args})]


class FakeDriver:
    def __init__(self, replies, cfg=None) -> None:
        self.replies = list(replies)
        self.cfg = cfg or h.WebChatConfig(url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        self.prompts: list[str] = []
        self.last_delay_waited = 0.5
        self.last_retries = 0
        self.last_payload_trimmed = False
        self.pacer = h.TurnPacer()

    def current_url(self) -> str:
        return "https://chat.deepseek.com/a/chat/s/demo"

    def send_and_receive(self, prompt: str):
        self.prompts.append(prompt)
        return self.replies.pop(0)


class TestStatsEngine(unittest.TestCase):
    def test_metrics_recorded_across_agent_loop_and_aggregated(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=quiet)
            logger = h.RunLogger(base / "logs" / "r.log")
            drv = FakeDriver([
                ("brak jsona", []),
                act("write_file", path="broken.py", content="def bad(:\n    pass\n"),
                act("run_command", command="cd .."),
                act("run_command", command="python app.py"),
                act("done", summary="Koniec"),
            ])
            m = TaskMetrics(session_id="s1", profile="qwen", workspace=str(root), languages=["python"])
            status = h.run_agent_task(drv, sb, "zadanie", True, 10, logger, echo=quiet, metrics=m)
            self.assertEqual(status, "done")
            self.assertEqual(m.turns, 5)
            self.assertEqual(m.protocol_errors, 1)
            self.assertEqual(m.syntax_warnings, 1)
            self.assertEqual(m.commands_rejected, 1)
            self.assertEqual(m.commands_passed, 1)
            self.assertEqual(m.files_modified, ["broken.py"])
            self.assertGreater(m.prompt_chars_sent, 100)
            self.assertIn("STATYSTYKI ZADANIA", m.format_summary())

            store = StatsStore(base / "stats.jsonl")
            store.record(m)

            # Drugi rekord z innego profilu + uszkodzona linia w JSONL
            m2 = TaskMetrics(session_id="s2", profile="gemini", workspace=str(root), languages=["csharp"])
            m2.turns = 3
            m2.prompt_chars_sent = 800
            m2.est_tokens_sent = 200
            m2.finish("aborted")
            store.record(m2)
            with store.path.open("a", encoding="utf-8") as fh:
                fh.write("{corrupted json line\n")

            all_recs = store.load()
            self.assertEqual(len(all_recs), 2)
            self.assertEqual(len(store.load(profile="qwen")), 1)
            agg = StatsStore.aggregate(all_recs)
            self.assertEqual(agg["total_tasks"], 2)
            self.assertEqual(agg["done_tasks"], 1)
            self.assertEqual(agg["success_rate_pct"], 50.0)
            self.assertEqual(set(agg["by_profile"]), {"qwen", "gemini"})
            report = StatsStore.format_report(agg, recent=all_recs)
            self.assertIn("Porównanie profili", report)
            self.assertIn("qwen", report)
            self.assertIn("gemini", report)

            self.assertTrue(store.reset())
            self.assertEqual(store.load(), [])


class TestManagementCLIAndSlashCommands(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.state = self.base / "state"
        self.root = self.base / "proj"
        self.root.mkdir()
        (self.root / "calc.py").write_text("x = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = h.main(argv + ["--state-dir", str(self.state)])
        return code, buf.getvalue()

    def test_management_cli_flags(self):
        # 1. --show-config
        code, out = self._run_cli([str(self.root), "--profile", "deepseek", "--min-delay", "1.5", "--show-config"])
        self.assertEqual(code, 0)
        cfg_json = json.loads(out)
        self.assertEqual(cfg_json["chat"]["min_turn_delay_seconds"], 1.5)
        self.assertEqual(cfg_json["sandbox"]["cmd_policy"], "default")

        # 2. --threads, --unbind, --unbind-all
        ts = h.ThreadStore(self.state / "threads.json")
        ts.set("deepseek", self.root, "https://chat.deepseek.com/a/chat/s/111")
        ts.set("gemini", self.root, "https://gemini.google.com/app/222")
        code, out = self._run_cli(["--threads"])
        self.assertEqual(code, 0)
        self.assertIn("111", out)
        self.assertIn("222", out)

        code, _ = self._run_cli([str(self.root), "--profile", "deepseek", "--unbind"])
        self.assertEqual(code, 0)
        self.assertIsNone(ts.get("deepseek", self.root))
        self.assertIsNotNone(ts.get("gemini", self.root))

        code, _ = self._run_cli(["--unbind-all"])
        self.assertEqual(code, 0)
        self.assertEqual(ts.list_all(), [])

        # 3. --list-logs, --tail-log, --clean-logs
        logs_dir = self.state / "logs"
        logs_dir.mkdir(parents=True)
        old_log = logs_dir / "old.log"
        new_log = logs_dir / "new.log"
        old_log.write_text("old\n", encoding="utf-8")
        new_log.write_text("line1\nline2\nline3\n", encoding="utf-8")
        old_mtime = time.time() - 30 * 86400
        os.utime(old_log, (old_mtime, old_mtime))

        self.assertEqual(len(list_log_files(logs_dir)), 2)
        p, tail = tail_latest_log(logs_dir, lines=2)
        self.assertEqual(p.name, "new.log")
        self.assertEqual(tail, "line2\nline3")

        code, out = self._run_cli(["--list-logs"])
        self.assertEqual(code, 0)
        self.assertIn("new.log", out)
        code, out = self._run_cli(["--tail-log", "2"])
        self.assertEqual(code, 0)
        self.assertIn("line3", out)
        code, out = self._run_cli(["--clean-logs", "14"])
        self.assertEqual(code, 0)
        self.assertFalse(old_log.exists())
        self.assertTrue(new_log.exists())
        self.assertEqual(clean_old_logs(logs_dir, 14), 0)

        # 4. --list-backups i --rollback
        bdir = self.state / "backups" / "sess_test"
        sb = h.WorkspaceSandbox(self.root, backup_dir=bdir, echo=quiet)
        sb.replace_in_file("calc.py", "x = 1", "x = 999")
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), "x = 999\n")

        code, out = self._run_cli(["--list-backups"])
        self.assertEqual(code, 0)
        self.assertIn("sess_test", out)

        code, out = self._run_cli(["--rollback", "sess_test"])
        self.assertEqual(code, 0)
        self.assertIn("Przywrócono calc.py", out)
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), "x = 1\n")
        self.assertEqual(rollback_backup_session(self.state / "backups", "sess_test"), [])

        # 5. --stats / --stats-json / --reset-stats
        st = StatsStore(self.state / "stats.jsonl")
        m = TaskMetrics(session_id="s1", profile="deepseek", workspace=str(self.root), languages=["python"])
        m.finish("done")
        st.record(m)

        code, out = self._run_cli(["--stats", "--stats-json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["total_tasks"], 1)

        code, _ = self._run_cli(["--reset-stats"])
        self.assertEqual(code, 0)
        self.assertEqual(st.load(), [])

    def test_read_task_returns_slash_commands_immediately(self):
        lines = iter(["/delay 2.5 0.5", "powinno zostać nieprzeczytane"])
        got = h.read_task(input_func=lambda _p="": next(lines), echo=quiet)
        self.assertEqual(got, "/delay 2.5 0.5")
        self.assertEqual(next(lines), "powinno zostać nieprzeczytane")

    def test_interactive_slash_commands_mutate_live_session(self):
        cfg = h.WebChatConfig(url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        drv = FakeDriver([], cfg=cfg)
        bdir = self.state / "backups" / "live"
        sb = h.WorkspaceSandbox(self.root, backup_dir=bdir, echo=quiet)
        sb.replace_in_file("calc.py", "x = 1", "x = 77")
        store = StatsStore(self.state / "stats.jsonl")
        reset_called = {"flag": False}
        logs: list[str] = []

        def run(cmd: str) -> str:
            return handle_slash_command(
                cmd, cfg, drv, sb, store, [],
                reset_context_cb=lambda: reset_called.update(flag=True),
                echo=lambda *a: logs.append(" ".join(map(str, a))),
            )

        self.assertEqual(run("/help"), "handled")
        self.assertEqual(run("/delay 3.5 1.2"), "handled")
        self.assertEqual(cfg.min_turn_delay_seconds, 3.5)
        self.assertEqual(cfg.turn_delay_jitter_seconds, 1.2)
        self.assertEqual(drv.pacer.min_delay_seconds, 3.5)

        self.assertEqual(run("/payload 9000"), "handled")
        self.assertEqual(cfg.max_payload_chars, 9000)

        self.assertEqual(run("/output 3000"), "handled")
        self.assertEqual(cfg.max_output_chars, 3000)
        self.assertEqual(sb.max_output_chars, 3000)

        self.assertEqual(run("/policy strict"), "handled")
        self.assertEqual(sb.cmd_policy, "strict")

        self.assertEqual(run("/status"), "handled")
        self.assertEqual(run("/config"), "handled")
        self.assertEqual(run("/backups"), "handled")
        self.assertEqual(run("/undo"), "handled")
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), "x = 1\n")

        self.assertEqual(run("/reset-context"), "handled")
        self.assertTrue(reset_called["flag"])

        self.assertEqual(run("/exit"), "exit")


class TestExtraToolsLoopGuardAndWebSmoke(unittest.TestCase):
    def test_delete_file_with_backup_undo_and_get_diff(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            (root / "obsolete.py").write_text("old = 1\n", encoding="utf-8")
            (root / "sub").mkdir()
            bdir = base / "backups" / "s1"

            sb = h.WorkspaceSandbox(root, backup_dir=bdir, echo=quiet)
            self.assertFalse(sb.delete_file("sub")["ok"])
            res = sb.delete_file("obsolete.py")
            self.assertTrue(res["ok"])
            self.assertFalse((root / "obsolete.py").exists())

            diff_res = sb.get_diff(".")
            self.assertTrue(diff_res["ok"])
            self.assertEqual(diff_res["source"], "session_backups")
            self.assertTrue(any("obsolete.py" in m for m in diff_res["modified"]))

            # Rollback przywraca usunięty plik
            assert sb.backup_manager is not None
            sb.backup_manager.rollback_last()
            self.assertEqual((root / "obsolete.py").read_text(encoding="utf-8"), "old = 1\n")

            # Tryb read-only blokuje delete_file
            sb_ro = h.WorkspaceSandbox(root, read_only=True, echo=quiet)
            self.assertFalse(sb_ro.delete_file("obsolete.py")["ok"])

    def test_repeat_action_loop_guard_pauses_on_third_identical_call(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "proj"
            root.mkdir()
            sb = h.WorkspaceSandbox(root, echo=quiet)
            logger = h.RunLogger(base / "r.log")

            # 3 identyczne wywołania list_files -> na 3. pauza z podpowiedzią -> done
            drv = FakeDriver([
                act("list_files", path="."),
                act("list_files", path="."),
                act("list_files", path="."),
                act("done", summary="Wyszedłem z pętli"),
            ])
            hints = iter(["Przeczytaj plik zamiast listować ponownie", "END"])
            status = h.run_agent_task(
                drv, sb, "zadanie", False, 10, logger,
                input_func=lambda _p="": next(hints), echo=quiet,
            )
            self.assertEqual(status, "done")
            # Na 2. powtórzeniu dostaje ostrzeżenie w prompt
            self.assertIn("Powtarzasz identyczne wywołanie", drv.prompts[2])
            # Na 3. powtórzeniu dostaje podpowiedź użytkownika
            self.assertIn("wyjdź z pętli", drv.prompts[3])

    def test_smoke_live_web_bugfix_scenario(self):
        import shutil
        if shutil.which("node") is None:
            self.skipTest("Brak node w PATH")
        import smoke_live

        replies = [
            act("run_command", command="node test_calc.mjs"),
            act("read_file", path="calc.js"),
            act("replace_in_file", path="calc.js", old_str="return a * b;", new_str="return a ** b;"),
            act("run_command", command="node test_calc.mjs"),
            act("done", summary="Naprawiono power w calc.js"),
        ]

        class WebMockDriver(FakeDriver):
            def __init__(self, *_a, **_kw):
                super().__init__(replies)

            def start(self, **_kw):
                pass

            def close(self):
                pass

        cfg = h.config_from_profile("openwebui", h.load_profiles(None))
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            stats_file = tdp / "stats.jsonl"
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="web-bugfix",
                wait_for_user=False,
                log_file=tdp / "web.log",
                stats_file=stats_file,
                driver_factory=WebMockDriver,
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertIsNotNone(outcome.metrics)
            self.assertEqual(len(StatsStore(stats_file).load()), 1)


if __name__ == "__main__":
    unittest.main()
