"""v3.0.0 — Tryb Dual-Chat (Developer + niezależny Sędzia/Tester na 2 kartach CDP).

Architektura:
- Chat 1 (DEVELOPER): implementuje zmianę / poprawkę i uruchamia własną weryfikację.
- Chat 2 (JUDGE / TESTER): niezależnie przegląda diff i zmodyfikowane pliki, pisze własne
  testy obok kodu (PowerShell *.Tests.ps1 / test_*.ps1 oraz/lub Python test_*.py, C#, JS),
  uruchamia je przez run_command (PowerShell + środowisko Python) i wydaje strukturalny
  werdykt przez narzędzie `verdict`.
- Jeśli Sędzia odrzuci rozwiązanie (`approved: false`), jego uwagi, lista napisanych testów
  i logi błędów wracają do Developera na kolejną rundę poprawkową (aż do `approved: true`
  albo wyczerpania `--max-rounds`).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from harness import __version__
from harness.context_guard import ContextWindowMonitor, StuckDetector
from harness.git_auto import CommitRecord, GitAutoCommitter
from harness.languages import find_working_powershell
from harness.payload import estimate_tokens, truncate_output
from harness.security import redact_secrets
from harness.stats import StatsStore, TaskMetrics

# ==============================================================================
# 0. PRESETY KONFIGURACJI DUAL-CHAT (dual_presets.json + domyślny fallback)
# ==============================================================================

DEFAULT_DUAL_PRESETS_FILE = Path(__file__).resolve().parent.parent / "dual_presets.json"

DEFAULT_DUAL_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek-dual": {
        "description": "2 osobne nowe karty w DeepSeek (Developer=deepseek + Sędzia/Tester=deepseek)",
        "dev_profile": "deepseek",
        "judge_profile": "deepseek",
        "tab_mode": "new",
        "prompt_style": "standard",
        "max_rounds": 3,
    },
    "qwen-dual": {
        "description": "2 osobne nowe karty w hostowanym Qwen 3.8 (Developer=qwen + Sędzia/Tester=qwen, kompaktowy prompt)",
        "dev_profile": "qwen",
        "judge_profile": "qwen",
        "tab_mode": "new",
        "prompt_style": "compact",
        "max_rounds": 3,
    },
    "openwebui-dual": {
        "description": "2 osobne nowe karty w Open WebUI Docker (Developer=openwebui + Sędzia/Tester=openwebui)",
        "dev_profile": "openwebui",
        "judge_profile": "openwebui",
        "tab_mode": "new",
        "prompt_style": "compact",
        "max_rounds": 3,
    },
    "deepseek-gemini": {
        "description": "DeepSeek jako Developer + Google Gemini jako niezależny Sędzia/Tester",
        "dev_profile": "deepseek",
        "judge_profile": "gemini",
        "tab_mode": "new",
        "prompt_style": "standard",
        "max_rounds": 3,
    },
    "qwen-gemini": {
        "description": "Lokalny Qwen jako Developer + Google Gemini jako niezależny Sędzia/Tester",
        "dev_profile": "qwen",
        "judge_profile": "gemini",
        "tab_mode": "new",
        "prompt_style": "compact",
        "max_rounds": 3,
    },
    "gemini-dual": {
        "description": "2 osobne nowe karty w Google Gemini (Developer=gemini + Sędzia/Tester=gemini)",
        "dev_profile": "gemini",
        "judge_profile": "gemini",
        "tab_mode": "new",
        "prompt_style": "standard",
        "max_rounds": 3,
    },
}


def load_dual_presets(path: Path | None = DEFAULT_DUAL_PRESETS_FILE) -> dict[str, dict[str, Any]]:
    """Ładuje presety Dual-Chat (wbudowane domyślne nadpisane wpisami z dual_presets.json)."""
    presets = {k: dict(v) for k, v in DEFAULT_DUAL_PRESETS.items()}
    if path is None or not Path(path).is_file():
        return presets
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Niepoprawny plik presetów Dual-Chat {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: oczekiwano obiektu JSON")
    for name, cfg in raw.items():
        if name.startswith("_"):
            continue
        if not isinstance(cfg, dict):
            raise ValueError(f"{path}: preset '{name}' musi być obiektem JSON")
        merged = dict(presets.get(name, {}))
        merged.update({k: v for k, v in cfg.items() if not k.startswith("_")})
        presets[name] = merged
    return presets


def format_dual_presets(presets: dict[str, dict[str, Any]]) -> str:
    lines = [f"=== PRESETY DUAL-CHAT v{__version__} (dual_presets.json) ==="]
    for name, p in sorted(presets.items()):
        dev = p.get("dev_profile", "?")
        judge = p.get("judge_profile", "?")
        tmode = p.get("tab_mode", "auto")
        style = p.get("prompt_style", "standard")
        desc = p.get("description", "")
        lines.append(f"  {name:16} | DEV={dev:9} JUDGE={judge:9} | tabs={tmode:4} | prompt={style:8} | {desc}")
    lines.append("\nUżycie: .\\harness.ps1 dual <projekt> --preset deepseek-dual [--pick-tabs | --dev-tab 1 --judge-tab 2]")
    return "\n".join(lines)

# ==============================================================================
# 1. STRAŻNIK PLIKÓW TESTOWYCH SĘDZIEGO (Sędzia pisze testy, nie kod produkcyjny)
# ==============================================================================

_TEST_FILE_PATTERNS: list[re.Pattern[str]] = [
    # PowerShell
    re.compile(r"(?i)^(?:tests?/|spec/)?.*\.tests\.ps1$"),
    re.compile(r"(?i)^(?:tests?/|spec/)?(?:test_|verify_|check_).*\.ps1$"),
    re.compile(r"(?i)^(?:tests?/|spec/)?.*(?:_test|_tests|_verify)\.ps1$"),
    re.compile(r"(?i)^tests?/.*\.ps1$"),
    # Python
    re.compile(r"(?i)^(?:tests?/)?test_.*\.py$"),
    re.compile(r"(?i)^(?:tests?/)?.*_test\.py$"),
    re.compile(r"(?i)^tests?/.*\.py$"),
    re.compile(r"(?i)^conftest\.py$"),
    # C# / .NET
    re.compile(r"(?i)^(?:.*tests?/.*|.*test[s]?\.cs|.*spec[s]?\.cs)$"),
    # JS / TS
    re.compile(r"(?i)^(?:tests?/|__tests__/)?(?:test_.*|.*\.(?:test|spec))\.(?:js|mjs|cjs|ts|tsx|jsx)$"),
    re.compile(r"(?i)^(?:tests?/|__tests__/)\S+\.(?:js|mjs|cjs|ts|tsx|jsx)$"),
]


def is_judge_test_path(rel_path: str) -> bool:
    """Zwraca True, jeśli ścieżka wygląda na plik testowy/weryfikacyjny, który Sędzia może tworzyć/edytować."""
    norm = str(rel_path or "").replace("\\", "/").lstrip("./")
    if not norm:
        return False
    return any(rx.match(norm) for rx in _TEST_FILE_PATTERNS)


def make_judge_write_guard(allow_all_writes: bool = False) -> Callable[[str], str | None] | None:
    """Zwraca strażnika zapisu dla Sędziego (blokuje modyfikację kodu produkcyjnego, dopuszcza pliki testowe)."""
    if allow_all_writes:
        return None

    def _guard(rel_path: str) -> str | None:
        if is_judge_test_path(rel_path):
            return None
        return (
            f"Sędzia/Tester w trybie nadzorczym może tworzyć/edytować wyłącznie pliki testowe "
            f"(np. test_*.ps1, *.Tests.ps1, test_*.py, tests/*), a nie plik produkcyjny '{rel_path}'. "
            f"Opisz problem Developerowi w narzędziu verdict(approved=false, issues=[...])."
        )

    return _guard


# ==============================================================================
# 2. PROMPTY SYSTEMOWE SĘDZIEGO (STANDARD I COMPACT)
# ==============================================================================

JUDGE_SYSTEM_PROMPT = """Jesteś niezależnym SĘDZIĄ, RECENZENTEM KODU i TESTEREM (Chat 2).
Nadzorujesz pracę drugiego agenta (Developera) w tym samym katalogu projektu.
Twoim zadaniem jest KRYTYCZNIE sprawdzić zmiany Developera, napisać obok kodu niezależne testy
(w PowerShell i/lub Pythonie — albo w języku projektu), uruchomić je przez `run_command` i wydać
uczciwy, oparty na dowodach werdykt.

