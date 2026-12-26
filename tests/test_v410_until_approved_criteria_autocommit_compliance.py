"""Testy jednostkowe i integracyjne dla funkcji v4.1.0:
- tryb wiecznej pętli --until-approved / --max-rounds 0 z bezpiecznikiem stagnacji,
- definiowalne kryteria akceptacji (--criteria / --criteria-file / CRITERIA.md / .harness.json) i bramka Sędziego,
- bezpieczne automatyczne commity Git w kluczowych etapach (--auto-commit / --auto-commit-branch),
- weryfikacja licencji i lokalnych zależności (--compliance-audit).
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_agent_harness as h
from harness.compliance import classify_license, format_compliance_report, run_compliance_audit
from harness.config import project_config_store, resolve_effective_settings
from harness.dual import (
    AcceptanceCriterion,
    JudgeVerdict,
    format_criteria_checklist,
    load_acceptance_criteria,
    parse_criteria_text,
    run_dual_task,
    validate_criteria_verdict,
)
from harness.git_auto import GitAutoCommitter
from harness.security import AuditLogger


def _quiet(*_args, **_kwargs) -> None:
    return None


class _ScriptedDriver:
    """Prosty, deterministyczny mock sterownika WebChatDriver dla testów pętli Dual-Chat."""

    def __init__(self, name: str, replies: list[dict], context_window_tokens: int = 32000) -> None:
        self.cfg = SimpleNamespace(
            name=name,
            prompt_style="standard",
            max_payload_chars=16000,
            transport_retries=0,
            retry_backoff_seconds=0.0,
            context_window_tokens=context_window_tokens,
        )
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.last_delay_waited = 0.0
        self.last_retries = 0
        self.last_payload_trimmed = False

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self.prompts.append(prompt)
        if not self._replies:
            raise AssertionError(f"Brak zakolejkowanych odpowiedzi dla sterownika '{self.cfg.name}' (prompt #{len(self.prompts)})")
        action = self._replies.pop(0)
        blob = json.dumps(action, ensure_ascii=False)
        return f"```json\n{blob}\n```", [blob]


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(root), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "tester@local"], cwd=str(root), check=True, capture_output=True, text=True)


def _dual_helpers(pause_fn=None) -> dict:
    return {
        "run_agent_task": h.run_agent_task,
        "extract_actions": h.extract_actions,
        "normalize_action": h.normalize_action,
        "detect_transient_chat_error": h.detect_transient_chat_error,
        "format_tool_result": h.format_tool_result,
        "pause_for_hint": pause_fn or (lambda *_a, **_kw: None),
        "max_protocol_errors": 3,
        "max_payload_chars": 16000,
    }


class TestAcceptanceCriteria(unittest.TestCase):
    def test_parse_criteria_text_markdown_numbered_and_custom_ids(self):
        raw = """
        # Kryteria akceptacji projektu
        <!-- komentarz ignorowany -->
        - [ ] power(2, 3) zwraca 8
        * [x] safe_div(10, 0) rzuca ValueError
        3. Obsługa ujemnych wykładników
        AC-9: Wszystkie testy przechodzą z exit_code 0
        - power(2, 3) zwraca 8
        AC-9: Zduplikowane ID ale inny opis
        """
        items = parse_criteria_text(raw)
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0], AcceptanceCriterion(id="AC-1", description="power(2, 3) zwraca 8"))
        self.assertEqual(items[1], AcceptanceCriterion(id="AC-2", description="safe_div(10, 0) rzuca ValueError"))
        self.assertEqual(items[2], AcceptanceCriterion(id="AC-3", description="Obsługa ujemnych wykładników"))
        self.assertEqual(items[3], AcceptanceCriterion(id="AC-9", description="Wszystkie testy przechodzą z exit_code 0"))
        # Duplikat ID AC-9 powinien dostać unikalny kolejny numer zamiast kolizji
        self.assertNotEqual(items[4].id, "AC-9")
        self.assertEqual(items[4].description, "Zduplikowane ID ale inny opis")

        checklist = format_criteria_checklist(items)
        self.assertIn("[AC-1]", checklist)
        self.assertIn("[AC-9]", checklist)

    def test_load_acceptance_criteria_merges_workspace_config_file_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "CRITERIA.md").write_text("# Założenia\n- [ ] Cel z workspace\n", encoding="utf-8")
            extra_file = ws / "extra_ac.md"
            extra_file.write_text("1. Cel z pliku CLI\n- Cel z workspace\n", encoding="utf-8")

            items = load_acceptance_criteria(
                cli_criteria=["Cel z flagi --criteria"],
                criteria_file=extra_file,
                config_criteria=["Cel z .harness.json"],
                workspace=ws,
            )
            descs = [c.description for c in items]
            self.assertEqual(descs, [
                "Cel z workspace",
                "Cel z .harness.json",
                "Cel z pliku CLI",
                "Cel z flagi --criteria",
            ])

            with self.assertRaises(ValueError):
                load_acceptance_criteria(criteria_file=ws / "nie_istnieje.md")

    def test_criteria_files_are_write_protected_in_sandbox(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "CRITERIA.md").write_text("- [ ] Oryginalne kryterium\n", encoding="utf-8")
            (ws / ".harness-criteria.md").write_text("- [ ] Ukryte kryterium\n", encoding="utf-8")
            sb = h.WorkspaceSandbox(ws, auto_approve_cmd=True, echo=_quiet)

            with self.assertRaises(PermissionError):
                sb.write_file("CRITERIA.md", "- [ ] Złagodzone przez agenta\n")
            res1 = sb.dispatch("write_file", {"path": "CRITERIA.md", "content": "- [ ] Złagodzone\n"})
            res2 = sb.dispatch("replace_in_file", {"path": ".harness-criteria.md", "old_str": "Ukryte", "new_str": "Zmienione"})
            self.assertFalse(res1["ok"])
            self.assertFalse(res2["ok"])
            self.assertIn("chroniony", res1["error"].lower())
            self.assertIn("Oryginalne", (ws / "CRITERIA.md").read_text(encoding="utf-8"))

    def test_validate_criteria_verdict_detects_all_gaps(self):
        criteria = [
            AcceptanceCriterion("AC-1", "power działa"),
            AcceptanceCriterion("AC-2", "safe_div rzuca ValueError"),
        ]
        # 1. Brak AC-2 + remaining_improvements + issues
        v_bad = JudgeVerdict(
            approved=True,
            score=8,
            summary="Prawie ok",
            issues=["drobny błąd"],
            remaining_improvements=["dopisz test brzegowy"],
            criteria_results=[{"id": "AC-1", "passed": True, "evidence": ""}],
        )
        gaps = validate_criteria_verdict(v_bad, criteria)
        joined = "\n".join(gaps)
        self.assertIn("remaining_improvements", joined)
        self.assertIn("issues", joined)
        self.assertIn("AC-1", joined)  # brak evidence
        self.assertIn("AC-2", joined)  # brak oceny AC-2

        # 2. AC-2 passed=False
        v_fail_ac = JudgeVerdict(
            approved=True,
            score=7,
            criteria_results=[
                {"id": "AC-1", "passed": True, "evidence": "test_power OK"},
                {"id": "AC-2", "passed": False, "evidence": "ZeroDivisionError"},
            ],
        )
        gaps2 = validate_criteria_verdict(v_fail_ac, criteria)
        self.assertEqual(len(gaps2), 1)
        self.assertIn("AC-2", gaps2[0])

        # 3. Wszystko zaliczone z dowodami i zero otwartych uwag -> 0 luk
        v_ok = JudgeVerdict(
            approved=True,
            score=10,
            summary="Wszystko działa",
            issues=[],
            remaining_improvements=[],
            criteria_results=[
                {"id": "AC-1", "passed": True, "evidence": "test_judge.py::test_power OK"},
                {"id": "AC-2", "passed": True, "evidence": "test_judge.py::test_zero OK"},
            ],
        )
        self.assertEqual(validate_criteria_verdict(v_ok, criteria), [])


class TestUntilApprovedEndlessLoop(unittest.TestCase):
    def test_endless_loop_runs_four_rounds_blocks_premature_approval_and_commits_stages(self):
        """Sprawdza pętlę --until-approved przez 4 rundy (mimo max_rounds=1), blokadę przedwczesnego
        zatwierdzenia przy brakującym AC-2 / remaining_improvements oraz automatyczne commity Git."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            _init_git_repo(root)
            (root / "calc.py").write_text("def power(a, b):\n    return a + b\n\ndef safe_div(a, b):\n    return a / b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)
            # Wrażliwy plik .env obecny w workspace — NIE może trafić do żadnego auto-commitu!
            (root / ".env").write_text("API_KEY=ghp_111111111111111111111111111111111111\n", encoding="utf-8")

            criteria = [
                AcceptanceCriterion("AC-1", "power(2, 3) zwraca 8"),
                AcceptanceCriterion("AC-2", "safe_div(10, 0) rzuca ValueError"),
            ]

            dev_driver = _ScriptedDriver("deepseek", [
                # Runda 1: DEV naprawia tylko power
                {"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "return a + b", "new_str": "return a ** b"}},
                {"tool": "run_command", "args": {"command": "python -m unittest test_calc -v"}},
                {"tool": "done", "args": {"summary": "R1: naprawiono power"}},
                # Runda 2: DEV dodaje tylko komentarz (safe_div wciąż bez ValueError)
                {"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "def safe_div(a, b):", "new_str": "# dzielenie\ndef safe_div(a, b):"}},
                {"tool": "run_command", "args": {"command": "python -m unittest test_calc -v"}},
                {"tool": "done", "args": {"summary": "R2: dodano komentarz"}},
                # Runda 3: DEV naprawia safe_div, ale zwraca 0 zamiast ValueError
                {"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "    return a / b", "new_str": "    if b == 0:\n        return 0\n    return a / b"}},
                {"tool": "run_command", "args": {"command": "python -m unittest test_calc -v"}},
                {"tool": "done", "args": {"summary": "R3: obsłużono zero zwrotem 0"}},
                # Runda 4: DEV rzuca ValueError zgodnie z AC-2
                {"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "        return 0", "new_str": "        raise ValueError('zero')"}},
                {"tool": "run_command", "args": {"command": "python -m unittest discover -v"}},
                {"tool": "done", "args": {"summary": "R4: safe_div rzuca ValueError, wszystkie testy OK"}},
            ])

            judge_driver = _ScriptedDriver("gemini", [
                # Runda 1: Sędzia pisze test_judge.py i odrzuca (FAIL)
                {"tool": "write_file", "args": {
                    "path": "test_judge.py",
                    "content": (
                        "import unittest\nfrom calc import power, safe_div\n"
                        "class TJ(unittest.TestCase):\n"
                        "    def test_ac1(self): self.assertEqual(power(2, 3), 8)\n"
                        "    def test_ac2(self):\n"
                        "        with self.assertRaises(ValueError): safe_div(10, 0)\n"
                    ),
                }},
                {"tool": "run_command", "args": {"command": "python -m unittest test_judge -v"}},
                {"tool": "verdict", "args": {
                    "approved": False, "score": 5, "summary": "AC-2 nie przechodzi (ZeroDivisionError)",
                    "issues": ["safe_div(10, 0) nie rzuca ValueError"],
                    "remaining_improvements": ["Obsłuż dzielenie przez zero"],
                    "tests_passed": False,
                    "criteria_results": [
                        {"id": "AC-1", "passed": True, "evidence": "test_ac1 OK"},
                        {"id": "AC-2", "passed": False, "evidence": "ZeroDivisionError"},
                    ],
                }},
                # Runda 2: Sędzia odpala test_calc (PASS) i próbuje PRZEDWCZEŚNIE zatwierdzić bez AC-2 + z remaining_improvements!
                {"tool": "run_command", "args": {"command": "python -m unittest test_calc -v"}},
                {"tool": "verdict", "args": {
                    "approved": True, "score": 9, "summary": "Wygląda dobrze",
                    "issues": [], "remaining_improvements": ["Sprawdź jeszcze AC-2"],
                    "tests_passed": True,
                    "criteria_results": [{"id": "AC-1", "passed": True, "evidence": "test_calc OK"}],
                }},
                # Po nudge'u Sędzia nadal pomija AC-2 -> strażnik WYMUSZA approved=False i wraca do DEV!
                {"tool": "verdict", "args": {
                    "approved": True, "score": 9, "summary": "Nalegam na zatwierdzenie bez AC-2",
                    "issues": [], "remaining_improvements": [],
                    "tests_passed": True,
                    "criteria_results": [{"id": "AC-1", "passed": True, "evidence": "test_calc OK"}],
                }},
                # Runda 3: Sędzia uruchamia pełny discover -> test_ac2 FAIL (zwraca 0 zamiast ValueError)
                {"tool": "run_command", "args": {"command": "python -m unittest discover -v"}},
                {"tool": "verdict", "args": {
                    "approved": False, "score": 7, "summary": "safe_div zwraca 0 zamiast ValueError",
                    "issues": ["safe_div(10, 0) musi rzucać ValueError, a zwraca 0"],
                    "remaining_improvements": [],
                    "tests_passed": False,
                    "criteria_results": [
                        {"id": "AC-1", "passed": True, "evidence": "test_ac1 OK"},
                        {"id": "AC-2", "passed": False, "evidence": "ValueError not raised"},
                    ],
                }},
                # Runda 4: Pełne potwierdzenie obu kryteriów z dowodami -> APPROVED!
                {"tool": "run_command", "args": {"command": "python -m unittest discover -v"}},
                {"tool": "verdict", "args": {
                    "approved": True, "score": 10, "summary": "Oba kryteria potwierdzone testami, zero uwag.",
                    "issues": [], "remaining_improvements": [], "tests_passed": True,
                    "criteria_results": [
                        {"id": "AC-1", "passed": True, "evidence": "test_judge.py::test_ac1 OK (exit 0)"},
                        {"id": "AC-2", "passed": True, "evidence": "test_judge.py::test_ac2 OK (exit 0)"},
                    ],
                }},
            ])

            dev_sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=_quiet)
            judge_sb = h.WorkspaceSandbox(
                root, auto_approve_cmd=True, python=sys.executable,
                write_guard=h.make_judge_write_guard(allow_all_writes=False), echo=_quiet,
            )
            committer = GitAutoCommitter(root, enabled=True, branch="harness/v410-test", echo=_quiet)
            report_md = Path(td) / "dual_report.md"

            res = run_dual_task(
                dev_driver=dev_driver,
                judge_driver=judge_driver,
                dev_sandbox=dev_sb,
                judge_sandbox=judge_sb,
                task="Napraw power i safe_div",
                max_rounds=1,  # ignorowane, bo until_approved=True!
                dev_max_steps=6,
                judge_max_steps=6,
                logger=h.RunLogger(Path(td) / "dual.log"),
                helpers=_dual_helpers(),
                report_path=report_md,
                echo=_quiet,
                until_approved=True,
                criteria=criteria,
                max_stagnation_rounds=3,
                auto_committer=committer,
            )

            self.assertEqual(res.status, "approved")
            self.assertTrue(res.until_approved)
            self.assertEqual(len(res.rounds), 4)
            # Runda 2 musi mieć wymuszone approved=False przez strażnika kryteriów
            self.assertFalse(res.rounds[1].judge_verdict.approved)
            self.assertTrue(any("ODMOWA ZATWIERDZENIA" in p for p in judge_driver.prompts))
            # Runda 4 zatwierdzona z kompletem AC-1 i AC-2
            self.assertTrue(res.final_verdict.approved)
            self.assertEqual(res.final_verdict.score, 10)

            # Sprawdź auto-commity Git: gałąź robocza, brak .env, etapy dev + judge + verified!
            self.assertEqual(committer.current_branch(), "harness/v410-test")
            stages = [c.stage for c in res.auto_commits]
            self.assertIn("dev-round-1", stages)
            self.assertIn("judge-tests-round-1", stages)
            self.assertIn("dev-round-4", stages)
            self.assertIn("verified-round-4", stages)

            tracked = subprocess.run(["git", "ls-files"], cwd=str(root), check=True, capture_output=True, text=True).stdout.splitlines()
            self.assertNotIn(".env", tracked)
            self.assertIn("test_judge.py", tracked)

            # Raport Markdown ma macierz kryteriów + tabelę commitów
            md = report_md.read_text(encoding="utf-8")
            self.assertIn("Macierz weryfikacji kryteriów akceptacji", md)
            self.assertIn("`AC-1`", md)
            self.assertIn("`AC-2`", md)
            self.assertIn("Automatyczne commity Git", md)
            self.assertIn("verified-round-4", md)

            summary_txt = res.format_summary()
            self.assertIn("--until-approved", summary_txt)
            self.assertIn("Auto-commity Git", summary_txt)

    def test_max_rounds_zero_activates_endless_mode_and_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            dev_driver = _ScriptedDriver("dev", [
                {"tool": "done", "args": {"summary": "R1"}},
                {"tool": "done", "args": {"summary": "R2"}},
            ])
            judge_driver = _ScriptedDriver("judge", [
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 6, "summary": "Popraw", "issues": ["uwaga 1"], "tests_passed": True}},
                {"tool": "run_command", "args": {"command": "python -c \"print(2)\""}},
                {"tool": "verdict", "args": {"approved": True, "score": 10, "summary": "OK", "issues": [], "tests_passed": True}},
            ])
            slept: list[float] = []
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=_quiet)
            res = run_dual_task(
                dev_driver=dev_driver, judge_driver=judge_driver,
                dev_sandbox=sb, judge_sandbox=sb, task="Zadanie",
                max_rounds=0, dev_max_steps=4, judge_max_steps=4,
                logger=h.RunLogger(root / "l.log"), helpers=_dual_helpers(),
                echo=_quiet, until_approved=False, loop_cooldown_seconds=1.25,
                sleep_fn=slept.append,
            )
            self.assertEqual(res.status, "approved")
            self.assertTrue(res.until_approved)
            self.assertEqual(len(res.rounds), 2)
            self.assertEqual(slept, [1.25])

    def test_stagnation_circuit_breaker_aborts_and_recovers_with_hint(self):
        # 1) Przerwanie po 2 identycznych odrzuceniach (pause_for_hint -> None -> status 'stagnated')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_d = _ScriptedDriver("dev", [
                {"tool": "done", "args": {"summary": "R1"}},
                {"tool": "done", "args": {"summary": "R2"}},
            ])
            judge_d = _ScriptedDriver("judge", [
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 4, "summary": "Źle", "issues": ["ten sam błąd"]}},
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 4, "summary": "Źle", "issues": ["ten sam błąd"]}},
            ])
            pause_calls: list[str] = []

            def fake_pause(_inp, _echo, msg):
                pause_calls.append(msg)
                return None

            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=_quiet)
            res = run_dual_task(
                dev_driver=dev_d, judge_driver=judge_d, dev_sandbox=sb, judge_sandbox=sb,
                task="Test stagnacji", max_rounds=0, dev_max_steps=4, judge_max_steps=4,
                logger=h.RunLogger(root / "s1.log"), helpers=_dual_helpers(pause_fn=fake_pause),
                echo=_quiet, until_approved=True, max_stagnation_rounds=2,
            )
            self.assertEqual(res.status, "stagnated")
            self.assertEqual(len(res.rounds), 2)
            self.assertEqual(len(pause_calls), 1)
            self.assertIn("Stagnacja", pause_calls[0])

        # 2) Wyjście ze stagnacji po podpowiedzi użytkownika -> runda 3 APPROVED!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_d = _ScriptedDriver("dev", [
                {"tool": "done", "args": {"summary": "R1"}},
                {"tool": "done", "args": {"summary": "R2"}},
                {"tool": "done", "args": {"summary": "R3 po podpowiedzi"}},
            ])
            judge_d = _ScriptedDriver("judge", [
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 4, "summary": "Źle", "issues": ["ten sam błąd"]}},
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 4, "summary": "Źle", "issues": ["ten sam błąd"]}},
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": True, "score": 10, "summary": "Super", "issues": [], "tests_passed": True}},
            ])
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=_quiet)
            res = run_dual_task(
                dev_driver=dev_d, judge_driver=judge_d, dev_sandbox=sb, judge_sandbox=sb,
                task="Test podpowiedzi", max_rounds=0, dev_max_steps=4, judge_max_steps=4,
                logger=h.RunLogger(root / "s2.log"),
                helpers=_dual_helpers(pause_fn=lambda *_a: "Użyj a ** b"),
                echo=_quiet, until_approved=True, max_stagnation_rounds=2,
            )
            self.assertEqual(res.status, "approved")
            self.assertEqual(len(res.rounds), 3)
            self.assertIn("Użyj a ** b", dev_d.prompts[2])

    def test_endless_loop_respects_max_duration_budget(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_d = _ScriptedDriver("dev", [{"tool": "done", "args": {"summary": "R1"}}])
            judge_d = _ScriptedDriver("judge", [
                {"tool": "run_command", "args": {"command": "python -c \"print(1)\""}},
                {"tool": "verdict", "args": {"approved": False, "score": 5, "summary": "Dalej", "issues": ["a"]}},
            ])
            sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=_quiet)
            res = run_dual_task(
                dev_driver=dev_d, judge_driver=judge_d, dev_sandbox=sb, judge_sandbox=sb,
                task="Test budżetu czasu", max_rounds=0, dev_max_steps=4, judge_max_steps=4,
                logger=h.RunLogger(root / "b.log"), helpers=_dual_helpers(),
                echo=_quiet, until_approved=True, max_duration_s=0.0001,
            )
            self.assertEqual(res.status, "budget")


