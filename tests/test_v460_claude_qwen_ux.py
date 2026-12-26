"""Testy jednostkowe i integracyjne dla v4.6.0 (wzory z Claude Code, Qwen Code i Aider):
- `@plik` inline mentions w promptach (z blokadą `@../.env` i redakcją sekretów),
- tryb planowania `--plan` / `/plan` (read-only + przywracanie poprzedniej polityki),
- deterministyczny hook post-edit `--lint-cmd` / `/lint` (z `{file}` i walidacją sandboxa),
- własne komendy slash `.harness/commands/*.md` oraz `/review`, `/add`, `/drop`, `/commit`, `/memory`, `/commands`,
- pamięć projektu `QWEN.md` i `CLAUDE.md` chroniona przed zapisem agenta.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_agent_harness as h
from harness.git_auto import GitAutoCommitter
from harness.management import handle_slash_command, resolve_prompt_slash_command
from harness.stats import StatsStore
from harness.ux import (
    build_review_prompt,
    discover_custom_commands,
    expand_at_mentions,
    list_memory_files,
    load_custom_command,
)


class _DummyDriver:
    def current_url(self) -> str:
        return "https://qwen.internal/chat/1"

    def list_open_tabs(self) -> list[str]:
        return [self.current_url()]


class TestV460ClaudeQwenAiderUX(unittest.TestCase):
    def test_at_file_mentions_expand_safely_and_block_sensitive_or_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (root / ".env").write_text("API_KEY=secret_1234567890123456\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, echo=lambda *_: None)
            prompt = (
                "Napraw @src/calc.py (kontakt dev@example.com, ignoruj @dataclass), "
                "ale NIE ruszaj @.env ani @../outside.txt"
            )
            expanded, attached, warns = expand_at_mentions(prompt, sb)
            self.assertEqual(attached, ["src/calc.py"])
            self.assertIn("def add(a, b):", expanded)
            self.assertNotIn("secret_1234567890123456", expanded)
            self.assertTrue(any(".env" in w or "Zablokowano" in w for w in warns), warns)
            self.assertTrue(any("outside.txt" in w for w in warns), warns)

    def test_plan_mode_enforces_readonly_and_restores_previous_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(root, cmd_policy="strict", plan_mode=True, echo=lambda *_: None)
            self.assertTrue(sb.plan_mode)
            self.assertTrue(sb.read_only)
            self.assertEqual(sb.cmd_policy, "readonly")
            self.assertFalse(sb.write_file("app.py", "x = 2")["ok"])
            self.assertIn("TRYB PLANOWANIA", "\n".join(sb.describe_environment()))

            # Wyłączenie /plan przywraca poprzednie read_only=False i cmd_policy='strict'
            out: list[str] = []
            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            res = handle_slash_command(
                "/plan off", cfg, _DummyDriver(), sb, StatsStore(root / "s.jsonl"), [],
                reset_context_cb=lambda: None, echo=out.append,
            )
            self.assertEqual(res, "handled")
            self.assertFalse(sb.plan_mode)
            self.assertFalse(sb.read_only)
            self.assertEqual(sb.cmd_policy, "strict")
            self.assertTrue(sb.write_file("app.py", "x = 2")["ok"])

    def test_post_edit_lint_hook_runs_automatically_and_blocks_unsafe_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ok.py").write_text("x = 1\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(
                root,
                cmd_policy="strict",
                python=sys.executable,
                lint_command="python -m py_compile {file}",
                echo=lambda *_: None,
            )
            res_ok = sb.replace_in_file("ok.py", "x = 1", "x = 2")
            self.assertTrue(res_ok["ok"])
            self.assertIn("lint", res_ok)
            self.assertTrue(res_ok["lint"]["ok"])
            self.assertEqual(res_ok["lint"]["exit_code"], 0)

            # Błąd składni w pliku -> hook lint zwraca ok=False od razu w odpowiedzi narzędzia!
            res_bad = sb.write_file("broken.py", "def bad(:\n    pass\n")
            self.assertTrue(res_bad["ok"])
            self.assertFalse(res_bad["lint"]["ok"])
            self.assertNotEqual(res_bad["lint"]["exit_code"], 0)

            # Niebezpieczny hook z operatorem powłoki jest zablokowany przez validate_command()
            sb.lint_command = "python -m py_compile {file} & calc"
            res_blk = sb.write_file("ok2.py", "y = 1\n")
            self.assertTrue(res_blk["lint"].get("skipped"))

    def test_custom_markdown_commands_memory_files_and_qwen_claude_write_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "QWEN.md").write_text("Używaj wyłącznie unittest.\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("Zachowuj czyste funkcje.\n", encoding="utf-8")
            (root / ".harness" / "commands").mkdir(parents=True)
            (root / ".harness" / "commands" / "refactor.md").write_text(
                "Zrefaktoryzuj wskazany obszar: $ARGUMENTS\nZachowaj 100% kompatybilność testów.",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(root, echo=lambda *_: None)

            # QWEN.md i CLAUDE.md są wykrywane, wczytywane do kontekstu i chronione przed edycją agenta!
            mem = list_memory_files(root)
            self.assertEqual([m["name"] for m in mem], ["QWEN.md", "CLAUDE.md"])
            self.assertIn("INSTRUKCJE PROJEKTU (QWEN.md)", sb.render_project_context())
            with self.assertRaises(PermissionError):
                sb.write_file("QWEN.md", "hack")
            with self.assertRaises(PermissionError):
                sb.write_file("CLAUDE.md", "hack")

            # Własne komendy slash .harness/commands/refactor.md + /review
            cmds = discover_custom_commands(root)
            self.assertIn("refactor", cmds)
            loaded = load_custom_command(root, "/refactor", "moduł płatności")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertIn("moduł płatności", loaded[0])

            resolved_custom = resolve_prompt_slash_command("/refactor parser.py", sb)
            self.assertIsNotNone(resolved_custom)
            assert resolved_custom is not None
            self.assertIn("parser.py", resolved_custom[1])

            resolved_rev = resolve_prompt_slash_command("/review bezpieczeństwo", sb)
            self.assertIsNotNone(resolved_rev)
            assert resolved_rev is not None
            self.assertIn("Code Review", resolved_rev[1])
            self.assertIn("bezpieczeństwo", resolved_rev[1])

    def test_add_drop_commit_memory_commands_slash_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(root), check=True, capture_output=True)
            (root / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=1234567890123\n", encoding="utf-8")

            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, echo=lambda *_: None)
            cfg = h.config_from_profile("deepseek", h.DEFAULT_PROFILES)
            committer = GitAutoCommitter(root, enabled=False, echo=lambda *_: None)
            out: list[str] = []

            def run_s(line: str) -> str:
                out.clear()
                r = handle_slash_command(
                    line, cfg, _DummyDriver(), sb, StatsStore(root / "st.jsonl"), [],
                    reset_context_cb=lambda: None, echo=out.append, auto_committer=committer,
                )
                self.assertEqual(r, "handled")
                return "\n".join(out)

            self.assertIn("Przypięto 'a.py'", run_s("/add a.py"))
            self.assertEqual(sb.context_files, ["a.py"])
            self.assertIn("Odpięto 'a.py'", run_s("/drop a.py"))
            self.assertEqual(sb.context_files, [])

            # /commit zapisuje a.py w Git, a pomija .env i przywraca stan committer.enabled=False
            run_s("/commit testowy zapis")
            self.assertFalse(committer.enabled)
            tracked = subprocess.run(["git", "ls-files"], cwd=str(root), check=True, capture_output=True, text=True).stdout
            self.assertIn("a.py", tracked)
            self.assertNotIn(".env", tracked)

            self.assertIn("[MEMORY]", run_s("/memory"))
            self.assertIn("[COMMANDS]", run_s("/commands"))
            self.assertIn("Code Review", build_review_prompt(sb))


if __name__ == "__main__":
    unittest.main()
