"""Testy v2.0.0: parser Qwen (<tool_call>, name/arguments, trailing comma), thinking DOM, paste fallback, submit memory, WebUI profiles."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import smoke_live  # noqa: E402
import web_agent_harness as h  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class TestV200QwenToolParserAndThinking(unittest.TestCase):
    def test_qwen_tool_call_tags_and_name_arguments_alias(self):
        raw = '<think>Może delete_file? {"tool": "delete_file", "args": {"path": "x.py"}}</think>\n' \
              '<tool_call>\n{"name": "read_file", "arguments": {"path": "src/App.cs", "around_line": 42}}\n</tool_call>'
        act = h.extract_action(raw, [])
        self.assertIsNotNone(act)
        tool, args, err = h.normalize_action(act)
        self.assertIsNone(err)
        self.assertEqual(tool, "read_file")
        self.assertEqual(args, {"path": "src/App.cs", "around_line": 42})

    def test_stringified_arguments_and_function_parameters_alias(self):
        raw = '{"function": "run_command", "parameters": "{\\"command\\": \\"dotnet test --nologo\\"}"}'
        act = h.extract_action(raw, [])
        self.assertIsNotNone(act)
        tool, args, err = h.normalize_action(act)
        self.assertIsNone(err)
        self.assertEqual(tool, "run_command")
        self.assertEqual(args["command"], "dotnet test --nologo")

    def test_random_json_with_name_key_is_never_executed_as_tool(self):
        pkg_json = '{"name": "my-web-app", "version": "1.0.0", "scripts": {"test": "vitest run"}}'
        self.assertIsNone(h.extract_action(pkg_json, [pkg_json]))

    def test_trailing_comma_json_repaired_and_thinking_variants_stripped(self):
        raw = (
            '<reasoning>Rozważam {"name": "delete_file", "arguments": {"path": "a.py"}}</reasoning>\n'
            '<thought>Jeszcze myślę...</thought>\n'
            '{"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "a * b", "new_str": "a ** b",},}'
        )
        act = h.extract_action(raw, [])
        self.assertIsNotNone(act)
        tool, args, err = h.normalize_action(act)
        self.assertIsNone(err)
        self.assertEqual(tool, "replace_in_file")
        self.assertEqual(args["new_str"], "a ** b")


class TestV200DriverResilienceAndProfiles(unittest.TestCase):
    def test_read_message_uses_atomic_thinking_filter_when_evaluate_returns_dict(self):
        cfg = h.WebChatConfig(
            url="http://127.0.0.1:3000",
            assistant_msg_selector=".chat-assistant .markdown-prose:not(details *)",
            thinking_selector="details, .thinking",
        )
        drv = h.WebChatDriver(cfg, echo=lambda *_a, **_k: None)
        target = mock.MagicMock()
        target.evaluate.return_value = {
            "text": "Odpowiedź po thinking",
            "blocks": ['{"tool": "done", "args": {"summary": "OK"}}'],
        }
        text, blocks = drv._read_message(target)
        self.assertEqual(text, "Odpowiedź po thinking")
        self.assertEqual(blocks, ['{"tool": "done", "args": {"summary": "OK"}}'])
        target.inner_text.assert_not_called()

    def test_contenteditable_falls_back_to_synthetic_paste_when_insert_text_empty(self):
        clock = FakeClock()
        cfg = h.WebChatConfig(
            url="http://127.0.0.1:3000",
            assistant_msg_selector=".markdown",
            input_type="contenteditable",
        )
        drv = h.WebChatDriver(cfg, sleep=clock.sleep, clock=clock, echo=lambda *_a, **_k: None)
        drv.page = mock.MagicMock()
        box = mock.MagicMock()
        # Po insert_text pole nadal puste -> uruchamia _paste_contenteditable -> po paste już zawiera tekst!
        state = {"val": ""}

        def fake_eval(_js, arg=None):
            state["val"] = str(arg or "")
            return True

        box.evaluate.side_effect = fake_eval
        box.inner_text.side_effect = lambda: state["val"]

        drv._fill_input(box, "Linia 1\nLinia 2", "contenteditable")
        self.assertEqual(state["val"], "Linia 1\nLinia 2")
        box.fill.assert_not_called()

    def test_submit_remembers_winning_method_for_subsequent_turns(self):
        clock = FakeClock()
        cfg = h.WebChatConfig(
            url="http://127.0.0.1:3000",
            assistant_msg_selector=".markdown",
            send_button_selector="#send",
        )
        drv = h.WebChatDriver(cfg, sleep=clock.sleep, clock=clock, echo=lambda *_a, **_k: None)
        drv.page = mock.MagicMock()
        box = mock.MagicMock()
        cleared = {"now": False}
        box.inner_text.side_effect = lambda: "" if cleared["now"] else "still here"

        def fake_click():
            cleared["now"] = True

        drv._click_send_button = fake_click  # type: ignore[method-assign]
        # Tura 1: Enter i Ctrl+Enter nie czyszczą pola -> wygrywa przycisk
        m1 = drv._submit(box, "contenteditable")
        self.assertEqual(m1, "przycisk")
        self.assertEqual(drv._preferred_submit, "przycisk")

        # Tura 2: przycisk jest próbowany jako PIERWSZY (bez tracenia czasu na Enter / Ctrl+Enter)
        box.press.reset_mock()
        cleared["now"] = False
        m2 = drv._submit(box, "contenteditable")
        self.assertEqual(m2, "przycisk")
        box.press.assert_not_called()

    def test_profiles_json_includes_webui_and_thinking_selectors(self):
        profiles = h.load_profiles(h.DEFAULT_PROFILES_FILE)
        self.assertIn("webui", profiles)
        for name in ("deepseek", "gemini", "openwebui", "qwen", "webui"):
            cfg = h.config_from_profile(name, profiles)
            self.assertTrue(cfg.thinking_selector, f"Profil {name} powinien mieć thinking_selector")
        ow = h.config_from_profile("openwebui", profiles)
        self.assertIn(":not(details *)", ow.assistant_msg_selector)
        self.assertEqual(ow.prompt_style, "compact")

    def test_smoke_live_new_thread_and_record_stats_flags(self):
        with tempfile.TemporaryDirectory() as td:
            args = smoke_live.build_arg_parser().parse_args([
                "--profile", "openwebui",
                "--scenario", "csharp-bugfix",
                "--new-thread",
                "--record-stats",
                "--prompt-style", "compact",
                "--thinking-sel", "details",
                "--state-dir", td,
            ])
            self.assertTrue(args.new_thread)
            self.assertTrue(args.record_stats)
            self.assertEqual(args.prompt_style, "compact")
            self.assertEqual(args.thinking_sel, "details")

    def test_inspect_dom_waits_for_spa_hydration_on_newly_opened_tab(self):
        cfg = h.WebChatConfig(
            url="https://gemini.google.com/app",
            input_selector="div.ql-editor[contenteditable='true']",
            assistant_msg_selector="message-content .markdown",
        )
        drv = h.WebChatDriver(cfg, echo=lambda *_a, **_k: None)
        drv.page = mock.MagicMock()
        drv.page.url = "https://gemini.google.com/app"
        drv.page.title.return_value = "Google Gemini"
        drv._tab_kind = "new"

        inp_el = mock.MagicMock()
        inp_el.is_visible.return_value = True
        inp_el.is_enabled.return_value = True
        inp_el.evaluate.return_value = "contenteditable"

        inp_loc = mock.MagicMock()
        inp_loc.all.return_value = [inp_el]

        empty_loc = mock.MagicMock()
        empty_loc.all.return_value = []

        drv.page.locator.side_effect = lambda sel: inp_loc if "ql-editor" in sel else empty_loc
        rep = drv.inspect_dom()
        self.assertTrue(rep["ok"])
        inp_loc.first.wait_for.assert_called_once_with(state="visible", timeout=5000)

    def test_start_closes_failed_tab_and_raises_clean_runtime_error_on_goto_failure(self):
        ctx = mock.MagicMock()
        ctx.pages = [mock.MagicMock(url="https://gemini.google.com/app")]
        dead_page = mock.MagicMock()
        dead_page.goto.side_effect = Exception("net::ERR_NAME_NOT_RESOLVED")
        ctx.new_page.return_value = dead_page
        browser = mock.MagicMock()
        browser.contexts = [ctx]
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser
        factory = mock.MagicMock()
        factory.return_value.start.return_value = pw

        cfg = h.WebChatConfig(name="qwen", url="https://nonexistent.local/chat", assistant_msg_selector=".m")
        drv = h.WebChatDriver(cfg, playwright_factory=factory, echo=lambda *_a, **_k: None)
        # Nawet przy allow_any_tab=True (--probe), jawny --url NIE może cicho przejąć karty Gemini!
        with self.assertRaises(RuntimeError) as ctx_err:
            drv.start(wait_for_user=False, allow_any_tab=True)
        self.assertIn("Nie można otworzyć strony https://nonexistent.local/chat", str(ctx_err.exception))
        dead_page.close.assert_called_once()
        pw.stop.assert_called_once()


class TestV220ContextPinningPatchAndEfficiencyStats(unittest.TestCase):
    def test_project_instructions_and_context_file_pinning_with_protection_and_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".harness-instructions.md").write_text(
                "Zawsze pisz testy xUnit i używaj C# 12.\n", encoding="utf-8"
            )
            (root / "Program.cs").write_text(
                'var key = "sk-proj-1234567890abcdefghijklmnop";\npublic class Demo {}\n', encoding="utf-8"
            )
            (root / ".env").write_text("TOP_SECRET=1\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, context_files=["Program.cs"], echo=lambda *_a, **_k: None)
            prompt = h.build_system_prompt(sb, style="compact")
            self.assertIn("INSTRUKCJE PROJEKTU (.harness-instructions.md)", prompt)
            self.assertIn("Zawsze pisz testy xUnit", prompt)
            self.assertIn("PRZYPIĘTY PLIK (Program.cs)", prompt)
            self.assertIn("public class Demo", prompt)
            self.assertNotIn("sk-proj-1234567890", prompt)
            self.assertIn("[REDACTED", prompt)

            # Agent NIE może zmodyfikować .harness-instructions.md ani przypiąć .env
            self.assertFalse(sb.dispatch("write_file", {"path": ".harness-instructions.md", "content": "hack"})["ok"])
            with self.assertRaises(PermissionError):
                sb.pin_context_file(".env")
            with self.assertRaises(PermissionError):
                sb.pin_context_file("../outside.txt")

    def test_slash_patch_and_context_commands(self):
        from harness.management import handle_slash_command
        from harness.stats import StatsStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "calc.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
            (root / "spec.md").write_text("Specyfikacja modułu\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, backup_dir=Path(td) / "bk" / "s1", echo=lambda *_a, **_k: None)
            sb.replace_in_file("calc.py", "return x + 1", "return x * 2")

            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            stats_store = StatsStore(Path(td) / "stats.jsonl")
            drv = mock.MagicMock()
            drv.current_url.return_value = "https://chat.deepseek.com"
            resets: list[int] = []
            out: list[str] = []

            patch_file = Path(td) / "changes.patch"
            self.assertEqual(
                handle_slash_command(f"/patch {patch_file}", cfg, drv, sb, stats_store, [], lambda: resets.append(1), echo=out.append),
                "handled",
            )
            self.assertTrue(patch_file.is_file())
            patch_txt = patch_file.read_text(encoding="utf-8")
            self.assertIn("-    return x + 1", patch_txt)
            self.assertIn("+    return x * 2", patch_txt)

            out.clear()
            handle_slash_command("/context add spec.md", cfg, drv, sb, stats_store, [], lambda: resets.append(1), echo=out.append)
            self.assertEqual(sb.context_files, ["spec.md"])
            self.assertEqual(len(resets), 1)
            handle_slash_command("/context clear", cfg, drv, sb, stats_store, [], lambda: resets.append(1), echo=out.append)
            self.assertEqual(sb.context_files, [])
            self.assertEqual(len(resets), 2)

    def test_stats_report_includes_per_turn_and_per_task_efficiency(self):
        from harness.stats import StatsStore

        recs = [
            {"profile": "deepseek", "status": "done", "turns": 5, "duration_s": 35.0, "est_tokens_sent": 1600, "protocol_errors": 0},
            {"profile": "gemini", "status": "done", "turns": 5, "duration_s": 45.0, "est_tokens_sent": 1700, "protocol_errors": 0},
        ]
        summary = StatsStore.aggregate(recs)
        rep = StatsStore.format_report(summary, recent=recs)
        self.assertIn("s/tura", rep)
        self.assertIn("Tur/z", rep)
        self.assertIn("7.0", rep)   # 35 / 5 = 7.0 s/tura
        self.assertIn("9.0", rep)   # 45 / 5 = 9.0 s/tura

    def test_compare_accepts_space_or_comma_separated_profiles_from_powershell(self):
        # PowerShell bez cudzysłowów zamienia `deepseek,gemini` w `"deepseek gemini"`
        seen: list[str] = []

        def fake_smoke(cfg, **_kw):
            seen.append(cfg.name)
            return smoke_live.SmokeOutcome(
                ok=True, scenario="web-bugfix", profile=cfg.name,
                workspace=REPO, log_file=REPO / "x.log", status="done",
                duration_s=1.0, checks=[], failures=[],
            )

        with mock.patch.object(smoke_live, "run_smoke", side_effect=fake_smoke), \
                mock.patch("sys.stdout"):
            code = smoke_live.main(["--compare", "deepseek gemini", "--scenario", "web-bugfix", "--no-wait"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, ["deepseek", "gemini"])


if __name__ == "__main__":
    unittest.main()