class TestGitAutoCommitter(unittest.TestCase):
    def test_branch_sensitive_skip_polish_filename_and_secret_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            (root / "init.txt").write_text("start\n", encoding="utf-8")
            subprocess.run(["git", "add", "init.txt"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=str(root), check=True, capture_output=True)

            # Tworzymy pliki bezpieczne (w tym z polskimi znakami) + pliki wrażliwe
            (root / "app.py").write_text("print('ok')\n", encoding="utf-8")
            (root / "założenia.py").write_text("X = 42\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=super_secret_123\n", encoding="utf-8")
            (root / "private.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")

            # Przechowujemy log audytu poza repo, aby nie zaśmiecał git status
            with tempfile.TemporaryDirectory() as td_state:
                audit_log = AuditLogger(Path(td_state) / "audit.jsonl")
                cm = GitAutoCommitter(root, enabled=True, branch="harness/dev-stage", audit_logger=audit_log, echo=_quiet)
                rec = cm.commit_stage(
                    stage="dev-round-1",
                    summary="Dodano obsługę klucza ghp_123456789012345678901234567890123456",
                    details=["Zmieniono app.py"],
                )
                self.assertIsNotNone(rec)
                self.assertEqual(cm.current_branch(), "harness/dev-stage")
                self.assertIn("app.py", rec.files)
                self.assertIn("założenia.py", rec.files)
                self.assertIn(".env", rec.skipped_sensitive)
                self.assertIn("private.key", rec.skipped_sensitive)
                self.assertNotIn("ghp_123456789012345678901234567890123456", rec.message)

                tracked = subprocess.run(["git", "ls-files"], cwd=str(root), check=True, capture_output=True, text=True).stdout.splitlines()
                self.assertNotIn(".env", tracked)
                self.assertNotIn("private.key", tracked)

                # Sprawdź log audytu
                entries = audit_log.load(limit=10)
                self.assertTrue(any(e.get("event") == "auto_commit" and e.get("stage") == "dev-round-1" for e in entries))

                # Brak nowych zmian bezpiecznych: allow_empty=False -> None; allow_empty=True -> milestone commit (0 plików)
                self.assertIsNone(cm.commit_stage("noop", "nic nowego", allow_empty=False))
                milestone = cm.commit_stage("verified-round-1", "APPROVED (10/10)", prefix="feat", allow_empty=True)
                self.assertIsNotNone(milestone)
                self.assertEqual(milestone.files, [])
                self.assertIn("verified-round-1", cm.format_history())

    def test_handles_non_git_directory_and_disabled_mode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("1\n", encoding="utf-8")
            msgs: list[str] = []
            cm = GitAutoCommitter(root, enabled=True, echo=msgs.append)
            self.assertFalse(cm.is_git_repo())
            self.assertIsNone(cm.commit_stage("s1", "sum"))
            self.assertIsNone(cm.commit_stage("s2", "sum"))
            # Ostrzeżenie o braku repo powinno pojawić się tylko raz
            self.assertEqual(len(msgs), 1)

            cm_off = GitAutoCommitter(root, enabled=False, echo=msgs.append)
            self.assertIsNone(cm_off.commit_stage("s3", "sum"))


class TestComplianceAndConfigV410(unittest.TestCase):
    def test_classify_license_permissive_vs_restrictive(self):
        self.assertEqual(classify_license("Apache-2.0", []), "commercial-free")
        self.assertEqual(classify_license("MIT AND PSF-2.0", []), "commercial-free")
        self.assertEqual(classify_license("", ["License :: OSI Approved :: BSD License"]), "commercial-free")
        self.assertEqual(classify_license("GPL-3.0-only", []), "review")
        self.assertEqual(classify_license("AGPL-3.0", []), "review")
        self.assertEqual(classify_license("LGPL-2.1", []), "review")
        self.assertEqual(classify_license("SSPL-1.0", []), "review")
        self.assertEqual(classify_license("", []), "unknown")

    def test_repo_compliance_audit_passes_100_percent(self):
        audit = run_compliance_audit(REPO_ROOT)
        self.assertTrue(audit["all_commercial_free"], audit)
        self.assertEqual(audit["dangerous_calls"], [])
        self.assertEqual(audit["unexpected_imports"], [])
        self.assertEqual(audit["review_packages"], [])
        self.assertEqual(audit["third_party_imports"], {"playwright": ["harness/driver.py"]})

        report = format_compliance_report(audit)
        self.assertIn("WERDYKT COMPLIANCE: PASS", report)
        self.assertIn("127.0.0.1", report)
        self.assertIn("playwright", report)

    def test_cli_compliance_audit_exits_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = h.main(["--compliance-audit"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("AUDYT COMPLIANCE", out)
        self.assertIn("PASS", out)

    def test_config_schema_and_cli_parser_support_v410_options(self):
        with tempfile.TemporaryDirectory() as td:
            store = project_config_store(Path(td))
            store.set_value("until_approved", "true")
            store.set_value("max_rounds", "0")
            store.set_value("max_stagnation_rounds", "4")
            store.set_value("loop_cooldown_seconds", "2.5")
            store.set_value("auto_commit", "true")
            store.set_value("auto_commit_branch", "harness/feature")
            store.set_value("acceptance_criteria", '["AC-1: testy przechodzą", "AC-2: brak błędów"]')

            resolved = resolve_effective_settings(project_cfg=store.load())
            self.assertTrue(resolved.values["until_approved"])
            self.assertEqual(resolved.values["max_rounds"], 0)
            self.assertEqual(resolved.values["max_stagnation_rounds"], 4)
            self.assertEqual(resolved.values["loop_cooldown_seconds"], 2.5)
            self.assertTrue(resolved.values["auto_commit"])
            self.assertEqual(resolved.values["auto_commit_branch"], "harness/feature")
            self.assertEqual(len(resolved.values["acceptance_criteria"]), 2)

        parser = h.build_arg_parser()
        ns = parser.parse_args([
            ".", "--dual", "--until-approved", "--max-rounds", "0",
            "--max-stagnation-rounds", "5", "--loop-cooldown", "2.0",
            "--criteria", "Cel 1", "--criteria", "Cel 2",
            "--criteria-file", "CRITERIA.md",
            "--auto-commit", "--auto-commit-branch", "harness/work",
        ])
        self.assertTrue(ns.until_approved)
        self.assertEqual(ns.max_rounds, 0)
        self.assertEqual(ns.max_stagnation_rounds, 5)
        self.assertEqual(ns.loop_cooldown, 2.0)
        self.assertEqual(ns.criteria, ["Cel 1", "Cel 2"])
        self.assertEqual(ns.criteria_file, Path("CRITERIA.md"))
        self.assertTrue(ns.auto_commit)
        self.assertEqual(ns.auto_commit_branch, "harness/work")

    def test_compliance_report_covers_licenses_and_loopback_runtime(self):
        report = run_compliance_audit(REPO_ROOT)
        txt = format_compliance_report(report)
        for needle in (
            "PSF-2.0", "Apache-2.0", "MIT", "127.0.0.1",
            "--cmd-policy strict", "WERDYKT COMPLIANCE: PASS",
        ):
            self.assertIn(needle, txt, f"Brak sekcji/terminu '{needle}' w raporcie compliance")


if __name__ == "__main__":
    unittest.main()
