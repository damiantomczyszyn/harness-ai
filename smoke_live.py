#!/usr/bin/env python3
"""
smoke_live.py — bezpieczny test E2E na żywo dla web_agent_harness.py
====================================================================

Pozwala szybko sprawdzić działanie harnessa na dowolnym profilu
(`deepseek`, `gemini`, `openwebui`, `qwen`) BEZ modyfikowania katalogów
`sandbox/` i `sandbox2/` oraz bez zaśmiecania `threads.json`.

Scenariusze:
* `--scenario check`      — tylko sprawdzenie CDP + selektorów DOM (zero wiadomości).
* `--scenario readonly`   — lista plików + odczyt + uruchomienie testów + done (bez edycji).
* `--scenario bugfix`     — wstrzykuje błąd w kopii `sandbox/calc.py` (`a ** b` -> `a * b`),
                            puszcza agenta w pętli z `--auto-cmd` i weryfikuje `unittest`.
* `--scenario web-bugfix` — tworzy tymczasowy mikroprojekt HTML + JS z błędem w `calc.js`
                            i testem `test_calc.mjs`, weryfikuje naprawę przez `node`.

Przykłady:
    .venv\\Scripts\\python.exe smoke_live.py --profile deepseek --scenario check
    .venv\\Scripts\\python.exe smoke_live.py --profile deepseek --scenario bugfix
    .venv\\Scripts\\python.exe smoke_live.py --profile gemini --scenario readonly
    .venv\\Scripts\\python.exe smoke_live.py --profile openwebui --url http://192.168.1.50:3000 --scenario web-bugfix
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import web_agent_harness as h
from harness.browser_launcher import launch_cdp_browser, profile_dir_for_cdp
from harness.dual import (
    DEFAULT_DUAL_PRESETS_FILE,
    AcceptanceCriterion,
    DualRunResult,
    load_acceptance_criteria,
    load_dual_presets,
    make_judge_write_guard,
    run_dual_task,
)
from harness.git_auto import GitAutoCommitter
from harness.languages import find_working_powershell
from harness.stats import StatsStore, TaskMetrics

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCE_SANDBOX = REPO_DIR / "sandbox"

SCENARIO_PROMPTS = {
    "bugfix": (
        "W katalogu projektu znajdują się pliki calc.py i test_calc.py. "
        "Uruchom testy (python -m unittest discover -v), zdiagnozuj i napraw błąd w calc.py, "
        "uruchom testy ponownie i dopiero gdy wszystkie przejdą z exit_code 0, "
        "wywołaj narzędzie done z krótkim podsumowaniem."
    ),
    "readonly": (
        "Wylistuj pliki projektu, odczytaj calc.py, uruchom testy (python -m unittest discover -v) "
        "i bez modyfikowania żadnych plików wywołaj narzędzie done z wynikiem testów."
    ),
    "web-bugfix": (
        "W katalogu projektu znajdują się pliki index.html, calc.js i test_calc.mjs. "
        "Uruchom `node test_calc.mjs`, znajdź i napraw błąd w calc.js (oraz ewentualny problem ze składnią), "
        "uruchom `node test_calc.mjs` ponownie i dopiero gdy przejdzie z exit_code 0, wywołaj done."
    ),
    "ps-bugfix": (
        "W katalogu projektu znajdują się pliki math.psm1 i test_math.ps1. "
        "Uruchom `powershell -NoProfile -NonInteractive -File test_math.ps1` (lub `pwsh`), "
        "zdiagnozuj i napraw błąd w math.psm1, uruchom test ponownie i gdy wyjdzie z exit_code 0, wywołaj done."
    ),
    "csharp-bugfix": (
        "W katalogu projektu znajduje się projekt .NET (CalcApp.csproj i Program.cs). "
        "Uruchom `dotnet run --nologo`, znajdź i napraw błąd w Program.cs, uruchom `dotnet run --nologo` ponownie "
        "i dopiero gdy przejdzie z exit_code 0, wywołaj done."
    ),
    "ps-py-dual": (
        "Projekt hybrydowy PowerShell + Python: zawiera moduł PowerShell `math.psm1` (funkcja Get-Square) "
        "oraz moduł Python `calc.py` (funkcje power(a, b) i safe_div(a, b)). "
        "Napraw błędy w obu plikach (Get-Square ma zwracać kwadrat liczby, power(a, b) ma podnosić do potęgi a**b, "
        "a safe_div(a, 0) ma rzucać ValueError), uruchom testy PowerShell (`test_math.ps1`) i Python (`test_calc.py`) "
        "i dopiero gdy oba przejdą z exit_code 0, wywołaj done."
    ),
}

_PS_PY_DUAL_PYTHON_BROKEN = """def power(a, b):
    return a * b


def safe_div(a, b):
    return a / b
"""

_PS_PY_DUAL_PYTHON_TEST = """import unittest
from calc import power, safe_div


class TestBasicCalc(unittest.TestCase):
    def test_power_basic(self):
        self.assertEqual(power(2, 3), 8)

    def test_safe_div_basic(self):
        self.assertEqual(safe_div(10, 2), 5.0)


if __name__ == "__main__":
    unittest.main()
"""

_CSHARP_PROGRAM_BROKEN = """using System;

public static class Program
{
    public static int Power(int a, int b)
    {
        return a * b;
    }

