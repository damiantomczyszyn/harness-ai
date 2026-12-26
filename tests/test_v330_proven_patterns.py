"""Testy jednostkowe v3.3.0: sprawdzone wzorce harnessowe (Aider / SWE-agent / Claude Code / OpenHands)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import web_agent_harness as h
from harness.context_guard import (
    ContextWindowMonitor,
    SessionRegistry,
    StuckDetector,
    validate_target_url,
)
from harness.dual import make_judge_write_guard
from harness.edit_engine import replace_line_range, smart_replace
from harness.management import handle_slash_command
from harness.security import BackupManager
from harness.stats import StatsStore, TaskMetrics
from harness.wizard import run_config_wizard


class _FakeDriver:
    def __init__(self, replies: list[tuple[str, list[str]]], ctx_window: int = 16000) -> None:
        self.cfg = h.WebChatConfig(
            name="qwen",
            url="http://127.0.0.1:3000",
            assistant_msg_selector=".msg",
            context_window_tokens=ctx_window,
            max_payload_chars=12000,
        )
        self._replies = list(replies)
        self.prompts: list[str] = []

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self.prompts.append(prompt)
        return self._replies.pop(0) if self._replies else ('{"tool": "done", "args": {"summary": "eof"}}', [])

    def current_url(self) -> str:
        return self.cfg.url

    def list_open_tabs(self) -> list[str]:
        return [self.cfg.url]


class TestFuzzyEditEngineAndReplaceLines(unittest.TestCase):
    def test_smart_replace_strips_read_file_line_numbers(self) -> None:
        src = "def add(a, b):\n    return a - b\n"
        m = smart_replace(src, "   1 | def add(a, b):\n   2 |     return a - b", "def add(a, b):\n    return a + b")
        self.assertTrue(m.ok)
        self.assertEqual(m.strategy, "line_number_strip")
        self.assertIn("return a + b", m.updated)

    def test_smart_replace_rstrip_and_indent_flexible_reindents_new_str(self) -> None:
        src = "class Calc:\n    def power(self, a, b):\n        return a * b   \n"
        # Brak 8 spacji wcięcia + inne spacje końcowe -> indent_flexible zachowuje 8-spacjowe wcięcie pliku!
        m = smart_replace(src, "def power(self, a, b):\n    return a * b", "def power(self, a, b):\n    return a ** b")
        self.assertTrue(m.ok)
        self.assertEqual(m.strategy, "indent_flexible")
        self.assertIn("    def power(self, a, b):\n        return a ** b\n", m.updated)

    def test_smart_replace_refuses_ambiguous_matches_with_line_numbers(self) -> None:
        src = "def f():\n    return 1\n\ndef g():\n    return 1\n"
        m = smart_replace(src, "return 1", "return 2")
        self.assertFalse(m.ok)
        self.assertIn("występuje 2 razy", m.error)
        self.assertEqual(m.ambiguous_lines, [2, 5])

    def test_smart_replace_returns_closest_snippet_on_miss(self) -> None:
        src = "def compute_total(items):\n    total = 0\n    for x in items:\n        total += x\n    return total\n"
        m = smart_replace(src, "def compute_total(items):\n    total = 100\n    return total", "pass")
        self.assertFalse(m.ok)
        self.assertIsNotNone(m.closest_lines)
        self.assertIn("compute_total", m.closest_snippet)

    def test_replace_lines_tool_with_anchor_and_judge_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
            (root / "test_app.py").write_text("assert 1 == 1\nassert 2 == 3\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, echo=lambda *_: None)
            bad_anchor = sb.replace_lines("app.py", 2, 2, "b = 20", expected_first_line="z = 9")
            self.assertFalse(bad_anchor["ok"])
            self.assertIn("expected_first_line", bad_anchor["error"])

            ok_res = sb.replace_lines("app.py", 2, 2, "b = 20", expected_first_line="b = 2")
            self.assertTrue(ok_res["ok"])
            self.assertEqual((root / "app.py").read_text(encoding="utf-8"), "a = 1\nb = 20\nc = 3\n")

            # Strażnik Sędziego blokuje replace_lines na kodzie produkcyjnym, ale przepuszcza test_app.py
            judge_sb = h.WorkspaceSandbox(root, write_guard=make_judge_write_guard(False), echo=lambda *_: None)
            with self.assertRaises(PermissionError):
                judge_sb.replace_lines("app.py", 1, 1, "a = 9")
            ok_j = judge_sb.replace_lines("test_app.py", 2, 2, "assert 2 == 2")
            self.assertTrue(ok_j["ok"])

    def test_stale_file_guard_detects_external_modification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = root / "mod.py"
            p.write_text("x = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, echo=lambda *_: None)
            self.assertTrue(sb.read_file("mod.py")["ok"])
            # Zewnętrzna zmiana pliku na dysku po odczycie
            p.write_text("x = 999\n", encoding="utf-8")
            res = sb.replace_in_file("mod.py", "x = 999", "x = 2")
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("stale_file"))
            # Ponowny odczyt odświeża hash i odblokowuje edycję
            self.assertTrue(sb.read_file("mod.py")["ok"])
            res2 = sb.replace_in_file("mod.py", "x = 999", "x = 2")
            self.assertTrue(res2["ok"])


class TestContextGuardStuckAndAutoVerify(unittest.TestCase):
    def test_context_monitor_pressure_dedupe_and_handoff(self) -> None:
        mon = ContextWindowMonitor(context_window_tokens=1000)
        mon.record_exchange(500, 220)  # 72%
        self.assertIn("72%", mon.status_badge())
        note1 = mon.pressure_note()
        self.assertIn("INFO KONTEKST", note1)
        self.assertEqual(mon.pressure_note(), "")
        mon.record_exchange(100, 60)   # 88%
        note2 = mon.pressure_note()
        self.assertIn("UWAGA KONTEKST", note2)
        self.assertTrue(mon.is_critical())

        # Deduplikacja niezmienionego read_file i unieważnienie po edycji
        self.assertFalse(mon.check_and_record_read("a.py", "1-50", "abc123", step=1))
        self.assertTrue(mon.check_and_record_read("a.py", "1-50", "abc123", step=3))
        mon.note_file_touched("a.py")
        self.assertFalse(mon.check_and_record_read("a.py", "1-50", "abc123", step=4))

        mon.record_command("pytest -q", 1, ["a.py:12"])
        brief = mon.build_handoff_brief("Napraw błąd z tokenem ghp_123456789012345678901234567890123456", "/repo")
        self.assertIn("HANDOFF BRIEF", brief)
        self.assertIn("a.py:12", brief)
        self.assertNotIn("ghp_123456789012345678901234567890123456", brief)

    def test_stuck_detector_ping_pong_and_error_storm(self) -> None:
        sd = StuckDetector()
        self.assertEqual(sd.before_dispatch("read:a", "read_file").level, "none")
        self.assertEqual(sd.before_dispatch("edit:a", "replace_in_file").level, "none")
        self.assertEqual(sd.before_dispatch("read:a", "read_file").level, "none")
        ev = sd.before_dispatch("edit:a", "replace_in_file")
        self.assertEqual(ev.level, "nudge")
        self.assertIn("cykl", ev.reason)
        ev2 = sd.before_dispatch("read:a", "read_file")
        self.assertEqual(ev2.level, "pause")

        sd.reset()
        for i in range(2):
            self.assertEqual(sd.after_result({"ok": False, "error": f"e{i}"}).level, "none")
        self.assertEqual(sd.after_result({"ok": False, "error": "e3"}).level, "nudge")
        self.assertEqual(sd.after_result({"ok": False, "error": "e4"}).level, "none")
        self.assertEqual(sd.after_result({"ok": False, "error": "e5"}).level, "pause")

    def test_auto_verify_gate_blocks_premature_done_and_passes_after_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def double(x):\n    return x + 1\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import double\n"
                "class T(unittest.TestCase):\n"
                "    def test_d(self): self.assertEqual(double(4), 8)\n",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(
                root,
                auto_approve_cmd=True,
                python=sys.executable,
                test_command="python -m unittest discover -v",
                echo=lambda *_: None,
            )
            replies = [
                # Krok 1: model myśli, że gotowe i wywołuje done mimo błędu w calc.py
                ("", ['{"tool": "done", "args": {"summary": "Powinno działać"}}']),
                # Krok 2: po blokadzie auto-verify model naprawia błąd przez replace_lines
                ("", ['{"tool": "replace_lines", "args": {"path": "calc.py", "start_line": 2, "end_line": 2, "new_str": "    return x * 2", "expected_first_line": "return x + 1"}}']),
                # Krok 3: model ponownie wywołuje done -> auto-verify samo odpala test_command i przechodzi!
                ("", ['{"tool": "done", "args": {"summary": "Naprawiono double"}}']),
            ]
            drv = _FakeDriver(replies)
            done_summaries: list[str] = []
            status = h.run_agent_task(
                drv, sb, "Napraw double", first_turn_in_chat=True, max_steps=6,
                logger=h.RunLogger(root / "run.log"), echo=lambda *_: None,
                on_done=done_summaries.append, auto_verify=True,
            )
            self.assertEqual(status, "done")
            self.assertEqual(len(drv.prompts), 3)
            self.assertIn("AUTO-VERIFY ZABLOKOWAŁA", drv.prompts[1])
            self.assertIn("AssertionError", drv.prompts[1])
            self.assertIn("[AUTO-VERIFY PASS]", done_summaries[-1])
            self.assertIn("return x * 2", (root / "calc.py").read_text(encoding="utf-8"))

    def test_failed_command_guard_nudges_before_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=lambda *_: None)
            replies = [
                ("", ['{"tool": "run_command", "args": {"command": "python -c \\"raise SystemExit(1)\\""}}']),
                ("", ['{"tool": "done", "args": {"summary": "Skończyłem"}}']),
                ("", ['{"tool": "done", "args": {"summary": "Nie da się naprawić bez X"}}']),
            ]
            drv = _FakeDriver(replies)
            status = h.run_agent_task(
                drv, sb, "Sprawdź", first_turn_in_chat=True, max_steps=6,
                logger=h.RunLogger(root / "run.log"), echo=lambda *_: None,
            )
            self.assertEqual(status, "done")
            self.assertEqual(len(drv.prompts), 3)
            self.assertIn("exit_code=1", drv.prompts[2])


class TestCheckpointsSessionsUrlValidationAndWizard(unittest.TestCase):
    def test_named_checkpoints_and_slash_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            (root / "a.py").write_text("v = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, backup_dir=Path(td) / "bak", echo=lambda *_: None)
            drv = _FakeDriver([])
            out: list[str] = []
            st = StatsStore(Path(td) / "stats.jsonl")
            mon = ContextWindowMonitor(context_window_tokens=16000)

            handle_slash_command("/checkpoint save clean_start", drv.cfg, drv, sb, st, [], lambda: None, echo=out.append, context_monitor=mon)
            sb.replace_in_file("a.py", "v = 1", "v = 2")
            handle_slash_command("/checkpoint save after_v2", drv.cfg, drv, sb, st, [], lambda: None, echo=out.append, context_monitor=mon)
            sb.replace_in_file("a.py", "v = 2", "v = 3")
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "v = 3\n")

            handle_slash_command("/checkpoint restore after_v2", drv.cfg, drv, sb, st, [], lambda: None, echo=out.append, context_monitor=mon)
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "v = 2\n")

            handle_slash_command("/checkpoint restore clean_start", drv.cfg, drv, sb, st, [], lambda: None, echo=out.append, context_monitor=mon)
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "v = 1\n")

            handoff_file = Path(td) / "handoff.md"
            handle_slash_command(f"/handoff {handoff_file}", drv.cfg, drv, sb, st, [], lambda: None, echo=out.append, context_monitor=mon, last_task="Test handoff")
            self.assertTrue(handoff_file.is_file())
            self.assertIn("HANDOFF BRIEF", handoff_file.read_text(encoding="utf-8"))

    def test_session_registry_and_cli_sessions_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            ws = Path(td) / "ws"
            ws.mkdir()
            reg = SessionRegistry(state / "sessions")
            reg.save_session(
                session_id="20261225_ws",
                workspace=ws,
                profile="qwen",
                mode="dual",
                judge_profile="qwen",
                status="approved",
                task="Napraw parser JSON",
                files_modified=["parser.py"],
                handoff_brief="BRIEF_CONTENT",
            )
            loaded = reg.load_session(workspace=ws)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["handoff_brief"], "BRIEF_CONTENT")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--sessions", "--state-dir", str(state)])
            self.assertEqual(rc, 0)
            self.assertIn("20261225_ws", buf.getvalue())
            self.assertIn("qwen+qwen", buf.getvalue())

    def test_validate_target_url_blocks_placeholders_and_bad_ports(self) -> None:
        self.assertIsNotNone(validate_target_url("http://TWOJ_IP:PORT"))
        self.assertIsNotNone(validate_target_url("http://TWOJ_SERWER:3000"))
        self.assertIsNotNone(validate_target_url("ftp://example.com"))
        self.assertIsNotNone(validate_target_url("http://127.0.0.1:99999"))
        self.assertIsNone(validate_target_url("http://127.0.0.1:3000"))
        self.assertIsNone(validate_target_url("https://chat.deepseek.com/"))

        cfg = h.WebChatConfig(name="qwen", url="http://TWOJ_IP:PORT", assistant_msg_selector=".msg")
        drv = h.WebChatDriver(cfg, cdp_url="http://127.0.0.1:9222")
        with self.assertRaises(RuntimeError) as ctx:
            drv.start(wait_for_user=False)
        self.assertIn("portu", str(ctx.exception).lower())

    def test_wizard_warns_when_workspace_does_not_exist(self) -> None:
        answers = iter(["2", "1", "1", "1"])
        lines: list[str] = []
        run_config_wizard(
            profiles=h.DEFAULT_PROFILES,
            presets=h.load_dual_presets(),
            workspace=Path(r"C:\nonexistent_harness_wizard_dir_xyz"),
            input_func=lambda _p: next(answers),
            echo=lines.append,
        )
        self.assertTrue(any("jeszcze nie istnieje" in ln for ln in lines))


if __name__ == "__main__":
    unittest.main()