ŚRODOWISKO (PowerShell + Python + wykryte narzędzia):
{environment}
{extra_env}

DOSTĘPNE NARZĘDZIA (pole "args"):
1. list_files       {"path": ".", "max_depth": 3, "file_glob": "*.ps1"}
2. repo_map         {"path": ".", "max_files": 40}
3. outline_file     {"path": "plik"}
4. search_text      {"pattern": "regex", "path": ".", "ignore_case": false, "context_lines": 1}
5. read_file        {"path": "plik", "start_line": 1, "end_line": 250}
6. read_files       {"paths": ["plik1", "plik2"], "max_lines_per_file": 120}
7. get_diff         {"path": "."}
8. write_file       {"path": "test_judge.ps1", "content": "..."}  (TYLKO pliki testowe: test_*.ps1, *.Tests.ps1, test_*.py, tests/*)
9. replace_in_file  {"path": "test_judge.py", "old_str": "...", "new_str": "..."}
10. replace_lines   {"path": "test_judge.py", "start_line": 5, "end_line": 8, "new_str": "..."}
11. run_command     {"command": "powershell -NoProfile -NonInteractive -File test_judge.ps1", "timeout": 60}
                    (lub np. "python -m unittest discover -v", "dotnet test --nologo", "node test_calc.mjs")
12. verdict         {"approved": true, "score": 10, "summary": "krótki raport z testów", "issues": [], "remaining_improvements": [], "tests_written": ["test_judge.ps1", "test_judge.py"], "tests_passed": true, "criteria_results": [{"id": "AC-1", "passed": true, "evidence": "test_judge.py::test_x -> OK (exit 0)"}]}

FORMAT ODPOWIEDZI (BEZWZGLĘDNY):
- Każda odpowiedź to DOKŁADNIE JEDEN blok ```json z JEDNYM obiektem {"tool": "...", "args": {...}} — zero tekstu poza blokiem.
- Wszystkie uwagi i uzasadnienie umieszczaj WYŁĄCZNIE w argumentach `verdict`.

ZASADY PRACY SĘDZIEGO:
- NIE ufaj na słowo podsumowaniu Developera — przeczytaj zmodyfikowane pliki i sprawdź przypadki brzegowe (0, wartości ujemne, puste wejście, błędy, zgodność z wymaganiami).
- Napisz lub rozszerz niezależny plik testowy obok kodu (np. `test_judge.ps1` w PowerShell i/lub `test_judge.py` w Pythonie) i URUCHOM go przez `run_command`.
- Jeśli podano KRYTERIA AKCEPTACJI (AC-1..AC-N), przetestuj KAŻDE z nich i zwróć dokładną listę `criteria_results` z dowodem (`evidence`) z uruchomionych testów.
- Jeśli widzisz jeszcze cokolwiek do poprawy, wpisz to w `issues` / `remaining_improvements` i zwróć `"approved": false`.
- NIE modyfikuj kodu produkcyjnego Developera — jeśli znajdziesz błąd, zwróć `verdict` z `"approved": false` i konkretną listą `"issues"` (z dokładną ścieżką, linią i wynikiem nieudanego testu).
- Wywołaj `verdict` z `"approved": true` WYŁĄCZNIE wtedy, gdy wszystkie uruchomione przez Ciebie testy przeszły z `exit_code == 0`, WSZYSTKIE kryteria akceptacji mają `passed: true` i `remaining_improvements` jest puste (`[]`).
"""

JUDGE_COMPACT_SYSTEM_PROMPT = """Jesteś niezależnym SĘDZIĄ i TESTEREM (Chat 2). Sprawdzasz zmiany Developera, piszesz obok testy (PowerShell test_*.ps1 / *.Tests.ps1 i/lub Python test_*.py), uruchamiasz je przez run_command i wydajesz werdykt.
ŚRODOWISKO:
{environment}
{extra_env}
NARZĘDZIA: list_files | repo_map | outline_file | search_text | read_file | read_files | get_diff | write_file(tylko pliki testowe) | replace_in_file(tylko testy) | replace_lines(tylko testy) | run_command(command,timeout) | verdict(approved,score,summary,issues,remaining_improvements,tests_written,tests_passed,criteria_results)
FORMAT: WYŁĄCZNIE 1 blok ```json z {"tool":"...","args":{...}}, zero tekstu poza blokiem.
ZASADY: czytaj kod i przypadki brzegowe; napisz niezależny test obok kodu i uruchom go przez run_command; zweryfikuj każde kryterium AC-1..AC-N z dowodem w criteria_results; NIE poprawiaj kodu produkcyjnego — zgłoś błędy w verdict(approved=false, issues=[...]); approved=true TYLKO po testach z exit_code 0, wszystkich AC passed=true i pustym remaining_improvements.
"""

JUDGE_PROTOCOL_REMINDER = (
    "Odpowiedz DOKŁADNIE jednym blokiem ```json z jednym obiektem "
    "{\"tool\": \"...\", \"args\": {...}} — bez tekstu poza blokiem; "
    "werdykt końcowy wydaj przez narzędzie `verdict`."
)


def describe_dual_runtimes(sandbox: Any) -> str:
    """Opisuje jednocześnie dostępność PowerShell oraz Pythona dla środowiska Dual-Chat."""
    bits: list[str] = []
    ps_bin = find_working_powershell()
    if ps_bin and getattr(sandbox, "allow_pwsh", False):
        bits.append(
            f"- PowerShell (aktywny): `{ps_bin} -NoProfile -NonInteractive -File <test_judge.ps1>` "
            "lub `Invoke-Pester -Output Detailed`."
        )
    elif ps_bin:
        bits.append(f"- PowerShell wykryty ({ps_bin}), ale --allow-pwsh jest wyłączone.")
    py = getattr(sandbox, "project_python", None)
    if py:
        bits.append(f"- Środowisko Python (dla tej roli): `{py}` (w `run_command` użyj po prostu `python -m unittest ...` lub `python -m pytest ...`).")
    else:
        bits.append("- Środowisko Python: systemowy `python` z PATH (`python -m unittest discover -v`).")
    return "\n".join(bits)


def build_judge_system_prompt(sandbox: Any, style: str = "standard", judge_test_only: bool = True) -> str:
    template = JUDGE_COMPACT_SYSTEM_PROMPT if style == "compact" else JUDGE_SYSTEM_PROMPT
    env_lines = "\n".join(sandbox.describe_environment())
    extra = describe_dual_runtimes(sandbox)
    if not judge_test_only:
        extra += "\n- Tryb --judge-can-edit-all: Sędzia może wyjątkowo edytować również pliki poza testami."
    prompt = template.replace("{environment}", env_lines).replace("{extra_env}", extra)
    ctx_block = sandbox.render_project_context() if hasattr(sandbox, "render_project_context") else ""
    if ctx_block:
        prompt = f"{prompt.rstrip()}\n\n{ctx_block}\n"
    return prompt


# ==============================================================================
# 2B. KRYTERIA AKCEPTACJI (ZAŁOŻENIA, KTÓRE TESTY MUSZĄ POTWIERDZIĆ W DZIAŁANIU)
# ==============================================================================

_CRITERION_PREFIX_RX = re.compile(r"^\s*(?:[-*+]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*)")
_CUSTOM_ID_RX = re.compile(r"^\s*(AC-\d+)\s*[:\-]\s*(.+)$", re.IGNORECASE)


@dataclass(frozen=True)
class AcceptanceCriterion:
    """Jedno mierzalne założenie (cel), które testy Sędziego muszą potwierdzić."""

    id: str
    description: str


def parse_criteria_text(text: str) -> list[AcceptanceCriterion]:
    """Parsuje listę założeń z tekstu / checklisty Markdown (`- [ ] ...`, `1. ...`, `AC-1: ...`)."""
    out: list[AcceptanceCriterion] = []
    seen: set[str] = set()
    next_num = 1
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("<!--"):
            continue
        cleaned = _CRITERION_PREFIX_RX.sub("", line).strip()
        if not cleaned:
            continue
        m_id = _CUSTOM_ID_RX.match(cleaned)
        if m_id:
            cid = m_id.group(1).upper()
            desc = m_id.group(2).strip()
        else:
            cid = f"AC-{next_num}"
            desc = cleaned
        if not desc or desc.lower() in seen:
            continue
        seen.add(desc.lower())
        while any(c.id == cid for c in out):
            next_num += 1
            cid = f"AC-{next_num}"
        out.append(AcceptanceCriterion(id=cid, description=desc))
        next_num += 1
    return out


def load_acceptance_criteria(
    cli_criteria: list[str] | None = None,
    criteria_file: Path | None = None,
    config_criteria: list[str] | None = None,
    workspace: Path | None = None,
) -> list[AcceptanceCriterion]:
    """Ładuje założenia z CLI (--criteria), pliku (--criteria-file), konfiguracji oraz CRITERIA.md w workspace."""
    raw_lines: list[str] = []
    if workspace is not None:
        ws = Path(workspace).resolve()
        for fname in (".harness-criteria.md", "CRITERIA.md"):
            cand = ws / fname
            if cand.is_file():
                try:
                    raw_lines.extend(cand.read_text(encoding="utf-8-sig").splitlines())
                    break
                except OSError:
                    pass
    for item in (config_criteria or ()):
        if str(item).strip():
            raw_lines.append(str(item).strip())
    if criteria_file is not None:
        p = Path(criteria_file)
        if not p.is_file():
            raise ValueError(f"Plik --criteria-file nie istnieje: {p}")
        raw_lines.extend(p.read_text(encoding="utf-8-sig").splitlines())
    for item in (cli_criteria or ()):
        if str(item).strip():
            raw_lines.append(str(item).strip())
    return parse_criteria_text("\n".join(raw_lines))


def format_criteria_checklist(criteria: list[AcceptanceCriterion]) -> str:
    """Formatuje ponumerowaną checklistę założeń wstrzykiwaną do promptów Developera i Sędziego."""
    if not criteria:
        return ""
    lines = ["KRYTERIA AKCEPTACJI (WSZYSTKIE MUSZĄ ZOSTAĆ POTWIERDZONE PRZEZ TESTY):"]
    for c in criteria:
        lines.append(f"  - [{c.id}] {c.description}")
    return "\n".join(lines)


# ==============================================================================
# 3. MODELE WYNIKÓW DUAL-CHAT
# ==============================================================================


@dataclass
class JudgeVerdict:
    approved: bool
    score: int = 0
    summary: str = ""
    issues: list[str] = field(default_factory=list)
    remaining_improvements: list[str] = field(default_factory=list)
    tests_written: list[str] = field(default_factory=list)
    tests_passed: bool = False
    criteria_results: list[dict[str, Any]] = field(default_factory=list)
    status: str = "verdict"   # verdict | aborted | limit | budget | error
    last_cmd_output: str = ""

    def format_feedback_for_dev(self, round_num: int, criteria: list[AcceptanceCriterion] | None = None) -> str:
        lines = [
            f"FEEDBACK OD SĘDZIEGO / TESTERA (po rundzie {round_num}) — ZMIANY WYMAGAJĄ POPRAWY:",
            f"Ocena: {self.score}/10 | Testy Sędziego przeszły: {'TAK' if self.tests_passed else 'NIE'}",
            f"Podsumowanie Sędziego: {self.summary}",
        ]
        if self.issues:
            lines.append("\nZgłoszone problemy do naprawienia:")
            for i, iss in enumerate(self.issues, 1):
                lines.append(f"  {i}. {iss}")
        if self.remaining_improvements:
            lines.append("\nPozostałe usprawnienia wymagane przez Sędziego (przed finalnym zatwierdzeniem):")
            for i, imp in enumerate(self.remaining_improvements, 1):
                lines.append(f"  {i}. {imp}")
        if criteria:
            by_id = {str(r.get("id") or "").upper(): r for r in self.criteria_results}
            failed_ac: list[str] = []
            for c in criteria:
                rec = by_id.get(c.id.upper())
                if not rec or not rec.get("passed"):
                    ev = str(rec.get("evidence") or "brak potwierdzenia testem") if rec else "niezweryfikowane"
                    failed_ac.append(f"  - [{c.id}] {c.description} -> {ev}")
            if failed_ac:
                lines.append("\nNiespełnione lub niepotwierdzone kryteria akceptacji:")
                lines.extend(failed_ac)
        if self.tests_written:
            lines.append("\nTesty napisane przez Sędziego w workspace (uruchom je i spraw, aby przeszły!):")
            for t in self.tests_written:
                lines.append(f"  - {t}")
        if self.last_cmd_output:
            lines.append(f"\nOstatni log z uruchomienia testów Sędziego:\n{truncate_output(self.last_cmd_output, 2500)}")
        lines.append(
            "\nNapraw wszystkie zgłoszone błędy i niespełnione kryteria w kodzie, uruchom testy (w tym testy Sędziego) "
            "przez run_command i wywołaj `done` dopiero, gdy wszystko przejdzie z exit_code 0."
        )
        return "\n".join(lines)


@dataclass
class DualRoundRecord:
    round_num: int
    dev_status: str
    dev_summary: str
    dev_metrics: TaskMetrics
    diff_snapshot: str
    judge_verdict: JudgeVerdict | None = None
    judge_metrics: TaskMetrics | None = None
    dev_commit: CommitRecord | None = None
    judge_commit: CommitRecord | None = None


@dataclass
class DualRunResult:
    status: str  # approved | rejected | aborted | limit | budget | stagnated
    dev_profile: str
    judge_profile: str
    workspace: str
    task: str
    rounds: list[DualRoundRecord]
    total_duration_s: float
    report_path: Path | None = None
    until_approved: bool = False
    criteria: list[AcceptanceCriterion] = field(default_factory=list)
    auto_commits: list[CommitRecord] = field(default_factory=list)

    @property
    def final_verdict(self) -> JudgeVerdict | None:
        for r in reversed(self.rounds):
            if r.judge_verdict is not None:
                return r.judge_verdict
        return None

    def format_summary(self) -> str:
        fv = self.final_verdict
        dev_turns = sum(r.dev_metrics.turns for r in self.rounds)
        judge_turns = sum(r.judge_metrics.turns for r in self.rounds if r.judge_metrics)
        mode_tag = " | TRYB: --until-approved" if self.until_approved else ""
        lines = [
            f"================ PODSUMOWANIE DUAL-CHAT (v{__version__}) ================",
            f"Status:    {self.status.upper()} | Rundy: {len(self.rounds)} | Czas łączny: {self.total_duration_s:.1f}s{mode_tag}",
            f"Developer: {self.dev_profile} (tury: {dev_turns}) | Sędzia/Tester: {self.judge_profile} (tury: {judge_turns})",
            f"Workspace: {self.workspace}",
        ]
        if fv is not None:
            lines.append(f"Werdykt:   {'ZATWIERDZONO' if fv.approved else 'ODRZUCONO'} (ocena: {fv.score}/10, testy OK: {fv.tests_passed})")
            if fv.tests_written:
                lines.append(f"Testy Sędziego: {', '.join(fv.tests_written)}")
            lines.append(f"Opinia:    {fv.summary}")
            for i, iss in enumerate(fv.issues, 1):
                lines.append(f"  [ISSUE {i}] {iss}")
            for i, imp in enumerate(fv.remaining_improvements, 1):
                lines.append(f"  [DO POPRAWY {i}] {imp}")
        if self.criteria and fv is not None:
            by_id = {str(r.get("id") or "").upper(): r for r in fv.criteria_results}
            lines.append(f"Kryteria akceptacji ({len(self.criteria)}):")
            for c in self.criteria:
                rec = by_id.get(c.id.upper())
                st = "PASS" if (rec and rec.get("passed")) else "FAIL"
                ev = f" — {rec.get('evidence')}" if (rec and rec.get("evidence")) else ""
                lines.append(f"  [{st}] {c.id}: {c.description}{ev}")
        if self.auto_commits:
            lines.append(f"Auto-commity Git ({len(self.auto_commits)}):")
            for cm in self.auto_commits:
                lines.append(f"  {cm.sha} | {cm.stage} | {cm.message}")
        if self.report_path:
            lines.append(f"Raport MD: {self.report_path}")
        lines.append("===============================================================")
        return "\n".join(lines)

    def export_markdown_report(self, out_path: Path) -> Path:
        lines = [
            "# Raport sesji Dual-Chat (Developer + Sędzia/Tester)",
            "",
            f"- **Status:** `{self.status.upper()}`",
            f"- **Tryb pętli:** `{'--until-approved (do pełnego zatwierdzenia)' if self.until_approved else 'limit rund'}`",
            f"- **Developer (Chat 1):** `{self.dev_profile}`",
            f"- **Sędzia/Tester (Chat 2):** `{self.judge_profile}`",
            f"- **Workspace:** `{self.workspace}`",
            f"- **Liczba rund:** {len(self.rounds)}",
            f"- **Czas łączny:** {self.total_duration_s:.1f} s",
            "",
            "## Zadanie użytkownika",
            "",
            "```text",
            self.task,
            "```",
            "",
        ]
        if self.criteria:
            fv = self.final_verdict
            by_id = {str(r.get("id") or "").upper(): r for r in (fv.criteria_results if fv else [])}
            lines.append("## Macierz weryfikacji kryteriów akceptacji")
            lines.append("")
            lines.append("| ID | Założenie | Status | Dowód z testów |")
            lines.append("|---|---|---|---|")
            for c in self.criteria:
                rec = by_id.get(c.id.upper())
                st = "PASS" if (rec and rec.get("passed")) else "FAIL"
                ev = str((rec or {}).get("evidence") or "(brak dowodu)").replace("|", "\\|")
                desc = c.description.replace("|", "\\|")
                lines.append(f"| `{c.id}` | {desc} | **{st}** | {ev} |")
            lines.append("")
        if self.auto_commits:
            lines.append("## Automatyczne commity Git (zapisane etapy)")
            lines.append("")
            lines.append("| Etap | Commit | Pliki | Komunikat |")
            lines.append("|---|---|---|---|")
            for cm in self.auto_commits:
                msg = cm.message.replace("|", "\\|")
                lines.append(f"| `{cm.stage}` | `{cm.sha}` | {len(cm.files)} | {msg} |")
            lines.append("")
        for r in self.rounds:
            lines.append(f"## Runda {r.round_num}")
            lines.append("")
            lines.append(f"### Developer (`{self.dev_profile}`) — status: `{r.dev_status}`, tury: {r.dev_metrics.turns}")
            lines.append("")
            lines.append(r.dev_summary or "(brak podsumowania)")
            lines.append("")
            if r.diff_snapshot.strip():
                clean_diff, _ = redact_secrets(r.diff_snapshot)
                lines.append("<details><summary>Diff zmian Developera</summary>")
                lines.append("")
                lines.append("```diff")
                lines.append(truncate_output(clean_diff, 8000))
                lines.append("```")
                lines.append("</details>")
                lines.append("")
            if r.judge_verdict is not None:
                jv = r.judge_verdict
                jturns = r.judge_metrics.turns if r.judge_metrics else 0
                lines.append(
                    f"### Sędzia/Tester (`{self.judge_profile}`) — "
                    f"{'APPROVED' if jv.approved else 'REJECTED'} ({jv.score}/10), tury: {jturns}"
                )
                lines.append("")
                lines.append(jv.summary or "(brak opinii)")
                lines.append("")
                if jv.tests_written:
                    lines.append("**Napisane / sprawdzone testy:** " + ", ".join(f"`{t}`" for t in jv.tests_written))
                    lines.append("")
                if jv.issues:
                    lines.append("**Zgłoszone usterki:**")
                    for iss in jv.issues:
                        lines.append(f"- {iss}")
                    lines.append("")
                if jv.remaining_improvements:
                    lines.append("**Pozostałe elementy do poprawy:**")
                    for imp in jv.remaining_improvements:
                        lines.append(f"- {imp}")
                    lines.append("")

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        body, _ = redact_secrets("\n".join(lines))
        dest.write_text(body, encoding="utf-8")
        self.report_path = dest
        return dest


# ==============================================================================
# 4. PĘTLA SĘDZIEGO (CHAT 2) I ORKIESTRATOR DUAL-CHAT
# ==============================================================================


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"true", "1", "yes", "tak", "ok", "approved"}
    return bool(val)


def _coerce_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def _coerce_criteria_results(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip().upper()
        if not cid:
            continue
        out.append({
            "id": cid,
            "passed": _coerce_bool(item.get("passed", False)),
            "evidence": str(item.get("evidence") or "").strip(),
        })
    return out


def validate_criteria_verdict(
    verdict: JudgeVerdict,
    criteria: list[AcceptanceCriterion] | None,
) -> list[str]:
    """Sprawdza, czy werdykt spełnia WSZYSTKIE zdefiniowane założenia i nie zostawia otwartych usprawnień."""
    gaps: list[str] = []
    if verdict.remaining_improvements:
        gaps.append(
            "Sędzia nadal wskazuje elementy do poprawy (remaining_improvements): "
            + "; ".join(verdict.remaining_improvements[:5])
        )
    if verdict.issues:
        gaps.append("Lista issues nie jest pusta: " + "; ".join(verdict.issues[:5]))
    if not criteria:
        return gaps

    by_id = {str(r.get("id") or "").upper(): r for r in verdict.criteria_results}
    for c in criteria:
        rec = by_id.get(c.id.upper())
        if rec is None:
            gaps.append(f"Brak oceny kryterium {c.id} ({c.description}) w criteria_results.")
        elif not rec.get("passed"):
            ev = rec.get("evidence") or "niezaliczono"
            gaps.append(f"Kryterium {c.id} NIEPRZESZŁO ({c.description}): {ev}")
        elif not str(rec.get("evidence") or "").strip():
            gaps.append(f"Kryterium {c.id} ({c.description}) nie ma podanego dowodu z testów (pole 'evidence').")
    return gaps


def _coerce_verdict(args: dict[str, Any], raw_reply: str, tests_written_seen: list[str], had_passing_cmd: bool) -> JudgeVerdict:
    approved = _coerce_bool(args.get("approved", False))
    try:
        score = max(0, min(10, int(args.get("score", 8 if approved else 4))))
    except (TypeError, ValueError):
        score = 8 if approved else 4
    summary = str(args.get("summary") or raw_reply or "").strip()
    issues = _coerce_str_list(args.get("issues"))
    remaining = _coerce_str_list(args.get("remaining_improvements"))
    tw = _coerce_str_list(args.get("tests_written"))
    for seen in tests_written_seen:
        if seen not in tw:
            tw.append(seen)
    tests_passed = _coerce_bool(args.get("tests_passed", had_passing_cmd and approved))
    criteria_results = _coerce_criteria_results(args.get("criteria_results"))
    return JudgeVerdict(
        approved=approved,
        score=score,
        summary=summary,
        issues=issues,
        remaining_improvements=remaining,
        tests_written=tw,
        tests_passed=tests_passed,
        criteria_results=criteria_results,
        status="verdict",
    )


def _capture_workspace_diff(sandbox: Any) -> str:
    res = sandbox.get_diff(".")
    if res.get("ok") and res.get("source") == "git":
        parts = [p for p in ((res.get("status") or "").strip(), (res.get("diff") or "").strip()) if p]
        if parts:
            return "\n".join(parts)
    bm = getattr(sandbox, "backup_manager", None)
    if bm is not None:
        ud = bm.export_unified_diff()
        if ud.strip():
            return ud
    return "(brak wykrytego diffa — odczytaj pliki bezpośrednio przez read_file/list_files)"


def run_judge_task(
    driver: Any,
    sandbox: Any,
    review_prompt: str,
    first_turn_in_chat: bool,
    max_steps: int,
    logger: Any,
    helpers: dict[str, Any],
    judge_test_only: bool = True,
    input_func: Callable[[str], str] | None = None,
    echo: Callable[..., None] = print,
    on_reply: Callable[[], None] | None = None,
    metrics: TaskMetrics | None = None,
    max_tokens: int = 0,
    max_duration_s: float = 0.0,
    criteria: list[AcceptanceCriterion] | None = None,
) -> JudgeVerdict:
    """Pętla niezależnego Sędziego/Testera (Chat 2). Zwraca JudgeVerdict."""
    extract_actions = helpers["extract_actions"]
    normalize_action = helpers["normalize_action"]
    detect_transient_chat_error = helpers["detect_transient_chat_error"]
    format_tool_result = helpers["format_tool_result"]
    pause_for_hint = helpers["pause_for_hint"]
    max_protocol_errors = int(helpers.get("max_protocol_errors", 3))
    default_max_payload = int(helpers.get("max_payload_chars", 16000))

    started = time.monotonic()
    est_tokens_total = 0
    if first_turn_in_chat:
        style = getattr(getattr(driver, "cfg", None), "prompt_style", "standard") or "standard"
        sys_prompt = build_judge_system_prompt(sandbox, style=style, judge_test_only=judge_test_only)
        next_prompt = f"{sys_prompt}\nZLECENIE RECENZJI I TESTÓW:\n{review_prompt}"
    else:
        next_prompt = f"KOLEJNA RUNDA RECENZJI I TESTÓW:\n{review_prompt}\n\n{JUDGE_PROTOCOL_REMINDER}"
    logger.log("JUDGE TASK", review_prompt)

    def _finish(verdict: JudgeVerdict) -> JudgeVerdict:
        if metrics is not None:
            m_status = "done" if verdict.status == "verdict" else verdict.status
            metrics.finish(m_status, started_monotonic=started)
        return verdict

    step = 0
    protocol_errors = 0
    chat_error_retries = 0
    dirty = False               # Sędzia dopisał/zmienił test po ostatnim run_command
    ran_any_cmd = False
    had_passing_cmd = False
    verify_nudged = False
    criteria_nudged = False
    done_nudged = False
    tests_written_seen: list[str] = []
    last_cmd_output = ""
    stuck = StuckDetector()
    ctx_mon = ContextWindowMonitor(
        context_window_tokens=int(getattr(getattr(driver, "cfg", None), "context_window_tokens", 32000) or 32000)
    )

    while True:
        if max_tokens > 0 and est_tokens_total >= max_tokens:
            echo(f"[JUDGE BUDGET] Osiągnięto limit tokenów Sędziego ({est_tokens_total}/{max_tokens}).")
            return _finish(JudgeVerdict(approved=False, summary="Limit tokenów Sędziego.", status="budget", last_cmd_output=last_cmd_output))
        if max_duration_s > 0 and (time.monotonic() - started) >= max_duration_s:
            echo(f"[JUDGE BUDGET] Osiągnięto limit czasu Sędziego ({max_duration_s:.0f}s).")
            return _finish(JudgeVerdict(approved=False, summary="Limit czasu Sędziego.", status="budget", last_cmd_output=last_cmd_output))

        step += 1
        if step > max_steps:
            echo(f"[JUDGE STOP] Osiągnięto limit {max_steps} kroków Sędziego bez werdyktu.")
            logger.log("JUDGE STOP", "limit kroków")
            return _finish(JudgeVerdict(
                approved=False,
                summary=f"Sędzia osiągnął limit {max_steps} kroków bez wydania końcowego werdyktu.",
                issues=["Sędzia nie zdążył zakończyć weryfikacji — sprawdź logi."],
                tests_written=tests_written_seen,
                tests_passed=False,
                status="limit",
                last_cmd_output=last_cmd_output,
            ))

        ctx_badge = f" {ctx_mon.status_badge()}" if ctx_mon.used_tokens > 0 else ""
        echo(f"\n================ [JUDGE] KROK {step}/{max_steps}{ctx_badge} ================")
        logger.log(f"JUDGE STEP {step} PROMPT", next_prompt)
        try:
            t_send = time.monotonic()
            raw_reply, code_blocks = driver.send_and_receive(next_prompt)
            turn_elapsed = time.monotonic() - t_send
            reply_len = len(raw_reply or "") + sum(len(b or "") for b in (code_blocks or []))
            p_tok = estimate_tokens(next_prompt)
            r_tok = estimate_tokens("x" * reply_len) if reply_len else 0
            est_tokens_total += p_tok + r_tok
            ctx_mon.record_exchange(p_tok, r_tok)
            if metrics is not None:
                delay_w = float(getattr(driver, "last_delay_waited", 0.0) or 0.0)
                metrics.record_turn(
                    prompt=next_prompt,
                    reply_text=raw_reply,
                    code_blocks=code_blocks,
                    model_wait_s=max(0.0, turn_elapsed - delay_w),
                    delay_wait_s=delay_w,
                    retries=int(getattr(driver, "last_retries", 0) or 0),
                    payload_trimmed=bool(getattr(driver, "last_payload_trimmed", False)),
                )
            if on_reply is not None:
                on_reply()
            logger.log(f"JUDGE STEP {step} REPLY", raw_reply + "".join(f"\n[PRE]\n{b}" for b in code_blocks))

            actions = extract_actions(raw_reply, code_blocks)
            if not actions:
                transient_err = detect_transient_chat_error(raw_reply, code_blocks)
                cfg_obj = getattr(driver, "cfg", None)
                max_chat_retries = int(getattr(cfg_obj, "transport_retries", 1) or 0)
                if transient_err and chat_error_retries < max_chat_retries:
                    chat_error_retries += 1
                    if metrics is not None:
                        metrics.transport_retries += 1
                    backoff = float(getattr(cfg_obj, "retry_backoff_seconds", 3.0) or 0.0) * chat_error_retries
                    echo(f"[JUDGE WARN] Błąd web-chatu ({transient_err}). Ponawiam ({chat_error_retries}/{max_chat_retries}) za {backoff:.1f}s...")
                    if backoff > 0:
                        getattr(driver, "_sleep", time.sleep)(backoff)
                    continue
                chat_error_retries = 0
                protocol_errors += 1
                if metrics is not None:
                    metrics.protocol_errors += 1
                echo("[JUDGE WARN] Brak poprawnego bloku ```json z akcją Sędziego.")
                if protocol_errors >= max_protocol_errors:
                    return _finish(JudgeVerdict(
                        approved=False,
                        summary="Zbyt wiele błędów protokołu po stronie Sędziego.",
                        status="aborted",
                        tests_written=tests_written_seen,
                        last_cmd_output=last_cmd_output,
                    ))
                next_prompt = (
                    "BŁĄD PROTOKOŁU: odpowiedz jednym blokiem ```json z akcją (np. read_file, write_file, run_command albo verdict).\n"
                    + JUDGE_PROTOCOL_REMINDER
                )
                continue
            protocol_errors = 0
            chat_error_retries = 0

            tool, args, err = normalize_action(actions[0])
            if err:
                if metrics is not None:
                    metrics.protocol_errors += 1
                next_prompt = f"BŁĄD PROTOKOŁU: {err}\n{JUDGE_PROTOCOL_REMINDER}"
                continue
            note = ""
            if len(actions) > 1:
                note = f"UWAGA: odpowiedź zawierała {len(actions)} akcje — wykonano tylko pierwszą ({tool})."

            echo(f"[JUDGE -> {tool}] {json.dumps(args, ensure_ascii=False)[:300]}")

            # Jeśli Sędzia użył `done` zamiast `verdict`
            if tool == "done":
                if "approved" not in args and not done_nudged:
                    done_nudged = True
                    next_prompt = (
                        "Jesteś Sędzią — zamiast `done` użyj narzędzia `verdict` z polami: "
                        '{"tool": "verdict", "args": {"approved": true/false, "score": 0-10, "summary": "...", '
                        '"issues": [...], "tests_written": [...], "tests_passed": true/false}}.\n'
                        + JUDGE_PROTOCOL_REMINDER
                    )
                    continue
                tool = "verdict"

            if tool == "verdict":
                want_approve = _coerce_bool(args.get("approved", False))
                if want_approve and (dirty or not ran_any_cmd or not had_passing_cmd) and not verify_nudged:
                    verify_nudged = True
                    reason = (
                        "zmodyfikowałeś plik testowy po ostatnim uruchomieniu komendy"
                        if dirty
                        else "nie uruchomiłeś jeszcze żadnego testu kończącego się exit_code 0"
                    )
                    next_prompt = (
                        f"ODMOWA ZATWIERDZENIA: {reason}. Jako niezależny Sędzia MUSISZ uruchomić testy przez `run_command` "
                        "i potwierdzić `exit_code == 0` zanim wydasz `verdict` z `approved: true`.\n"
                        + JUDGE_PROTOCOL_REMINDER
                    )
                    continue
                if metrics is not None:
                    metrics.tools_used["verdict"] = metrics.tools_used.get("verdict", 0) + 1
                verdict = _coerce_verdict(args, raw_reply, tests_written_seen, had_passing_cmd)
                # Strażnik kryteriów akceptacji i remaining_improvements (przed finalnym zatwierdzeniem)
                if verdict.approved:
                    gaps = validate_criteria_verdict(verdict, criteria)
                    if gaps and not criteria_nudged:
                        criteria_nudged = True
                        next_prompt = (
                            "ODMOWA ZATWIERDZENIA (niepełna weryfikacja kryteriów / otwarte uwagi):\n- "
                            + "\n- ".join(gaps)
                            + "\n\nZweryfikuj brakujące kryteria testami i zwróć `verdict` z pełną listą `criteria_results` "
                            "oraz pustym `remaining_improvements` (albo `approved: false`, jeśli Developer musi coś jeszcze poprawić).\n"
                            + JUDGE_PROTOCOL_REMINDER
                        )
                        continue
                    if gaps:
                        verdict.approved = False
                        for g in gaps:
                            if g not in verdict.issues:
                                verdict.issues.append(g)
                # Bezpiecznik: nie pozwól na approved=True jeśli Sędzia nigdy nie zobaczył exit_code 0
                if verdict.approved and not had_passing_cmd:
                    verdict.approved = False
                    verdict.tests_passed = False
                    verdict.issues.append("Sędzia nie potwierdził przejścia testów przez run_command (brak exit_code 0).")
                verdict.last_cmd_output = last_cmd_output
                badge = "APPROVED" if verdict.approved else "REJECTED"
                echo(f"\n[JUDGE {badge}] Ocena: {verdict.score}/10 | Testy OK: {verdict.tests_passed}")
                echo(verdict.summary)
                for i, iss in enumerate(verdict.issues, 1):
                    echo(f"  - [ISSUE {i}] {iss}")
                for i, imp in enumerate(verdict.remaining_improvements, 1):
                    echo(f"  - [DO POPRAWY {i}] {imp}")
                logger.log(f"JUDGE VERDICT ({badge})", json.dumps(args, ensure_ascii=False, indent=1))
                return _finish(verdict)

            action_sig = f"{tool}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
            st_ev = stuck.before_dispatch(action_sig, tool)
            if st_ev.level == "pause":
                return _finish(JudgeVerdict(
                    approved=False,
                    summary=f"Sędzia zapętlił się: {st_ev.reason}",
                    issues=[st_ev.reason],
                    tests_written=tests_written_seen,
                    status="aborted",
                    last_cmd_output=last_cmd_output,
                ))
            if st_ev.level == "nudge":
                note = f"{note}\n{st_ev.hint_for_model}".strip()

            result = sandbox.dispatch(tool, args)
            if metrics is not None:
                metrics.record_tool(tool, result)
            err_ev = stuck.after_result(result)
            if err_ev.level == "pause":
                return _finish(JudgeVerdict(
                    approved=False,
                    summary=f"Sędzia napotkał serię błędów: {err_ev.reason}",
                    issues=[err_ev.reason],
                    tests_written=tests_written_seen,
                    status="aborted",
                    last_cmd_output=last_cmd_output,
                ))
            if err_ev.level == "nudge":
                note = f"{note}\n{err_ev.hint_for_model}".strip()
            p_note = ctx_mon.pressure_note()
            if p_note:
                note = f"{note}\n{p_note}".strip()
            if tool in {"write_file", "replace_in_file", "multi_replace_in_file", "replace_lines"} and result.get("ok"):
                dirty = True
                p_written = str(result.get("path") or args.get("path") or "")
                if p_written and p_written not in tests_written_seen:
                    tests_written_seen.append(p_written)
            if tool == "run_command" and "exit_code" in result:
                ran_any_cmd = True
                dirty = False
                if result.get("exit_code") == 0:
                    had_passing_cmd = True
                else:
                    had_passing_cmd = False
                out_bits = [f"$ {args.get('command', '')} -> exit_code={result.get('exit_code')}"]
                if result.get("stdout"):
                    out_bits.append(f"STDOUT:\n{result['stdout']}")
                if result.get("stderr"):
                    out_bits.append(f"STDERR:\n{result['stderr']}")
                last_cmd_output = "\n".join(out_bits)
            logger.log(f"JUDGE STEP {step} TOOL {tool}", json.dumps(result, ensure_ascii=False, indent=1))
            cfg_obj = getattr(driver, "cfg", None)
            max_payload = getattr(cfg_obj, "max_payload_chars", default_max_payload)
            next_prompt = format_tool_result(tool, result, note, max_payload_chars=max_payload)

        except KeyboardInterrupt:
            hint = pause_for_hint(input_func, echo, "Przerwano Sędziego (Ctrl+C).")
            if hint is None:
                logger.log("JUDGE ABORT", "Ctrl+C")
                return _finish(JudgeVerdict(approved=False, summary="Przerwano przez użytkownika.", status="aborted", last_cmd_output=last_cmd_output))
            next_prompt = f"PODPOWIEDŹ OD UŻYTKOWNIKA:\n{hint}\n\n{JUDGE_PROTOCOL_REMINDER}"


def run_dual_task(
    dev_driver: Any,
    judge_driver: Any,
    dev_sandbox: Any,
    judge_sandbox: Any,
    task: str,
    max_rounds: int,
    dev_max_steps: int,
    judge_max_steps: int,
    logger: Any,
    helpers: dict[str, Any],
    dev_first_turn: bool = True,
    judge_first_turn: bool = True,
    judge_test_only: bool = True,
    on_dev_reply: Callable[[], None] | None = None,
    on_judge_reply: Callable[[], None] | None = None,
    stats_store: StatsStore | None = None,
    session_id: str = "",
    report_path: Path | None = None,
    max_tokens: int = 0,
    max_duration_s: float = 0.0,
    input_func: Callable[[str], str] | None = None,
    echo: Callable[..., None] = print,
    until_approved: bool = False,
    criteria: list[AcceptanceCriterion] | None = None,
    max_stagnation_rounds: int = 3,
    loop_cooldown_seconds: float = 0.0,
    auto_committer: GitAutoCommitter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DualRunResult:
    """Orkiestruje pracę 2 chatów: Developer (Chat 1) <-> Sędzia/Tester (Chat 2).

    Gdy `until_approved=True` (albo `max_rounds == 0`), pętla działa bez limitu rund,
    dopóki Sędzia nie potwierdzi osiągnięcia WSZYSTKICH założeń i braku uwag (z bezpiecznikiem
    stagnacji `max_stagnation_rounds`, budżetem czasu oraz możliwością pauzy Ctrl+C).
    """
    run_agent_task = helpers["run_agent_task"]
    pause_for_hint = helpers["pause_for_hint"]
    t_all = time.monotonic()
    rounds: list[DualRoundRecord] = []
    dev_prof = getattr(getattr(dev_driver, "cfg", None), "name", "dev")
    judge_prof = getattr(getattr(judge_driver, "cfg", None), "name", "judge")
    sid = session_id or f"dual_{time.strftime('%Y%m%d-%H%M%S')}_{dev_sandbox.root.name}"

    endless = bool(until_approved) or int(max_rounds) <= 0
    eff_criteria = list(criteria or ())
    criteria_block = format_criteria_checklist(eff_criteria)
    base_dev_task = f"{task}\n\n{criteria_block}" if criteria_block else task

    cur_dev_task = base_dev_task
    cur_dev_first = dev_first_turn
    cur_judge_first = judge_first_turn
    final_status = "rejected"
    stagnation_limit = max(1, int(max_stagnation_rounds))
    last_reject_sig: tuple[str, ...] | None = None
    stagnation_streak = 0

    if auto_committer is not None and auto_committer.enabled:
        auto_committer.ensure_work_branch()

    rnd = 0
    while True:
        rnd += 1
        if not endless and rnd > max(1, int(max_rounds)):
            break
        if max_duration_s > 0 and (time.monotonic() - t_all) >= max_duration_s:
            echo(f"\n[DUAL BUDGET] Osiągnięto łączny limit czasu zadania ({max_duration_s:.0f}s).")
            final_status = "budget"
            break

        rnd_lbl = f"{rnd}/∞ (DO ZATWIERDZENIA)" if endless else f"{rnd}/{max_rounds}"
        echo("\n##############################################################")
        echo(f"### DUAL-CHAT RUNDA {rnd_lbl} | DEV={dev_prof} | JUDGE={judge_prof}")
        echo("##############################################################")
        bm = getattr(dev_sandbox, "backup_manager", None)
        if bm is not None and hasattr(bm, "create_checkpoint"):
            bm.create_checkpoint(f"dual_round_{rnd}")

        dev_metrics = TaskMetrics(
            session_id=f"{sid}_r{rnd}_dev",
            profile=dev_prof,
            workspace=str(dev_sandbox.root),
            languages=dev_sandbox.detected_languages(),
        )
        dev_summary_holder: list[str] = []

        dev_status = run_agent_task(
            dev_driver,
            dev_sandbox,
            cur_dev_task,
            first_turn_in_chat=cur_dev_first,
            max_steps=dev_max_steps,
            logger=logger,
            input_func=input_func,
            echo=echo,
            on_reply=on_dev_reply,
            metrics=dev_metrics,
            max_tokens=max_tokens,
            max_duration_s=max_duration_s,
            on_done=dev_summary_holder.append,
            role_prefix="DEV",
        )
        cur_dev_first = False
        if stats_store is not None:
            stats_store.record(dev_metrics)

        dev_summary = dev_summary_holder[-1] if dev_summary_holder else f"(Developer zakończył ze statusem: {dev_status})"
        diff_snap = _capture_workspace_diff(dev_sandbox)
        dev_cm = None
        if dev_status == "done" and auto_committer is not None:
            dev_cm = auto_committer.commit_stage(
                stage=f"dev-round-{rnd}",
                summary=dev_summary,
                details=[f"Developer: {dev_prof}", f"Zmodyfikowane pliki: {', '.join(sorted(dev_metrics.files_modified)) or '-'}"],
                prefix="chore",
            )

        rec = DualRoundRecord(
            round_num=rnd,
            dev_status=dev_status,
            dev_summary=dev_summary,
            dev_metrics=dev_metrics,
            diff_snapshot=diff_snap,
            dev_commit=dev_cm,
        )
        rounds.append(rec)

        if dev_status != "done":
            final_status = dev_status
            echo(f"\n[DUAL STOP] Developer zakończył rundę {rnd} ze statusem '{dev_status}' — przerywam pętlę.")
            break

        # --- Faza 2: Sędzia / Tester na 2. karcie czatu ---
        echo(f"\n--- [DUAL RUNDA {rnd_lbl}] Przekazuję kod do Sędziego/Testera ({judge_prof}) ---")
        mod_files = ", ".join(sorted(dev_metrics.files_modified)) or "(sprawdź przez list_files/get_diff)"
        crit_section = f"\n\n{criteria_block}\n(W narzędziu `verdict` oceń KAŻDE kryterium w `criteria_results` z dowodem `evidence`!)" if criteria_block else ""
        review_prompt = (
            f"ORYGINALNE ZADANIE UŻYTKOWNIKA:\n{task}{crit_section}\n\n"
            f"PODSUMOWANIE DEVELOPERA (runda {rnd}):\n{dev_summary}\n\n"
            f"ZMODYFIKOWANE PLIKI: {mod_files}\n\n"
            f"DIFF ZMIAN:\n{truncate_output(diff_snap, 4000)}\n\n"
            "Zweryfikuj dokładnie kod, napisz lub uruchom niezależne testy (PowerShell i/lub Python) "
            "i wydaj werdykt przez narzędzie `verdict`."
        )

        judge_metrics = TaskMetrics(
            session_id=f"{sid}_r{rnd}_judge",
            profile=judge_prof,
            workspace=str(judge_sandbox.root),
            languages=judge_sandbox.detected_languages(),
        )
        verdict = run_judge_task(
            judge_driver,
            judge_sandbox,
            review_prompt,
            first_turn_in_chat=cur_judge_first,
            max_steps=judge_max_steps,
            logger=logger,
            helpers=helpers,
            judge_test_only=judge_test_only,
            input_func=input_func,
            echo=echo,
            on_reply=on_judge_reply,
            metrics=judge_metrics,
            max_tokens=max_tokens,
            max_duration_s=max_duration_s,
            criteria=eff_criteria,
        )
        cur_judge_first = False
        rec.judge_verdict = verdict
        rec.judge_metrics = judge_metrics
        if stats_store is not None:
            stats_store.record(judge_metrics)

        if verdict.status != "verdict":
            final_status = verdict.status
            break

        if verdict.approved:
            if auto_committer is not None:
                ac_details = [
                    f"{r.get('id')}: {'PASS' if r.get('passed') else 'FAIL'} — {r.get('evidence', '')}"
                    for r in verdict.criteria_results
                ]
                rec.judge_commit = auto_committer.commit_stage(
                    stage=f"verified-round-{rnd}",
                    summary=f"APPROVED ({verdict.score}/10): {verdict.summary}",
                    details=[f"Sędzia: {judge_prof}", *ac_details],
                    prefix="feat",
                    allow_empty=True,
                )
            final_status = "approved"
            break

        # Sędzia odrzucił — zapisz testy Sędziego w etapie Git
        if auto_committer is not None:
            rec.judge_commit = auto_committer.commit_stage(
                stage=f"judge-tests-round-{rnd}",
                summary=f"REJECTED ({verdict.score}/10) — {len(verdict.issues)} uwag",
                details=verdict.issues + verdict.remaining_improvements,
                prefix="test",
            )

        # Sprawdź stagnację w trybie wiecznej pętli --until-approved
        reject_sig = tuple(sorted(x.strip().lower() for x in (verdict.issues + verdict.remaining_improvements) if x.strip()))
        if reject_sig and reject_sig == last_reject_sig:
            stagnation_streak += 1
        else:
            last_reject_sig = reject_sig
            stagnation_streak = 1

        if endless and stagnation_streak >= stagnation_limit:
            hint = pause_for_hint(
                input_func,
                echo,
                f"Stagnacja: Sędzia zgłasza identyczne uwagi {stagnation_streak} rund z rzędu. "
                "Podaj podpowiedź dla Developera (albo samo END, aby przerwać pętlę).",
            )
            if hint is None:
                final_status = "stagnated"
                logger.log("DUAL STOP", f"stagnacja po rundzie {rnd}")
                break
            stagnation_streak = 0
            last_reject_sig = None
            cur_dev_task = verdict.format_feedback_for_dev(rnd, criteria=eff_criteria) + f"\n\nPODPOWIEDŹ OD UŻYTKOWNIKA:\n{hint}"
        elif endless or rnd < max_rounds:
            echo(f"\n--- [DUAL RUNDA {rnd_lbl}] Sędzia zgłosił uwagi -> wracam do Developera ({dev_prof}) ---")
            cur_dev_task = verdict.format_feedback_for_dev(rnd, criteria=eff_criteria)
        else:
            final_status = "rejected"
            break

        if loop_cooldown_seconds > 0:
            sleep_fn(float(loop_cooldown_seconds))

    result = DualRunResult(
        status=final_status,
        dev_profile=dev_prof,
        judge_profile=judge_prof,
        workspace=str(dev_sandbox.root),
        task=task,
        rounds=rounds,
        total_duration_s=round(time.monotonic() - t_all, 2),
        until_approved=endless,
        criteria=eff_criteria,
        auto_commits=list(auto_committer.records) if auto_committer is not None else [],
    )
    if report_path is not None:
        result.export_markdown_report(report_path)
    return result