    public static int Main()
    {
        int r = Power(2, 3);
        if (r != 8)
        {
            Console.Error.WriteLine($"FAIL: expected 8, got {r}");
            return 1;
        }
        Console.WriteLine("CSHARP TEST OK");
        return 0;
    }
}
"""


def _detect_dotnet_tfm() -> str:
    try:
        proc = subprocess.run(["dotnet", "--version"], capture_output=True, text=True, timeout=5)
        ver = (proc.stdout or "").strip()
        major = int(ver.split(".")[0])
        if major >= 6:
            return f"net{major}.0"
    except Exception:
        pass
    return "net8.0"

_PS_MODULE_BROKEN = """function Get-Square {
    param([int]$Number)
    return $Number + $Number
}
Export-ModuleMember -Function Get-Square
"""

_PS_TEST = """$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'math.psm1') -Force
$r = Get-Square -Number 5
if ($r -ne 25) {
    Write-Error "Expected 25, got $r"
    exit 1
}
Write-Output 'PS TEST OK'
"""

_WEB_HTML = """<!doctype html>
<html lang="pl">
<head><meta charset="utf-8"><title>Calc</title></head>
<body><main id="app"><h1>Kalkulator</h1></main><script type="module" src="calc.js"></script></body>
</html>
"""

_WEB_CALC_BROKEN = """export function sum(a, b) {
    return a + b;
}

export function power(a, b) {
    return a * b;
}
"""

_WEB_TEST = """import assert from 'node:assert/strict';
import { sum, power } from './calc.js';

