r"""Interaktywny kreator konfiguracji harness-ai (--wizard / .\harness.ps1 wizard).

Przeprowadza użytkownika przez wybór trybu (Dual-Chat vs pojedynczy), profili/presetów,
układu kart i okien CDP oraz polityki komend, a następnie pozwala zapisać konfigurację
do projektu (.harness.json) lub globalnie (~/.web_agent_harness/config.json).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from harness.config import (
    DEFAULT_STATE_DIR,
    PROJECT_CONFIG_NAME,
    global_config_store,
    project_config_store,
)
from harness.dual import format_dual_presets

_WIZARD_PERSIST_KEYS = (
    "profile",
    "dual",
    "dual_preset",
    "judge_profile",
    "judge_cdp",
    "tab_mode",
    "cmd_policy",
    "allow_pwsh",
    "prompt_style",
    "max_rounds",
    "until_approved",
    "auto_verify",
    "auto_commit",
    "auto_commit_branch",
)


def _ask_choice(
    prompt: str,
    valid: set[str],
    default: str,
    input_func: Callable[[str], str],
    echo: Callable[..., None],
) -> str:
    while True:
        try:
            raw = input_func(prompt).strip()
        except (EOFError, StopIteration):
            return default
        if not raw:
            return default
        low = raw.lower()
        if low in valid:
            return low
        echo(f"  [WARN] Wybierz jedną z opcji: {', '.join(sorted(valid))} (Enter = {default}).")


def build_launch_command(plan: dict[str, Any], workspace: Path | None) -> str:
    r"""Buduje czytelną, gotową komendę PowerShell (.\harness.ps1 ...) dla wybranej konfiguracji."""
    ws_str = str(workspace) if workspace else r"C:\sciezka\projektu"
    if " " in ws_str:
        ws_str = f'"{ws_str}"'

    if plan.get("dual"):
        parts = [".\\harness.ps1", "dual", ws_str]
        if plan.get("dual_preset"):
            parts += ["--preset", str(plan["dual_preset"])]
        else:
            parts += [str(plan.get("profile", "deepseek")), str(plan.get("judge_profile", "deepseek"))]
        tmode = plan.get("tab_mode", "new")
        if tmode == "pick":
            parts.append("--pick-tabs")
        elif tmode and tmode != "auto":
            parts += ["--tab-mode", str(tmode)]
        if plan.get("judge_cdp"):
            parts += ["--cdp", str(plan.get("cdp", "http://127.0.0.1:9222")), "--judge-cdp", str(plan["judge_cdp"])]
        if plan.get("until_approved") or (plan.get("max_rounds") is not None and int(plan["max_rounds"]) == 0):
            parts.append("--until-approved")
        elif plan.get("max_rounds") and int(plan["max_rounds"]) != 3:
            parts += ["--max-rounds", str(plan["max_rounds"])]
    else:
        parts = [".\\harness.ps1", "run", ws_str, "--profile", str(plan.get("profile", "deepseek"))]
        tmode = plan.get("tab_mode", "auto")
        if tmode == "pick":
            parts.append("--pick-tabs")
        elif tmode and tmode != "auto":
            parts += ["--tab-mode", str(tmode)]
        if plan.get("allow_pwsh"):
            parts.append("--allow-pwsh")

    if plan.get("cmd_policy") and plan["cmd_policy"] != "default":
        parts += ["--cmd-policy", str(plan["cmd_policy"])]
    if plan.get("prompt_style") == "compact":
        parts += ["--prompt-style", "compact"]
    if plan.get("dry_run"):
        parts.append("--dry-run")
    if plan.get("auto_verify"):
        parts.append("--auto-verify")
    if plan.get("auto_commit"):
        parts.append("--auto-commit")
        if plan.get("auto_commit_branch"):
            parts += ["--auto-commit-branch", str(plan["auto_commit_branch"])]
    if plan.get("launch_browser"):
        parts.append("--launch-browser")
    return " ".join(parts)


def _save_plan_to_store(store: Any, plan: dict[str, Any]) -> Path:
    existing = store.load_raw() if store.path.is_file() else {}
    for k in _WIZARD_PERSIST_KEYS:
        if k in plan:
            existing[k] = plan[k]
    return store.save_raw(existing)


def run_config_wizard(
    profiles: dict[str, dict[str, Any]],
    presets: dict[str, dict[str, Any]],
    workspace: Path | None = None,
    input_func: Callable[[str], str] | None = None,
    echo: Callable[..., None] = print,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Przeprowadza użytkownika przez 5 kroków konfiguracji i opcjonalnie zapisuje plik konfiguracyjny."""
    inp = input_func or input
    eff_state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR

    echo("\n================ KREATOR KONFIGURACJI HARNESS-AI ================")
    echo("Wybierz jak chcesz uruchamiać agenta (Enter = wartość domyślna):\n")

    echo("1) Tryb pracy:")
    echo("   1. Dual-Chat (Developer + niezależny Sędzia/Tester na 2 kartach lub 2 oknach) [domyślne]")
    echo("   2. Pojedynczy czat (jeden agent)")
    mode_ans = _ask_choice("Wybór [1/2]: ", {"1", "2"}, "1", inp, echo)
    is_dual = (mode_ans == "1")

    plan: dict[str, Any] = {"dual": is_dual}
    prof_names = sorted(profiles.keys())

    if is_dual:
        echo("\n2) Konfiguracja czatów Dual-Chat:")
        echo(format_dual_presets(presets))
        preset_names = sorted(presets.keys())
        for idx, pname in enumerate(preset_names, 1):
            echo(f"   {idx}. {pname}")
        custom_idx = str(len(preset_names) + 1)
        echo(f"   {custom_idx}. Własna para profili (np. qwen + deepseek)")
        valid_p = {str(i) for i in range(1, len(preset_names) + 2)}
        p_ans = _ask_choice(f"Wybór [1-{custom_idx}, Enter=1 ({preset_names[0]})]: ", valid_p, "1", inp, echo)
        if p_ans == custom_idx:
            echo(f"   Dostępne profile: {', '.join(prof_names)}")
            dev_p = _ask_choice("   Profil DEVELOPERA [Enter=deepseek]: ", set(prof_names), "deepseek", inp, echo)
            judge_p = _ask_choice(f"   Profil SĘDZIEGO [Enter={dev_p}]: ", set(prof_names), dev_p, inp, echo)
            plan["profile"] = dev_p
            plan["judge_profile"] = judge_p
            plan["prompt_style"] = "compact" if ("qwen" in (dev_p, judge_p) or "openwebui" in (dev_p, judge_p)) else "standard"
        else:
            chosen = preset_names[int(p_ans) - 1]
            pr = presets[chosen]
            plan["dual_preset"] = chosen
            plan["profile"] = str(pr.get("dev_profile", "deepseek"))
            plan["judge_profile"] = str(pr.get("judge_profile", "deepseek"))
            plan["prompt_style"] = str(pr.get("prompt_style", "standard"))
            plan["max_rounds"] = int(pr.get("max_rounds", 3))
    else:
        echo("\n2) Wybierz profil czatu:")
        for idx, pname in enumerate(prof_names, 1):
            echo(f"   {idx}. {pname:12} ({profiles[pname].get('url') or 'brak URL'})")
        valid_s = {str(i) for i in range(1, len(prof_names) + 1)}
        s_ans = _ask_choice(f"Wybór [1-{len(prof_names)}, Enter=1]: ", valid_s, "1", inp, echo)
        chosen_p = prof_names[int(s_ans) - 1]
        plan["profile"] = chosen_p
        plan["prompt_style"] = str(profiles[chosen_p].get("prompt_style", "standard"))

    echo("\n3) Okna i karty przeglądarki CDP:")
    echo("   1. 1 okno CDP (9222) — otwórz nowe czyste karty (--tab-mode new) [domyślne]")
    echo("   2. 1 okno CDP (9222) — sam wybiorę otwarte karty (--pick-tabs)")
    echo("   3. 1 okno CDP (9222) — tylko już otwarte karty (--tab-mode existing)")
    if is_dual:
        echo("   4. 2 osobne dedykowane okna Edge (9222=DEV, 9223=SĘDZIA)")
        win_valid = {"1", "2", "3", "4"}
    else:
        win_valid = {"1", "2", "3"}
    w_ans = _ask_choice(f"Wybór [1-{max(win_valid)}, Enter=1]: ", win_valid, "1", inp, echo)
    if w_ans == "1":
        plan["tab_mode"] = "new"
    elif w_ans == "2":
        plan["tab_mode"] = "pick"
    elif w_ans == "3":
        plan["tab_mode"] = "existing"
    else:
        plan["tab_mode"] = "new"
        plan["cdp"] = "http://127.0.0.1:9222"
        plan["judge_cdp"] = "http://127.0.0.1:9223"
        plan["launch_browser"] = True

    echo("\n4) Polityka komend i środowisko (PowerShell + Python):")
    echo("   1. default  (standardowy sandbox — blokuje groźne komendy) [domyślne]")
    echo("   2. strict   (tylko dozwolone narzędzia dev: dotnet, python, node, git read-only)")
    echo("   3. readonly (tylko testy/lint/odczyt — bez zmian kodu)")
    echo("   4. strict-full (strict + --auto-verify + --auto-commit na gałęzi harness/work)")
    pol_ans = _ask_choice("Wybór [1/2/3/4, Enter=1]: ", {"1", "2", "3", "4"}, "1", inp, echo)
    if pol_ans == "4":
        plan["cmd_policy"] = "strict"
        plan["auto_verify"] = True
        plan["auto_commit"] = True
        plan["auto_commit_branch"] = "harness/work"
    else:
        plan["cmd_policy"] = {"1": "default", "2": "strict", "3": "readonly"}[pol_ans]
    plan["allow_pwsh"] = True

    if is_dual:
        try:
            r_raw = inp(
                f"   Maks. rund Developer <-> Sędzia [1-20 lub 0/until=do zatwierdzenia, Enter={plan.get('max_rounds', 3)}]: "
            ).strip()
        except (EOFError, StopIteration):
            r_raw = ""
        low_r = r_raw.lower()
        if low_r in {"0", "until", "until-approved", "inf", "∞"}:
            plan["max_rounds"] = 0
            plan["until_approved"] = True
        elif r_raw.isdigit() and 1 <= int(r_raw) <= 20:
            plan["max_rounds"] = int(r_raw)
            plan["until_approved"] = False
        else:
            plan.setdefault("max_rounds", 3)

    cmd_str = build_launch_command(plan, workspace)
    plan["command"] = cmd_str

    saved_path: Path | None = None
    g_store = global_config_store(eff_state_dir)
    if workspace is not None and not Path(workspace).is_dir():
        echo(
            f"\n[INFO] Katalog '{workspace}' jeszcze nie istnieje — pomijam zapis {PROJECT_CONFIG_NAME}. "
            "Aby zapisać ustawienia w projekcie, podaj istniejący katalog (np. `.`), "
            "albo uruchom `.\\harness.ps1 wizard` bez ścieżki, aby zapisać globalnie."
        )
    elif workspace is not None and Path(workspace).is_dir():
        save_ans = _ask_choice(
            f"\n5) Zapisać konfigurację? [y=projekt ({PROJECT_CONFIG_NAME}) / g=globalnie (config.json) / N=nie]: ",
            {"y", "n", "t", "tak", "nie", "p", "projekt", "g", "global"},
            "n",
            inp,
            echo,
        )
        if save_ans in {"y", "t", "tak", "p", "projekt"}:
            saved_path = _save_plan_to_store(project_config_store(Path(workspace)), plan)
            plan["saved_config"] = str(saved_path)
            echo(f"[WIZARD] Zapisano konfigurację projektu: {saved_path}")
        elif save_ans in {"g", "global"}:
            saved_path = _save_plan_to_store(g_store, plan)
            plan["saved_config"] = str(saved_path)
            echo(f"[WIZARD] Zapisano konfigurację globalną: {saved_path}")
    else:
        save_ans = _ask_choice(
            f"\n5) Zapisać jako domyślną konfigurację globalną w {g_store.path}? [y/N]: ",
            {"y", "n", "t", "tak", "nie"},
            "n",
            inp,
            echo,
        )
        if save_ans in {"y", "t", "tak"}:
            saved_path = _save_plan_to_store(g_store, plan)
            plan["saved_config"] = str(saved_path)
            echo(f"[WIZARD] Zapisano konfigurację globalną: {saved_path}")

    echo("\n================ GOTOWA KONFIGURACJA ================")
    echo(f"Komenda startowa:\n  {cmd_str}")
    if saved_path:
        echo(f"Zapisano do:      {saved_path}")
    echo("Podgląd i edycja: .\\harness.ps1 config show | .\\harness.ps1 config set <klucz> <wartość>")
    echo("=====================================================")
    return plan