assert.equal(sum(2, 3), 5);
assert.equal(power(2, 3), 8);
assert.equal(power(5, 0), 1);
console.log('ALL JS TESTS OK');
"""


@dataclass
class SmokeOutcome:
    ok: bool
    scenario: str
    profile: str
    workspace: Path
    log_file: Path
    status: str
    duration_s: float
    checks: list[str]
    failures: list[str]
    metrics: TaskMetrics | None = None


def _run_unittest(workspace: Path, python_exe: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(python_exe), "-m", "unittest", "discover", "-v"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _run_node_test(workspace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", "test_calc.mjs"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _run_ps_test(workspace: Path) -> subprocess.CompletedProcess[str]:
    ps_bin = find_working_powershell() or "powershell"
    return subprocess.run(
        [ps_bin, "-NoProfile", "-NonInteractive", "-File", "test_math.ps1"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _run_csharp_test(workspace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["dotnet", "run", "--nologo"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def prepare_workspace(source: Path, dest_parent: Path, scenario: str) -> tuple[Path, dict[str, str]]:
    """Tworzy izolowany katalog roboczy dla wybranego scenariusza."""
    project = dest_parent / "project"
    if scenario == "web-bugfix":
        project.mkdir(parents=True, exist_ok=True)
        (project / "index.html").write_text(_WEB_HTML, encoding="utf-8")
        (project / "calc.js").write_text(_WEB_CALC_BROKEN, encoding="utf-8")
        (project / "test_calc.mjs").write_text(_WEB_TEST, encoding="utf-8")
        return project, {"calc.js": _WEB_CALC_BROKEN, "index.html": _WEB_HTML, "test_calc.mjs": _WEB_TEST}
    if scenario == "ps-bugfix":
        project.mkdir(parents=True, exist_ok=True)
        (project / "math.psm1").write_text(_PS_MODULE_BROKEN, encoding="utf-8")
        (project / "test_math.ps1").write_text(_PS_TEST, encoding="utf-8")
        return project, {"math.psm1": _PS_MODULE_BROKEN, "test_math.ps1": _PS_TEST}
    if scenario == "ps-py-dual":
        project.mkdir(parents=True, exist_ok=True)
        (project / "math.psm1").write_text(_PS_MODULE_BROKEN, encoding="utf-8")
        (project / "test_math.ps1").write_text(_PS_TEST, encoding="utf-8")
        (project / "calc.py").write_text(_PS_PY_DUAL_PYTHON_BROKEN, encoding="utf-8")
        (project / "test_calc.py").write_text(_PS_PY_DUAL_PYTHON_TEST, encoding="utf-8")
        return project, {
            "math.psm1": _PS_MODULE_BROKEN,
            "test_math.ps1": _PS_TEST,
            "calc.py": _PS_PY_DUAL_PYTHON_BROKEN,
            "test_calc.py": _PS_PY_DUAL_PYTHON_TEST,
        }
    if scenario == "csharp-bugfix":
        project.mkdir(parents=True, exist_ok=True)
        tfm = _detect_dotnet_tfm()
        csproj = (
            f'<Project Sdk="Microsoft.NET.Sdk">\n'
            f'  <PropertyGroup>\n'
            f'    <OutputType>Exe</OutputType>\n'
            f'    <TargetFramework>{tfm}</TargetFramework>\n'
            f'    <ImplicitUsings>disable</ImplicitUsings>\n'
            f'    <Nullable>enable</Nullable>\n'
            f'  </PropertyGroup>\n'
            f'</Project>\n'
        )
        (project / "CalcApp.csproj").write_text(csproj, encoding="utf-8")
        (project / "Program.cs").write_text(_CSHARP_PROGRAM_BROKEN, encoding="utf-8")
        return project, {"CalcApp.csproj": csproj, "Program.cs": _CSHARP_PROGRAM_BROKEN}

    if not source.is_dir():
        raise ValueError(f"Katalog źródłowy nie istnieje: {source}")
    shutil.copytree(source, project, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv"))

    calc = project / "calc.py"
    if not calc.is_file():
        raise ValueError(f"Brak pliku calc.py w {source}")

    snapshots = {
        p.relative_to(project).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(project.rglob("*.py"))
    }

    if scenario == "bugfix":
        original = calc.read_text(encoding="utf-8")
        target = "return a ** b"
        if target not in original:
            raise ValueError(f"Nieoczekiwana treść calc.py — brak '{target}' do wstrzyknięcia błędu.")
        broken = original.replace(target, "return a * b", 1)
        calc.write_text(broken, encoding="utf-8")
        snapshots["calc.py"] = broken

    return project, snapshots


def verify_workspace(
    workspace: Path,
    scenario: str,
    before_snapshots: dict[str, str],
    agent_status: str,
    python_exe: str | Path,
) -> tuple[list[str], list[str]]:
    """Weryfikuje końcowy stan skopiowanego projektu po zakończeniu pętli agenta."""
    checks: list[str] = []
    failures: list[str] = []

    if agent_status == "done":
        checks.append("Agent zakończył zadanie przez narzędzie done.")
    else:
        failures.append(f"Agent nie zakończył przez done (status={agent_status}).")

    if scenario == "web-bugfix":
        proc = _run_node_test(workspace)
        if proc.returncode == 0:
            checks.append("Końcowe testy JS (node test_calc.mjs) przechodzą (exit_code=0).")
        else:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            failures.append(f"Końcowe testy JS nie przechodzą (exit_code={proc.returncode}): {tail}")
        after_js = (workspace / "calc.js").read_text(encoding="utf-8")
        if after_js != before_snapshots["calc.js"]:
            checks.append("Plik calc.js został zmodyfikowany przez agenta.")
        else:
            failures.append("Plik calc.js nie został zmodyfikowany.")
        return checks, failures

    if scenario == "ps-bugfix":
        proc = _run_ps_test(workspace)
        if proc.returncode == 0:
            checks.append("Końcowe testy PowerShell (test_math.ps1) przechodzą (exit_code=0).")
        else:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            failures.append(f"Końcowe testy PowerShell nie przechodzą (exit_code={proc.returncode}): {tail}")
        after_ps = (workspace / "math.psm1").read_text(encoding="utf-8")
        if after_ps != before_snapshots["math.psm1"]:
            checks.append("Plik math.psm1 został zmodyfikowany przez agenta.")
        else:
            failures.append("Plik math.psm1 nie został zmodyfikowany.")
        return checks, failures

    if scenario == "ps-py-dual":
        p_ps = _run_ps_test(workspace)
        p_py = _run_unittest(workspace, python_exe)
        if p_ps.returncode == 0:
            checks.append("Testy PowerShell (test_math.ps1) przechodzą (exit_code=0).")
        else:
            tail = (p_ps.stderr or p_ps.stdout or "").strip()[-300:]
            failures.append(f"Testy PowerShell nie przechodzą (exit_code={p_ps.returncode}): {tail}")
        if p_py.returncode == 0:
            checks.append("Testy Python (unittest) przechodzą (exit_code=0).")
        else:
            tail = (p_py.stderr or p_py.stdout or "").strip()[-300:]
            failures.append(f"Testy Python nie przechodzą (exit_code={p_py.returncode}): {tail}")
        return checks, failures

    if scenario == "csharp-bugfix":
        proc = _run_csharp_test(workspace)
        if proc.returncode == 0:
            checks.append("Końcowy build i test C# (`dotnet run --nologo`) przechodzi (exit_code=0).")
        else:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            failures.append(f"Końcowy test C# nie przechodzi (exit_code={proc.returncode}): {tail}")
        after_cs = (workspace / "Program.cs").read_text(encoding="utf-8")
        if after_cs != before_snapshots["Program.cs"]:
            checks.append("Plik Program.cs został zmodyfikowany przez agenta.")
        else:
            failures.append("Plik Program.cs nie został zmodyfikowany.")
        return checks, failures

    proc = _run_unittest(workspace, python_exe)
    if proc.returncode == 0:
        checks.append("Końcowe testy unittest przechodzą (exit_code=0).")
    else:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        failures.append(f"Końcowe testy unittest nie przechodzą (exit_code={proc.returncode}): {tail}")

    after_calc = (workspace / "calc.py").read_text(encoding="utf-8")
    if scenario == "bugfix":
        if after_calc != before_snapshots["calc.py"]:
            checks.append("Plik calc.py został zmodyfikowany przez agenta.")
        else:
            failures.append("Plik calc.py nie został zmodyfikowany.")
    elif scenario == "readonly":
        changed = [
            rel for rel, prev in before_snapshots.items()
            if not (workspace / rel).is_file() or (workspace / rel).read_text(encoding="utf-8") != prev
        ]
        if not changed:
            checks.append("Żaden plik projektu nie został zmieniony (zgodnie z readonly).")
        else:
            failures.append(f"Scenariusz readonly, a zmieniono pliki: {', '.join(changed)}")

    return checks, failures


def _make_driver(
    driver_factory: Callable[..., Any],
    cfg: h.WebChatConfig,
    cdp_url: str,
    echo: Callable[..., None],
    force_new: bool = False,
) -> Any:
    try:
        return driver_factory(cfg, cdp_url=cdp_url, force_new=force_new, echo=echo)
    except TypeError:
        return driver_factory(cfg, cdp_url=cdp_url, force_new=force_new)


def run_smoke(
    cfg: h.WebChatConfig,
    scenario: str = "bugfix",
    cdp_url: str = h.DEFAULT_CDP_URL,
    source_sandbox: Path = DEFAULT_SOURCE_SANDBOX,
    max_steps: int = 12,
    python_exe: str | Path = sys.executable,
    cmd_policy: str = "default",
    launch_browser: bool = False,
    browser: str = "auto",
    state_dir: Path = h.DEFAULT_STATE_DIR,
    keep_temp: bool = False,
    wait_for_user: bool = True,
    new_thread: bool = False,
    log_file: Path | None = None,
    stats_file: Path | None = None,
    driver_factory: Callable[..., Any] = h.WebChatDriver,
    echo: Callable[..., None] = print,
) -> SmokeOutcome:
    """Uruchamia wybrany scenariusz smoke testu na izolowanej kopii projektu."""
    started = time.monotonic()
    tmp_root = Path(tempfile.mkdtemp(prefix="harness_smoke_"))
    actual_log = log_file or (tmp_root / f"smoke_{cfg.name}_{scenario}.log")
    driver: Any = None

    try:
        if launch_browser:
            info = launch_cdp_browser(
                cdp_url=cdp_url,
                user_data_dir=state_dir / "browser-profile",
                start_url=cfg.url,
                browser=browser,
            )
            echo(f"[BROWSER] {info['browser']} gotowy na {cdp_url}.")

        if scenario == "check":
            driver = _make_driver(driver_factory, cfg, cdp_url, echo)
            driver.start(wait_for_user=False)
            report = driver.inspect_dom()
            echo(h.format_dom_check(cfg, report))
            ok = bool(report.get("ok"))
            return SmokeOutcome(
                ok=ok,
                scenario=scenario,
                profile=cfg.name,
                workspace=tmp_root,
                log_file=actual_log,
                status="ok" if ok else "check_failed",
                duration_s=round(time.monotonic() - started, 2),
                checks=["Diagnostyka DOM przeszła pomyślnie."] if ok else [],
                failures=list(report.get("errors") or []),
            )

        workspace, before = prepare_workspace(source_sandbox, tmp_root, scenario)
        if scenario == "bugfix":
            pre_check = _run_unittest(workspace, python_exe)
            if pre_check.returncode == 0:
                raise RuntimeError("Wstrzyknięty błąd nie spowodował porażki unittest przed startem agenta.")
            echo(f"[SMOKE] Przygotowano kopię sandboxa z błędem w {workspace} (unittest przed startem: FAIL).")
        elif scenario == "web-bugfix":
            pre_check = _run_node_test(workspace)
            if pre_check.returncode == 0:
                raise RuntimeError("Wstrzyknięty błąd JS nie spowodował porażki test_calc.mjs.")
            echo(f"[SMOKE] Przygotowano mikroprojekt HTML+JS z błędem w {workspace} (node przed startem: FAIL).")
        elif scenario == "ps-bugfix":
            pre_check = _run_ps_test(workspace)
            if pre_check.returncode == 0:
                raise RuntimeError("Wstrzyknięty błąd PowerShell nie spowodował porażki test_math.ps1.")
            echo(f"[SMOKE] Przygotowano mikroprojekt PowerShell z błędem w {workspace} (pwsh przed startem: FAIL).")
        elif scenario == "csharp-bugfix":
            pre_check = _run_csharp_test(workspace)
            if pre_check.returncode == 0:
                raise RuntimeError("Wstrzyknięty błąd C# nie spowodował porażki dotnet run.")
            echo(f"[SMOKE] Przygotowano mikroprojekt C#/.NET z błędem w {workspace} (dotnet przed startem: FAIL).")
        else:
            echo(f"[SMOKE] Przygotowano kopię sandboxa (readonly) w {workspace}.")

        sandbox = h.WorkspaceSandbox(
            root=workspace,
            auto_approve_cmd=True,
            approve_writes=False,
            cmd_policy=cmd_policy,
            allow_pwsh=(scenario == "ps-bugfix"),
            python=python_exe,
            max_output_chars=cfg.max_output_chars,
            echo=echo,
        )
        logger = h.RunLogger(actual_log)
        metrics = TaskMetrics(
            session_id=f"smoke_{time.strftime('%Y%m%d-%H%M%S')}",
            profile=cfg.name,
            workspace=str(workspace),
            languages=sandbox.detected_languages(),
        )
        driver = _make_driver(driver_factory, cfg, cdp_url, echo, force_new=new_thread)
        driver.start(wait_for_user=wait_for_user)

        status = h.run_agent_task(
            driver,
            sandbox,
            SCENARIO_PROMPTS[scenario],
            first_turn_in_chat=True,
            max_steps=max_steps,
            logger=logger,
            input_func=lambda _p="": "n",
            echo=echo,
            metrics=metrics,
        )
        if stats_file is not None:
            StatsStore(stats_file).record(metrics)
        checks, failures = verify_workspace(workspace, scenario, before, status, python_exe)
        return SmokeOutcome(
            ok=not failures,
            scenario=scenario,
            profile=cfg.name,
            workspace=workspace,
            log_file=actual_log,
            status=status,
            duration_s=round(time.monotonic() - started, 2),
            checks=checks,
            failures=failures,
            metrics=metrics,
        )
    finally:
        if driver is not None:
            driver.close()
        if not keep_temp and (log_file is not None or scenario == "check"):
            shutil.rmtree(tmp_root, ignore_errors=True)
        elif not keep_temp:
            proj = tmp_root / "project"
            if proj.exists():
                shutil.rmtree(proj, ignore_errors=True)


def run_dual_smoke(
    dev_cfg: h.WebChatConfig,
    judge_cfg: h.WebChatConfig,
    scenario: str = "ps-py-dual",
    cdp_url: str = h.DEFAULT_CDP_URL,
    judge_cdp_url: str | None = None,
    source_sandbox: Path = DEFAULT_SOURCE_SANDBOX,
    max_rounds: int = 3,
    dev_max_steps: int = 12,
    judge_max_steps: int = 12,
    python_exe: str | Path = sys.executable,
    judge_python_exe: str | Path | None = None,
    cmd_policy: str = "default",
    launch_browser: bool = False,
    browser: str = "auto",
    state_dir: Path = h.DEFAULT_STATE_DIR,
    keep_temp: bool = False,
    wait_for_user: bool = True,
    new_thread: bool = False,
    tab_mode: str = "auto",
    dev_tab: int | None = None,
    judge_tab: int | None = None,
    log_file: Path | None = None,
    stats_file: Path | None = None,
    report_path: Path | None = None,
    until_approved: bool = False,
    max_stagnation_rounds: int = 3,
    criteria: list[AcceptanceCriterion] | None = None,
    auto_commit: bool = False,
    auto_commit_branch: str = "",
    echo: Callable[..., None] = print,
) -> tuple[DualRunResult, list[str], list[str]]:
    """Smoke test E2E trybu Dual-Chat v4.2 (Developer + Sędzia/Tester, opcjonalnie --until-approved, kryteria i --auto-commit)."""
    tmp_root = Path(tempfile.mkdtemp(prefix="harness_dual_smoke_"))
    actual_log = log_file or (tmp_root / f"smoke_dual_{dev_cfg.name}_{judge_cfg.name}_{scenario}.log")
    dev_driver: h.WebChatDriver | None = None
    judge_driver: h.WebChatDriver | None = None
    j_cdp = judge_cdp_url or cdp_url
    same_window = j_cdp.rstrip("/") == cdp_url.rstrip("/")
    eff_tab_mode = "new" if (new_thread and tab_mode == "auto") else tab_mode

    try:
        if launch_browser:
            info = launch_cdp_browser(
                cdp_url=cdp_url,
                user_data_dir=profile_dir_for_cdp(state_dir, cdp_url),
                start_url=dev_cfg.url,
                browser=browser,
            )
            echo(f"[BROWSER] {info['browser']} gotowy na {cdp_url}.")
            if not same_window:
                jinfo = launch_cdp_browser(
                    cdp_url=j_cdp,
                    user_data_dir=profile_dir_for_cdp(state_dir, j_cdp),
                    start_url=judge_cfg.url,
                    browser=browser,
                )
                echo(f"[BROWSER:JUDGE] {jinfo['browser']} gotowy na {j_cdp}.")

        workspace, before = prepare_workspace(source_sandbox, tmp_root, scenario)
        auto_committer = None
        if auto_commit:
            subprocess.run(["git", "init", "-b", "main"], cwd=str(workspace), check=False, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(workspace), check=False, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=harness-smoke", "-c", "user.email=smoke@local", "commit", "-m", "chore: initial smoke workspace"],
                cwd=str(workspace), check=False, capture_output=True,
            )
            auto_committer = GitAutoCommitter(workspace=workspace, enabled=True, branch=auto_commit_branch, echo=echo)
        echo(f"[DUAL SMOKE] Przygotowano projekt '{scenario}' w {workspace} (DEV={dev_cfg.name}, JUDGE={judge_cfg.name}, tabs={eff_tab_mode}).")

        bk_dir = tmp_root / "backups"
        dev_sb = h.WorkspaceSandbox(
            root=workspace,
            auto_approve_cmd=True,
            approve_writes=False,
            cmd_policy=cmd_policy,
            allow_pwsh=True,
            python=python_exe,
            max_output_chars=dev_cfg.max_output_chars,
            backup_dir=bk_dir,
            echo=echo,
        )
        judge_sb = h.WorkspaceSandbox(
            root=workspace,
            auto_approve_cmd=True,
            approve_writes=False,
            cmd_policy=cmd_policy,
            allow_pwsh=True,
            python=judge_python_exe or python_exe,
            max_output_chars=judge_cfg.max_output_chars,
            backup_dir=bk_dir,
            write_guard=make_judge_write_guard(allow_all_writes=False),
            echo=echo,
        )
        logger = h.RunLogger(actual_log)
        dev_driver = h.WebChatDriver(
            dev_cfg,
            cdp_url=cdp_url,
            force_new=new_thread or eff_tab_mode == "new",
            tab_index=dev_tab,
            tab_mode=eff_tab_mode,
            role_label="DEV",
            echo=echo,
        )
        dev_driver.start(wait_for_user=wait_for_user)
        judge_driver = h.WebChatDriver(
            judge_cfg,
            cdp_url=j_cdp,
            force_new=new_thread or eff_tab_mode == "new",
            shared_browser=dev_driver._browser if same_window else None,
            shared_pw=None if same_window else dev_driver._pw,
            exclude_pages=[dev_driver.page] if (same_window and dev_driver.page is not None) else [],
            tab_index=judge_tab,
            tab_mode=eff_tab_mode,
            role_label="JUDGE",
            echo=echo,
        )
        judge_driver.start(wait_for_user=wait_for_user)

        res = run_dual_task(
            dev_driver=dev_driver,
            judge_driver=judge_driver,
            dev_sandbox=dev_sb,
            judge_sandbox=judge_sb,
            task=SCENARIO_PROMPTS[scenario],
            max_rounds=max_rounds,
            dev_max_steps=dev_max_steps,
            judge_max_steps=judge_max_steps,
            logger=logger,
            helpers=h._dual_helpers(),
            stats_store=StatsStore(stats_file) if stats_file is not None else None,
            report_path=report_path,
            until_approved=until_approved,
            max_stagnation_rounds=max_stagnation_rounds,
            criteria=criteria,
            auto_committer=auto_committer,
            echo=echo,
        )
        checks, failures = verify_workspace(
            workspace, scenario, before, "done" if res.status == "approved" else res.status, python_exe
        )
        return res, checks, failures
    finally:
        if judge_driver is not None:
            judge_driver.close()
        if dev_driver is not None:
            dev_driver.close()
        if not keep_temp and log_file is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)
        elif not keep_temp:
            proj = tmp_root / "project"
            if proj.exists():
                shutil.rmtree(proj, ignore_errors=True)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Test E2E na żywo (DeepSeek / Gemini / Open WebUI / Qwen) na izolowanej kopii projektu.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--profile", default=h.DEFAULT_PROFILE, help="Profil z profiles.json")
    p.add_argument("--compare", help="Lista profili po przecinku do porównania na tym samym scenariuszu (np. deepseek,gemini)")
    p.add_argument("--html-report", type=Path, help="Wygeneruj raport HTML po porównaniu --compare")
    p.add_argument("--profiles-file", type=Path, default=h.DEFAULT_PROFILES_FILE, help="Plik z profilami")
    p.add_argument("--scenario", choices=["check", "readonly", "bugfix", "web-bugfix", "ps-bugfix", "csharp-bugfix", "ps-py-dual"],
                   default="bugfix", help="Scenariusz testu")
    p.add_argument("--dual", action="store_true", help="Uruchom smoke test w trybie Dual-Chat v3.0+ (Developer + Sędzia/Tester)")
    p.add_argument("--dual-preset", help="Preset Dual-Chat z dual_presets.json (np. deepseek-dual, qwen-dual, deepseek-gemini)")
    p.add_argument("--dual-presets-file", type=Path, default=DEFAULT_DUAL_PRESETS_FILE, help="Plik z presetami Dual-Chat")
    p.add_argument("--judge-profile", default="gemini", help="Profil Sędziego/Testera dla --dual")
    p.add_argument("--judge-url", help="Opcjonalny URL czatu Sędziego dla --dual")
    p.add_argument("--judge-cdp", help="Opcjonalny drugi port CDP (drugie okno) dla Sędziego")
    p.add_argument("--tab-mode", choices=["auto", "new", "pick", "existing"], default="auto",
                   help="Tryb wyboru kart (auto | new | pick | existing)")
    p.add_argument("--pick-tabs", action="store_true", help="Interaktywnie wybierz otwarte karty dla DEV i JUDGE")
    p.add_argument("--tab", "--dev-tab", dest="dev_tab", type=int, help="Numer karty (1..N) dla Developera")
    p.add_argument("--judge-tab", type=int, help="Numer karty (1..N) dla Sędziego")
    p.add_argument("--judge-python", help="Opcjonalne drugie środowisko Python dla Sędziego")
    p.add_argument("--max-rounds", type=int, default=3, help="Maks. rund Developer <-> Sędzia dla --dual (0 = --until-approved)")
    p.add_argument("--until-approved", action="store_true", help="Wieczna pętla Dual-Chat aż Sędzia potwierdzi wszystkie założenia")
    p.add_argument("--max-stagnation-rounds", type=int, default=3, help="Bezpiecznik stagnacji w --until-approved")
    p.add_argument("--criteria", action="append", default=[], help="Kryterium akceptacji do potwierdzenia testami (powtarzalne)")
    p.add_argument("--criteria-file", type=Path, help="Plik z kryteriami akceptacji (Markdown/linie)")
    p.add_argument("--auto-commit", action="store_true", help="Inicjalizuj tymczasowy Git i twórz automatyczne commity etapowe w smoke-dual")
    p.add_argument("--auto-commit-branch", default="", help="Gałąź robocza dla --auto-commit w smoke-dual")
    p.add_argument("--dual-report", type=Path, help="Zapisz raport Markdown z dual smoke testu")
    p.add_argument("--cdp", default=h.DEFAULT_CDP_URL, help="Adres CDP przeglądarki")
    p.add_argument("--launch-browser", action="store_true",
                   help="Automatycznie uruchom Edge/Chrome z CDP, jeśli port jeszcze nie nasłuchuje")
    p.add_argument("--browser", choices=["auto", "edge", "chrome"], default="auto",
                   help="Przeglądarka dla --launch-browser")
    p.add_argument("--state-dir", type=Path, default=h.DEFAULT_STATE_DIR, help="Katalog stanu (profil przeglądarki)")
    p.add_argument("--max-steps", type=int, default=12, help="Limit kroków agenta")
    p.add_argument("--cmd-policy", choices=["default", "strict", "readonly"], default="default",
                   help="Polityka komend podczas smoke testu")
    p.add_argument("--python", default=sys.executable, help="Interpreter Pythona do testów w kopii sandboxa")
    p.add_argument("--source", type=Path, default=DEFAULT_SOURCE_SANDBOX, help="Źródłowy katalog sandbox")
    p.add_argument("--log-file", type=Path, help="Zapisz log przebiegu do wskazanego pliku")
    p.add_argument("--stats-file", type=Path, help="Opcjonalnie dopisz metryki smoke testu do pliku stats.jsonl")
    p.add_argument("--record-stats", action="store_true",
                   help="Zapisz wynik smoke testu do domyślnego <state-dir>/stats.jsonl (widoczny w --stats i dashboardzie)")
    p.add_argument("--new-thread", action="store_true",
                   help="Otwórz czystą nową kartę z bazowym URL zamiast ponownego użycia otwartego wątku")
    p.add_argument("--keep-temp", action="store_true", help="Nie usuwaj katalogu tymczasowego po teście")
    p.add_argument("--no-wait", action="store_true", help="Nie czekaj na ENTER po podłączeniu CDP")

    g = p.add_argument_group("nadpisania profilu")
    g.add_argument("--url", help="URL czatu lub wątku")
    g.add_argument("--input-sel", help="Selektor pola tekstowego")
    g.add_argument("--msg-sel", help="Selektor odpowiedzi AI")
    g.add_argument("--send-sel", help="Selektor przycisku wysyłania")
    g.add_argument("--stop-sel", help="Selektor przycisku Stop")
    g.add_argument("--code-sel", help="Selektor bloków kodu")
    g.add_argument("--thinking-sel", help="Selektor bloków thinking do pominięcia")
    g.add_argument("--frame-sel", help="Selektor <iframe>")
    g.add_argument("--input-type", choices=["auto", "textarea", "contenteditable"], help="Typ pola")
    g.add_argument("--stability", type=float, help="Sekundy stabilności")
    g.add_argument("--timeout", type=float, help="Timeout odpowiedzi (s)")
    g.add_argument("--max-output-chars", type=int, help="Limit znaków wyjścia narzędzia")
    g.add_argument("--max-payload-chars", type=int, help="Twardy limit znaków całego promptu")
    g.add_argument("--prompt-style", choices=["standard", "compact"], help="Styl promptu systemowego")
    g.add_argument("--min-delay", type=float, help="Minimalne opóźnienie między turami (s)")
    g.add_argument("--jitter", type=float, help="Losowy jitter opóźnienia (s)")
    g.add_argument("--poll-interval", type=float, help="Interwał odpytywania DOM (s)")
    g.add_argument("--typing-delay-ms", type=int, help="Pauza po wpisaniu tekstu (ms)")
    g.add_argument("--transport-retries", type=int, help="Liczba ponowień transportu")
    g.add_argument("--retry-backoff", type=float, help="Bazowy backoff ponowienia (s)")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    args = build_arg_parser().parse_args(argv)
    try:
        profiles = h.load_profiles(args.profiles_file)
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    if args.compare:
        names = [x.strip() for x in re.split(r"[,;\s]+", args.compare) if x.strip()]
        if not names:
            print("[BŁĄD] Podaj co najmniej jeden profil w --compare.", file=sys.stderr)
            return 2
        outcomes: list[SmokeOutcome] = []
        for pname in names:
            try:
                pcfg = h.config_from_profile(pname, profiles, h.cli_overrides(args),
                                             warn=lambda m: print(m, file=sys.stderr))
                probs = pcfg.validate()
                if probs:
                    print(f"[SKIP] Profil '{pname}' niekompletny: {'; '.join(probs)}", file=sys.stderr)
                    continue
                print(f"\n================ BENCHMARK PROFILU: {pname} ({args.scenario}) ================")
                outcomes.append(run_smoke(
                    cfg=pcfg, scenario=args.scenario, cdp_url=args.cdp, source_sandbox=args.source,
                    max_steps=args.max_steps, python_exe=args.python, cmd_policy=args.cmd_policy,
                    launch_browser=args.launch_browser, browser=args.browser, state_dir=args.state_dir,
                    keep_temp=args.keep_temp, wait_for_user=not args.no_wait, new_thread=args.new_thread,
                    log_file=args.log_file,
                    stats_file=args.stats_file or (args.state_dir / "stats.jsonl" if args.record_stats else None),
                ))
            except (RuntimeError, TimeoutError, ValueError) as exc:
                print(f"[BŁĄD] Profil '{pname}': {exc}", file=sys.stderr)

        print("\n================ PORÓWNANIE PROFILI ================")
        print(f"  {'Profil':12} {'Wynik':6} {'Tury':>5} {'Czas(s)':>8} {'Tok.wysł':>9} {'Bł.prot':>8}")
        for o in outcomes:
            turns = o.metrics.turns if o.metrics else 0
            tok = o.metrics.est_tokens_sent if o.metrics else 0
            pe = o.metrics.protocol_errors if o.metrics else 0
            print(f"  {o.profile:12} {'PASS' if o.ok else 'FAIL':6} {turns:>5} {o.duration_s:>8.1f} {tok:>9} {pe:>8}")
        if args.html_report and outcomes:
            recs = [o.metrics.to_dict() for o in outcomes if o.metrics is not None]
            StatsStore.export_html(recs, args.html_report)
            print(f"\n[REPORT] Zapisano raport porównawczy HTML: {args.html_report}")
        return 0 if outcomes and all(o.ok for o in outcomes) else 1

    if args.dual_preset:
        try:
            presets = load_dual_presets(args.dual_presets_file)
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        if args.dual_preset not in presets:
            print(f"[BŁĄD] Nieznany preset Dual-Chat '{args.dual_preset}'. Dostępne: {', '.join(sorted(presets))}", file=sys.stderr)
            return 2
        pr = presets[args.dual_preset]
        args.dual = True
        raw_argv = list(sys.argv[1:] if argv is None else argv)
        if pr.get("dev_profile") and not h._flag_given(raw_argv, "--profile"):
            args.profile = str(pr["dev_profile"])
        if pr.get("judge_profile") and not h._flag_given(raw_argv, "--judge-profile"):
            args.judge_profile = str(pr["judge_profile"])
        if pr.get("tab_mode") and not h._flag_given(raw_argv, "--tab-mode") and not h._flag_given(raw_argv, "--pick-tabs"):
            args.tab_mode = str(pr["tab_mode"])
        if pr.get("max_rounds") and not h._flag_given(raw_argv, "--max-rounds"):
            args.max_rounds = int(pr["max_rounds"])
        if pr.get("judge_cdp") and not h._flag_given(raw_argv, "--judge-cdp"):
            args.judge_cdp = str(pr["judge_cdp"])
        if pr.get("prompt_style") and not h._flag_given(raw_argv, "--prompt-style"):
            args.prompt_style = str(pr["prompt_style"])

    if args.dual:
        try:
            dev_cfg = h.config_from_profile(args.profile, profiles, h.cli_overrides(args),
                                            warn=lambda m: print(m, file=sys.stderr))
            j_ovr = {k: v for k, v in h.cli_overrides(args).items() if k != "url"}
            if args.judge_url:
                j_ovr["url"] = args.judge_url
            judge_cfg = h.config_from_profile(args.judge_profile, profiles, j_ovr,
                                              warn=lambda m: print(m, file=sys.stderr))
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        for role_lbl, c in (("Developer", dev_cfg), ("Sędzia", judge_cfg)):
            probs = c.validate()
            if probs:
                print(f"[BŁĄD] Profil '{c.name}' ({role_lbl}) niekompletny: {'; '.join(probs)}", file=sys.stderr)
                return 2
        eff_tmode = "pick" if args.pick_tabs else args.tab_mode
        try:
            smoke_criteria = load_acceptance_criteria(
                cli_criteria=args.criteria,
                criteria_file=args.criteria_file,
            )
            res, checks, failures = run_dual_smoke(
                dev_cfg=dev_cfg,
                judge_cfg=judge_cfg,
                scenario=args.scenario,
                cdp_url=args.cdp,
                judge_cdp_url=args.judge_cdp,
                source_sandbox=args.source,
                max_rounds=args.max_rounds,
                dev_max_steps=args.max_steps,
                judge_max_steps=args.max_steps,
                python_exe=args.python,
                judge_python_exe=args.judge_python,
                cmd_policy=args.cmd_policy,
                launch_browser=args.launch_browser,
                browser=args.browser,
                state_dir=args.state_dir,
                keep_temp=args.keep_temp,
                wait_for_user=not args.no_wait,
                new_thread=args.new_thread,
                tab_mode=eff_tmode,
                dev_tab=args.dev_tab,
                judge_tab=args.judge_tab,
                log_file=args.log_file,
                stats_file=args.stats_file or (args.state_dir / "stats.jsonl" if args.record_stats else None),
                report_path=args.dual_report,
                until_approved=bool(args.until_approved) or int(args.max_rounds) <= 0,
                max_stagnation_rounds=int(args.max_stagnation_rounds),
                criteria=smoke_criteria,
                auto_commit=bool(args.auto_commit),
                auto_commit_branch=str(args.auto_commit_branch or ""),
            )
        except (RuntimeError, TimeoutError, ValueError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 1
        print("\n" + res.format_summary())
        for c in checks:
            print(f"  [OK]   {c}")
        for f in failures:
            print(f"  [FAIL] {f}")
        ok = res.status == "approved" and not failures
        print(f"WYNIK:     {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1

    try:
        cfg = h.config_from_profile(args.profile, profiles, h.cli_overrides(args),
                                    warn=lambda m: print(m, file=sys.stderr))
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    problems = cfg.validate()
    if problems:
        print(f"[BŁĄD] Profil '{cfg.name}' jest niekompletny:", file=sys.stderr)
        for prob in problems:
            print(f"  - {prob}", file=sys.stderr)
        return 2

    try:
        outcome = run_smoke(
            cfg=cfg,
            scenario=args.scenario,
            cdp_url=args.cdp,
            source_sandbox=args.source,
            max_steps=args.max_steps,
            python_exe=args.python,
            cmd_policy=args.cmd_policy,
            launch_browser=args.launch_browser,
            browser=args.browser,
            state_dir=args.state_dir,
            keep_temp=args.keep_temp,
            wait_for_user=not args.no_wait,
            new_thread=args.new_thread,
            log_file=args.log_file,
            stats_file=args.stats_file or (args.state_dir / "stats.jsonl" if args.record_stats else None),
        )
    except (RuntimeError, TimeoutError, ValueError) as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 1

    print("\n================ PODSUMOWANIE SMOKE TESTU ================")
    print(f"Profil:    {outcome.profile}")
    print(f"Scenariusz:{outcome.scenario}")
    print(f"Czas:      {outcome.duration_s:.1f}s")
    print(f"Log:       {outcome.log_file}")
    if outcome.metrics is not None:
        print(outcome.metrics.format_summary())
    for c in outcome.checks:
        print(f"  [OK]   {c}")
    for f in outcome.failures:
        print(f"  [FAIL] {f}")
    print(f"WYNIK:     {'PASS' if outcome.ok else 'FAIL'}")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
