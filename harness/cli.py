"""Interfejs wiersza poleceń (CLI) harness-ai v4.0.

Odpowiedzialność modułu:
- Definicja argumentów CLI (`build_arg_parser`).
- Warstwowe scalanie konfiguracji (`default -> profile -> global -> project -> preset -> cli`).
- Komendy zarządzania konfiguracją (`--config-show`, `--config-set`, `--config-get`,
  `--config-unset`, `--config-reset`, `--config-keys`, `--validate-config`,
  `--profile-set`, `--preset-save`).
- Komendy zarządzania harnesem (`--stats`, `--threads`, `--logs`, `--backups`, `--sessions`, `--audit`).
- Uruchamianie diagnostyki (`--check`, `--probe`, `--doctor`) oraz sesji Single-Chat i Dual-Chat.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harness import __version__
from harness.agent_loop import run_agent_task
from harness.browser_launcher import launch_cdp_browser, list_cdp_tabs, profile_dir_for_cdp
from harness.compliance import format_compliance_report, run_compliance_audit
from harness.config import (
    CHAT_CONFIG_KEYS,
    DEFAULT_CDP_URL,
    DEFAULT_PROFILE,
    DEFAULT_PROFILES_FILE,
    DEFAULT_STATE_DIR,
    HARNESS_DIR,
    IGNORED_DIRS,
    MAX_CMD_TIMEOUT,
    MAX_FILE_BYTES,
    MAX_LIST_ITEMS,
    MAX_PAYLOAD_CHARS,
    MAX_PROTOCOL_ERRORS,
    MAX_SEARCH_HITS,
    MAX_WRITE_BYTES,
    WebChatConfig,
    cli_overrides,
    config_from_profile,
    format_config_table,
    format_schema_keys,
    global_config_store,
    load_profiles,
    project_config_store,
    resolve_effective_settings,
    save_dual_preset,
    set_profile_field,
    validate_all_configs,
)
from harness.context_guard import ContextWindowMonitor, SessionRegistry
from harness.diagnostics import collect_doctor_report, format_doctor_report
from harness.driver import WebChatDriver, _norm_url, format_dom_check, format_probe_summary
from harness.dual import (
    DEFAULT_DUAL_PRESETS_FILE,
    DualRunResult,
    format_criteria_checklist,
    format_dual_presets,
    load_acceptance_criteria,
    load_dual_presets,
    make_judge_write_guard,
    run_dual_task,
)
from harness.git_auto import GitAutoCommitter
from harness.languages import SUPPORTED_LANGS, init_vscode_workspace
from harness.management import (
    build_effective_config_dict,
    clean_old_logs,
    export_log_to_markdown,
    format_backups_list,
    format_profiles_validation,
    handle_slash_command,
    init_criteria_file,
    init_project_config,
    list_log_files,
    load_project_config,
    resolve_prompt_slash_command,
    rollback_backup_session,
    save_profile_to_file,
    tail_latest_log,
)
from harness.ux import expand_at_mentions
from harness.payload import detect_transient_chat_error
from harness.protocol import (
    RunLogger,
    ThreadStore,
    _pause_for_hint,
    extract_actions,
    format_tool_result,
    normalize_action,
    read_task,
)
from harness.sandbox import WorkspaceSandbox
from harness.security import AuditLogger
from harness.stats import StatsStore, TaskMetrics
from harness.wizard import run_config_wizard


def _facade(name: str, default: Any) -> Any:
    """Pozwala testom mockować symbole przez patch.object(web_agent_harness, '...')."""
    mod = sys.modules.get("web_agent_harness")
    return getattr(mod, name, default) if mod is not None else default


# ==============================================================================
# 1. PARSER ARGUMENTÓW CLI
# ==============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=f"Web-Chat Agentic Harness v{__version__} — lokalny agent na przeglądarkowym czacie AI (CDP).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("workspace", nargs="?", help="Katalog projektu (jedyny dostępny obszar)")
    p.add_argument("--profile", default=DEFAULT_PROFILE, help="Profil web-chata z profiles.json")
    p.add_argument("--profiles-file", type=Path, default=DEFAULT_PROFILES_FILE, help="Plik z profilami")
    p.add_argument("--list-profiles", action="store_true", help="Wypisz profile i zakończ")
    p.add_argument("--validate-profiles", action="store_true", help="Sprawdź poprawność wszystkich profili w profiles.json")
    p.add_argument("--cdp", default=DEFAULT_CDP_URL, help="Adres CDP przeglądarki")

    d = p.add_argument_group("diagnostyka CDP / DOM (bez wysyłania wiadomości)")
    d.add_argument("--launch-browser", action="store_true",
                   help="Uruchom Edge/Chrome z CDP i osobnym profilem (jeśli port CDP nie nasłuchuje)")
    d.add_argument("--browser", choices=["auto", "edge", "chrome"], default="auto",
                   help="Przeglądarka dla --launch-browser")
    d.add_argument("--list-tabs", action="store_true",
                   help="Wypisz ponumerowaną listę otwartych kart w oknie CDP i zakończ (do --tab / --dev-tab / --judge-tab)")
    d.add_argument("--check", action="store_true", help="Sprawdź selektory profilu na otwartej karcie i zakończ")
    d.add_argument("--doctor", action="store_true", help="Pełna diagnostyka środowiska, narzędzi (dotnet/node/pwsh/python), profili i CDP")
    d.add_argument("--compliance-audit", action="store_true",
                   help="Sprawdzenie licencji pakietów (.venv), skan importów AST i podsumowanie lokalnego sandboxa")
    d.add_argument("--compliance-json", action="store_true",
                   help="Wypisz raport zależności i licencji jako JSON")
    d.add_argument("--probe", action="store_true", help="Uruchom devtools_probe.js przez CDP i wypisz sugerowane selektory")
    d.add_argument("--probe-out", type=Path, help="Zapisz pełny raport JSON z --probe do pliku")
    d.add_argument("--save-profile", metavar="NAZWA",
                   help="Zapisz selektory wykryte przez --probe bezpośrednio do profiles.json pod wskazaną nazwą")

    cf = p.add_argument_group("zunifikowana konfiguracja (globalna ~/.web_agent_harness/config.json + projektowa .harness.json)")
    cf.add_argument("--config-show", action="store_true",
                    help="Pokaż czytelną tabelę wszystkich efektywnych ustawień wraz ze źródłem (default/profile/global/project/preset/cli)")
    cf.add_argument("--config-keys", action="store_true",
                    help="Wypisz pełny słownik dostępnych kluczy konfiguracji, ich typów i opisów")
    cf.add_argument("--config-set", action="append", default=[], metavar="KLUCZ=WARTOŚĆ",
                    help="Ustaw wartość w konfiguracji (można powtórzyć); zakres wybiera --config-scope")
    cf.add_argument("--config-get", metavar="KLUCZ",
                    help="Odczytaj efektywną wartość i źródło pojedynczego klucza konfiguracji")
    cf.add_argument("--config-unset", metavar="KLUCZ",
                    help="Usuń ustawienie z pliku konfiguracji (wróci do niższej warstwy / domyślnej)")
    cf.add_argument("--config-reset", action="store_true",
                    help="Wyczyść plik konfiguracji wskazanego zakresu (--config-scope)")
    cf.add_argument("--config-scope", choices=["auto", "user", "project"], default="auto",
                    help="Zakres zapisu --config-set/--config-unset/--config-reset (auto = project gdy podano workspace, inaczej user)")
    cf.add_argument("--validate-config", action="store_true",
                    help="Sprawdź spójność wszystkich plików konfiguracji (profiles.json, dual_presets.json, config.json, .harness.json)")
    cf.add_argument("--profile-set", nargs=2, metavar=("PROFIL", "KLUCZ=WARTOŚĆ"),
                    help="Zmień pojedyncze pole profilu w profiles.json (np. --profile-set qwen url=http://192.168.1.50:3000)")
    cf.add_argument("--preset-save", metavar="NAZWA",
                    help="Zapisz preset Dual-Chat w dual_presets.json z bieżących flag (--profile, --judge-profile, --tab-mode, ...)")

    g = p.add_argument_group("nadpisania profilu")
    g.add_argument("--url", help="URL czatu lub konkretnego wątku")
    g.add_argument("--input-sel", help="Selektor pola tekstowego")
    g.add_argument("--msg-sel", help="Selektor bąbelka odpowiedzi AI")
    g.add_argument("--send-sel", help="Selektor przycisku wysyłania")
    g.add_argument("--stop-sel", help="Selektor przycisku Stop (widoczny w trakcie generowania)")
    g.add_argument("--code-sel", help="Selektor bloków kodu (domyślnie pre)")
    g.add_argument("--thinking-sel", help="Selektor bloków rozumowania do pominięcia (np. details, model-thoughts)")
    g.add_argument("--frame-sel", help="Selektor <iframe>, jeśli czat jest osadzony")
    g.add_argument("--input-type", choices=["auto", "textarea", "contenteditable"], help="Typ pola tekstowego")
    g.add_argument("--stability", type=float, help="Sekundy bez zmian treści = koniec odpowiedzi")
    g.add_argument("--timeout", type=float, help="Maks. czas oczekiwania na odpowiedź (s)")
    g.add_argument("--max-output-chars", type=int, help="Limit znaków pojedynczego wyniku narzędzia")
    g.add_argument("--max-payload-chars", type=int, help="Twardy limit znaków całego promptu wysyłanego do czatu (0 = bez limitu)")
    g.add_argument("--context-window", type=int, help="Szacowany rozmiar okna kontekstowego modelu w tokenach")
    g.add_argument("--prompt-style", choices=["standard", "compact"],
                   help="Styl promptu systemowego (compact oszczędza ~45% tokenów dla lokalnego Qwena)")
    g.add_argument("--min-delay", type=float, help="Minimalne opóźnienie (s) między kolejnymi turami wysyłanymi do czatu")
    g.add_argument("--jitter", type=float, help="Losowe opóźnienie 0..N s dodawane do --min-delay")
    g.add_argument("--poll-interval", type=float, help="Interwał odpytywania DOM podczas streamu odpowiedzi (s)")
    g.add_argument("--typing-delay-ms", type=int, help="Dodatkowa pauza po wpisaniu promptu przed wysłaniem (ms)")
    g.add_argument("--transport-retries", type=int, help="Liczba ponowień przy przejściowym błędzie transportu/timeout")
    g.add_argument("--retry-backoff", type=float, help="Bazowe opóźnienie przed ponowieniem transportu (s)")

    s = p.add_argument_group("sandbox i pętla")
    s.add_argument("--max-steps", type=int, default=20, help="Limit iteracji na jedno zadanie")
    s.add_argument("--max-tokens", type=int, default=0, help="Budżet szacowanych tokenów na jedno zadanie (0 = bez limitu)")
    s.add_argument("--max-duration-s", type=float, default=0.0, help="Limit czasu trwania jednego zadania w sekundach (0 = bez limitu)")
    s.add_argument("--auto-cmd", action="store_true", help="Automatycznie zatwierdzaj run_command (walidacja nadal działa; PowerShell w --cmd-policy strict nadal wymaga ręcznej zgody)")
    s.add_argument("--turbo", action="store_true", help="Skrót dla trybu szybkiego (--auto-cmd bez pytań o zapis plików; w --cmd-policy strict PowerShell nadal wymaga ręcznej zgody)")
    s.add_argument("--approve-writes", action="store_true", help="Pytaj o zgodę przed każdą edycją pliku")
    s.add_argument("--only-file", default="", metavar="PLIK",
                   help="Ogranicz modyfikacje (write/replace/delete) WYŁĄCZNIE do jednego wskazanego pliku w projekcie")
    s.add_argument("--proposal-out", type=Path, metavar="PLIK.json",
                   help="W trybie podglądu (--dry-run) zapisz proponowane zmiany do JSON (używane przez wtyczkę VS Code do podglądu Diff + akceptacji bloków)")
    s.add_argument("--allow-shell-ops", action="store_true", help="Pozwól na & | ; > < w komendach (niezalecane)")
    s.add_argument("--cmd-policy", choices=["default", "strict", "readonly"], default="default",
                   help="Polityka komend: default (blocklista), strict (allowlista narzędzi dev), readonly (tylko testy/lint/odczyt)")
    s.add_argument("--allow-pwsh", action="store_true",
                   help="Zezwól na kontrolowane pwsh/powershell (-NoProfile -NonInteractive z -File lub Pester/ScriptAnalyzer)")
    s.add_argument("--read-only", action="store_true", help="Tryb tylko do odczytu (blokuje write_file i replace_in_file)")
    s.add_argument("--plan", action="store_true", help="Tryb planowania (jak /plan w Claude Code): tylko odczyt i plan krok po kroku, zero zmian na dysku")
    s.add_argument("--dry-run", action="store_true", help="Tryb symulacji zapisu — pokazuje diffy bez modyfikowania plików")
    s.add_argument("--no-redact-secrets", action="store_true", help="Wyłącz automatyczne maskowanie kluczy/tokenów przed wysłaniem")
    s.add_argument("--allow-sensitive-files", action="store_true", help="Zezwól na dostęp do plików .env, *.key, secrets.json")
    s.add_argument("--max-write-bytes", type=int, default=MAX_WRITE_BYTES, help="Maks. rozmiar zapisywanego pliku (B)")
    s.add_argument("--no-backup", action="store_true", help="Wyłącz automatyczne kopie zapasowe przed edycją plików")
    s.add_argument("--lang", choices=list(SUPPORTED_LANGS), default="auto",
                   help="Wymuś podpowiedzi językowe (domyślnie auto: Python/C#/PowerShell/HTML+JS)")
    s.add_argument("--init-vscode", action="store_true",
                   help="Wygeneruj .vscode/tasks.json dla wskazanego workspace (albo katalogu harnessa) i zakończ")
    s.add_argument("--init-project-config", action="store_true",
                   help="Wygeneruj .harness.json w katalogu projektu (dopasowany do wykrytych języków) i zakończ")
    s.add_argument("--init-criteria", action="store_true",
                   help="Wygeneruj startowy, chroniony plik CRITERIA.md w katalogu projektu i zakończ")
    s.add_argument("--force", action="store_true", help="Nadpisz istniejący plik przy --init-vscode / --init-project-config / --init-criteria")
    s.add_argument("--python", help="Interpreter projektu dla run_command (domyślnie wykrywany .venv w workspace)")
    s.add_argument("--test-cmd", default="", help="Preferowana komenda testów/weryfikacji (wstrzykiwana do promptu i dla /verify)")
    s.add_argument("--lint-cmd", default="", help="Automatyczny hook post-edit: komenda lintera uruchamiana po każdej edycji pliku (np. 'ruff check {file}')")
    s.add_argument("--auto-verify", action="store_true",
                   help="Bramka pre-done: automatycznie uruchom --test-cmd przed zaakceptowaniem done i wróć do modelu przy FAIL")
    s.add_argument("--criteria", action="append", default=[], metavar="ZAŁOŻENIE",
                   help="Zdefiniuj założenie/cel do potwierdzenia przez testy (można powtórzyć wielokrotnie)")
    s.add_argument("--criteria-file", type=Path, metavar="PLIK.md",
                   help="Plik z listą założeń (checklista Markdown / linie tekstu) do weryfikacji przez testy")
    s.add_argument("--auto-commit", action="store_true",
                   help="Automatycznie twórz bezpieczne commity Git w kluczowych etapach (runda DEV, testy Sędziego, zatwierdzenie; nigdy nie commituj sekretów ani git push)")
    s.add_argument("--auto-commit-branch", default="", metavar="GAŁĄŹ",
                   help="Opcjonalna bezpieczna gałąź robocza dla --auto-commit (izoluje commity agenta od main)")
    s.add_argument("--no-fuzzy-edit", action="store_true",
                   help="Wyłącz elastyczne dopasowanie wcięć/spacji w replace_in_file (tylko literalne exact match)")
    s.add_argument("--context-file", action="append", default=[], metavar="PLIK",
                   help="Przypnij plik z workspace do SYSTEM_PROMPT (można powtórzyć do 5 razy)")
    s.add_argument("--cmd-timeout-max", type=int, default=MAX_CMD_TIMEOUT, help="Twardy limit czasu komendy (s)")
    s.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES, help="Maks. rozmiar pliku skanowanego przez search_text (B)")
    s.add_argument("--max-list-items", type=int, default=MAX_LIST_ITEMS, help="Maks. liczba pozycji z list_files")
    s.add_argument("--max-search-hits", type=int, default=MAX_SEARCH_HITS, help="Maks. liczba trafień z search_text")
    s.add_argument("--task", help="Wykonaj pojedyncze zadanie i zakończ (bez trybu interaktywnego)")
    s.add_argument("--task-file", type=Path, help="Wczytaj pojedyncze zadanie z pliku UTF-8 i zakończ")

    du = p.add_argument_group("tryb Dual-Chat (Developer + Sędzia/Tester, wybór kart, okien i presetów)")
    du.add_argument("--dual", action="store_true",
                    help="Uruchom pracę na 2 chatach: Chat 1 (Developer: --profile) + Chat 2 (Sędzia/Tester: --judge-profile)")
    du.add_argument("--dual-preset", help="Gotowa konfiguracja Dual-Chat z dual_presets.json (np. deepseek-dual, qwen-dual)")
    du.add_argument("--dual-presets-file", type=Path, default=DEFAULT_DUAL_PRESETS_FILE, help="Plik z presetami Dual-Chat")
    du.add_argument("--list-dual-presets", action="store_true", help="Wypisz dostępne presety Dual-Chat i zakończ")
    du.add_argument("--wizard", action="store_true",
                    help="Uruchom interaktywny kreator konfiguracji (wybór trybu, modeli, kart/okien i zapis globalny lub projektowy)")
    du.add_argument("--judge-profile", default="gemini",
                    help="Profil drugiego czatu (Sędzia/Tester, np. deepseek, qwen, openwebui, gemini)")
    du.add_argument("--judge-url", help="Opcjonalny jawny URL dla czatu Sędziego/Testera")
    du.add_argument("--judge-cdp", help="Opcjonalny osobny port CDP (drugie okno przeglądarki) dla Sędziego, np. http://127.0.0.1:9223")
    du.add_argument("--tab-mode", choices=["auto", "new", "pick", "existing"], default="auto",
                    help="Tryb wyboru kart: auto | new (nowe karty) | pick (wybierz interaktywnie) | existing (tylko otwarte)")
    du.add_argument("--pick-tabs", action="store_true",
                    help="Interaktywnie wskaż, na których kartach/wątkach mają pracować czaty (skrót dla --tab-mode pick)")
    du.add_argument("--tab", "--dev-tab", dest="dev_tab", type=int, metavar="NR",
                    help="Numer (1..N) istniejącej karty CDP dla pojedynczego czatu lub Developera (z --list-tabs)")
    du.add_argument("--judge-tab", type=int, metavar="NR",
                    help="Numer (1..N) istniejącej karty CDP dla Sędziego/Testera w trybie --dual")
    du.add_argument("--judge-python", help="Opcjonalne drugie środowisko Python dla Sędziego/Testera (domyślnie jak --python / .venv)")
    du.add_argument("--max-rounds", type=int, default=3,
                    help="Maks. liczba rund poprawkowych Developer <-> Sędzia (0 = bez limitu, jak --until-approved)")
    du.add_argument("--until-approved", action="store_true",
                    help="Wieczna pętla Dual-Chat: powtarzaj rundy aż Sędzia potwierdzi wszystkie założenia i brak elementów do poprawy")
    du.add_argument("--max-stagnation-rounds", type=int, default=3,
                    help="Bezpiecznik stagnacji w --until-approved: pauza na podpowiedź po N rundach z identycznymi uwagami")
    du.add_argument("--loop-cooldown", type=float, default=1.5,
                    help="Pauza (s) między kolejnymi rundami poprawkowymi w --until-approved")
    du.add_argument("--judge-max-steps", type=int, default=15, help="Limit kroków Sędziego w jednej rundzie")
    du.add_argument("--judge-can-edit-all", action="store_true",
                    help="Zezwól Sędziemu na edycję dowolnych plików (domyślnie tylko pliki testowe)")
    du.add_argument("--no-pwsh", action="store_true",
                    help="Wyłącz automatyczny dostęp PowerShell (--allow-pwsh) w trybie --dual")
    du.add_argument("--dual-report", type=Path, metavar="PLIK.md",
                    help="Zapisz raport Markdown z przebiegu rund Developer <-> Sędzia")

    t = p.add_argument_group("wątek i logi")
    t.add_argument("--new-thread", action="store_true", help="Zacznij nowy wątek (zapomnij przypisany)")
    t.add_argument("--no-bind", action="store_true", help="Nie zapamiętuj URL wątku dla projektu")
    t.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="Katalog stanu (konfiguracja, wątki, logi, statystyki, backupy)")
    t.add_argument("--log-file", type=Path, help="Plik logu przebiegu (domyślnie <state-dir>/logs/...)")
    t.add_argument("--no-wait", action="store_true", help="Nie czekaj na ENTER po podłączeniu do przeglądarki")

    m = p.add_argument_group("zarządzanie harnesem i statystyki")
    m.add_argument("--stats", action="store_true", help="Pokaż raport statystyk zadań i zakończ")
    m.add_argument("--stats-profile", help="Filtruj --stats do jednego profilu")
    m.add_argument("--stats-days", type=int, help="Filtruj --stats do ostatnich N dni")
    m.add_argument("--stats-json", action="store_true", help="Wypisz --stats jako JSON")
    m.add_argument("--stats-export", type=Path, metavar="PLIK.csv", help="Wyeksportuj statystyki do pliku CSV")
    m.add_argument("--stats-html", type=Path, metavar="PLIK.html", help="Wygeneruj lokalny dashboard HTML ze statystykami")
    m.add_argument("--reset-stats", action="store_true", help="Wyczyść lokalny plik statystyk stats.jsonl")
    m.add_argument("--threads", action="store_true", help="Wypisz przypisane wątki (profil + projekt -> URL)")
    m.add_argument("--unbind", action="store_true", help="Usuń przypisany wątek dla --profile i workspace")
    m.add_argument("--unbind-all", action="store_true", help="Usuń wszystkie przypisania wątków")
    m.add_argument("--list-logs", action="store_true", help="Wypisz ostatnie pliki logów")
    m.add_argument("--tail-log", nargs="?", const=40, type=int, help="Pokaż ostatnie N linii najnowszego logu")
    m.add_argument("--export-log", nargs="?", const="", metavar="LOG_FILE",
                   help="Wyeksportuj wskazany (lub najnowszy) log sesji do czytelnego pliku Markdown")
    m.add_argument("--export-out", type=Path, help="Plik docelowy .md dla --export-log")
    m.add_argument("--clean-logs", type=int, metavar="DNI", help="Usuń logi starsze niż N dni")
    m.add_argument("--list-backups", action="store_true", help="Wypisz sesje automatycznych kopii zapasowych")
    m.add_argument("--sessions", action="store_true", help="Wypisz ostatnie zapisane sesje (do wznowienia przez --resume)")
    m.add_argument("--resume", nargs="?", const="", metavar="SESSION_ID",
                   help="Wznów ostatnią (lub wskazaną) sesję projektu z automatycznym briefem handoff")
    m.add_argument("--rollback", nargs="?", const="", metavar="SESSION_ID",
                   help="Przywróć pliki ze wskazanej (albo najnowszej) sesji kopii zapasowej")
    m.add_argument("--rollback-last", action="store_true", help="Przy --rollback cofnij tylko ostatnią edycję")
    m.add_argument("--audit", nargs="?", const=30, type=int, metavar="N",
                   help="Pokaż ostatnie N wpisów z dziennika audytu bezpieczeństwa (audit.jsonl)")
    m.add_argument("--audit-rejected", action="store_true", help="Przy --audit pokaż tylko zablokowane operacje")
    m.add_argument("--show-config", action="store_true", help="Wypisz efektywną konfigurację (profil + CLI + sandbox) jako JSON")
    return p


# ==============================================================================
# 2. SCALANIE WARSTW KONFIGURACJI (GLOBAL -> PROJECT -> PRESET -> CLI)
# ==============================================================================


def _flag_given(raw_argv: list[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(flag + "=") for tok in raw_argv)


def _apply_config_dict(
    args: argparse.Namespace,
    raw_argv: list[str],
    cfg_dict: dict[str, Any],
    chat_overrides: dict[str, Any],
    extra_ignored: list[str],
) -> None:
    """Nakłada pojedynczą warstwę (global lub project) na args, zachowując pierwszeństwo flag CLI."""
    if "profile" in cfg_dict and not _flag_given(raw_argv, "--profile"):
        args.profile = str(cfg_dict["profile"])
    if "cdp" in cfg_dict and cfg_dict["cdp"] and not _flag_given(raw_argv, "--cdp"):
        args.cdp = str(cfg_dict["cdp"])
    if "lang" in cfg_dict and not _flag_given(raw_argv, "--lang"):
        args.lang = str(cfg_dict["lang"])
    if "cmd_policy" in cfg_dict and not _flag_given(raw_argv, "--cmd-policy"):
        args.cmd_policy = str(cfg_dict["cmd_policy"])
    if "max_steps" in cfg_dict and not _flag_given(raw_argv, "--max-steps"):
        args.max_steps = int(cfg_dict["max_steps"])
    if "max_tokens" in cfg_dict and not _flag_given(raw_argv, "--max-tokens"):
        args.max_tokens = int(cfg_dict["max_tokens"])
    if "max_duration_s" in cfg_dict and not _flag_given(raw_argv, "--max-duration-s"):
        args.max_duration_s = float(cfg_dict["max_duration_s"])
    if "dry_run" in cfg_dict and not _flag_given(raw_argv, "--dry-run"):
        args.dry_run = bool(cfg_dict["dry_run"])
    if "python" in cfg_dict and cfg_dict["python"] and not _flag_given(raw_argv, "--python"):
        args.python = str(cfg_dict["python"])
    if "allow_pwsh" in cfg_dict and not _flag_given(raw_argv, "--allow-pwsh"):
        args.allow_pwsh = bool(cfg_dict["allow_pwsh"])
    if "read_only" in cfg_dict and not _flag_given(raw_argv, "--read-only"):
        args.read_only = bool(cfg_dict["read_only"])
    if "approve_writes" in cfg_dict and not _flag_given(raw_argv, "--approve-writes"):
        args.approve_writes = bool(cfg_dict["approve_writes"])
    if "auto_cmd" in cfg_dict and not _flag_given(raw_argv, "--auto-cmd"):
        args.auto_cmd = bool(cfg_dict["auto_cmd"])
    if "test_command" in cfg_dict and not _flag_given(raw_argv, "--test-cmd"):
        args.test_cmd = str(cfg_dict["test_command"] or "")
    if "lint_command" in cfg_dict and not _flag_given(raw_argv, "--lint-cmd"):
        args.lint_cmd = str(cfg_dict["lint_command"] or "")
    if "plan_mode" in cfg_dict and not _flag_given(raw_argv, "--plan"):
        args.plan = bool(cfg_dict["plan_mode"])
    if "auto_verify" in cfg_dict and not _flag_given(raw_argv, "--auto-verify"):
        args.auto_verify = bool(cfg_dict["auto_verify"])
    if "auto_commit" in cfg_dict and not _flag_given(raw_argv, "--auto-commit"):
        args.auto_commit = bool(cfg_dict["auto_commit"])
    if "auto_commit_branch" in cfg_dict and not _flag_given(raw_argv, "--auto-commit-branch"):
        args.auto_commit_branch = str(cfg_dict["auto_commit_branch"] or "")
    if isinstance(cfg_dict.get("acceptance_criteria"), list):
        args._config_criteria = [str(x) for x in cfg_dict["acceptance_criteria"] if str(x).strip()]
    if "allow_fuzzy_edit" in cfg_dict and not _flag_given(raw_argv, "--no-fuzzy-edit"):
        args.no_fuzzy_edit = not bool(cfg_dict["allow_fuzzy_edit"])
    if "build_command" in cfg_dict:
        args._build_cmd = str(cfg_dict["build_command"] or "")
    if isinstance(cfg_dict.get("context_files"), list):
        merged_cf = [str(x) for x in cfg_dict["context_files"] if str(x).strip()]
        for cli_cf in (getattr(args, "context_file", None) or []):
            if cli_cf not in merged_cf:
                merged_cf.append(cli_cf)
        args.context_file = merged_cf
    if "dual" in cfg_dict and not _flag_given(raw_argv, "--dual"):
        args.dual = bool(cfg_dict["dual"])
    if "dual_preset" in cfg_dict and not _flag_given(raw_argv, "--dual-preset"):
        args.dual_preset = str(cfg_dict["dual_preset"] or "")
    if "judge_profile" in cfg_dict and not _flag_given(raw_argv, "--judge-profile"):
        args.judge_profile = str(cfg_dict["judge_profile"])
    if "judge_url" in cfg_dict and not _flag_given(raw_argv, "--judge-url"):
        args.judge_url = str(cfg_dict["judge_url"] or "")
    if "judge_cdp" in cfg_dict and not _flag_given(raw_argv, "--judge-cdp"):
        args.judge_cdp = str(cfg_dict["judge_cdp"] or "")
    if "judge_python" in cfg_dict and not _flag_given(raw_argv, "--judge-python"):
        args.judge_python = str(cfg_dict["judge_python"] or "")
    if "max_rounds" in cfg_dict and not _flag_given(raw_argv, "--max-rounds"):
        args.max_rounds = int(cfg_dict["max_rounds"])
    if "until_approved" in cfg_dict and not _flag_given(raw_argv, "--until-approved"):
        args.until_approved = bool(cfg_dict["until_approved"])
    if "max_stagnation_rounds" in cfg_dict and not _flag_given(raw_argv, "--max-stagnation-rounds"):
        args.max_stagnation_rounds = int(cfg_dict["max_stagnation_rounds"])
    if "loop_cooldown_seconds" in cfg_dict and not _flag_given(raw_argv, "--loop-cooldown"):
        args.loop_cooldown = float(cfg_dict["loop_cooldown_seconds"])
    if "tab_mode" in cfg_dict and not _flag_given(raw_argv, "--tab-mode") and not _flag_given(raw_argv, "--pick-tabs"):
        args.tab_mode = str(cfg_dict["tab_mode"])
    if "dev_tab" in cfg_dict and int(cfg_dict["dev_tab"] or 0) > 0 and not _flag_given(raw_argv, "--tab") and not _flag_given(raw_argv, "--dev-tab"):
        args.dev_tab = int(cfg_dict["dev_tab"])
    if "judge_tab" in cfg_dict and int(cfg_dict["judge_tab"] or 0) > 0 and not _flag_given(raw_argv, "--judge-tab"):
        args.judge_tab = int(cfg_dict["judge_tab"])

    for k in CHAT_CONFIG_KEYS:
        if k in cfg_dict and cfg_dict[k] is not None:
            chat_overrides[k] = cfg_dict[k]

    if isinstance(cfg_dict.get("ignored_dirs"), list):
        for d in cfg_dict["ignored_dirs"]:
            ds = str(d).strip()
            if ds and ds not in extra_ignored:
                extra_ignored.append(ds)


def _apply_project_config(
    args: argparse.Namespace,
    raw_argv: list[str],
    project_cfg: dict[str, Any],
    global_cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Scala global config.json -> projekt .harness.json -> flagi CLI (CLI wygrywa)."""
    chat_overrides: dict[str, Any] = {}
    extra_ignored: list[str] = []
    if global_cfg:
        _apply_config_dict(args, raw_argv, global_cfg, chat_overrides, extra_ignored)
    if project_cfg:
        _apply_config_dict(args, raw_argv, project_cfg, chat_overrides, extra_ignored)
    for k, v in cli_overrides(args).items():
        if v is not None:
            chat_overrides[k] = v
    return chat_overrides, extra_ignored


def _extract_explicit_cli_values(args: argparse.Namespace, raw_argv: list[str]) -> dict[str, Any]:
    """Zbiera wartości jawnie podane w CLI — potrzebne do kolumny źródeł w `--config-show`."""
    mapping = [
        ("--profile", "profile", args.profile),
        ("--cdp", "cdp", args.cdp),
        ("--lang", "lang", args.lang),
        ("--cmd-policy", "cmd_policy", args.cmd_policy),
        ("--allow-pwsh", "allow_pwsh", args.allow_pwsh),
        ("--read-only", "read_only", args.read_only),
        ("--plan", "plan_mode", getattr(args, "plan", False)),
        ("--dry-run", "dry_run", args.dry_run),
        ("--approve-writes", "approve_writes", args.approve_writes),
        ("--auto-cmd", "auto_cmd", args.auto_cmd),
        ("--no-fuzzy-edit", "allow_fuzzy_edit", not args.no_fuzzy_edit),
        ("--python", "python", args.python),
        ("--max-steps", "max_steps", args.max_steps),
        ("--max-tokens", "max_tokens", args.max_tokens),
        ("--max-duration-s", "max_duration_s", args.max_duration_s),
        ("--test-cmd", "test_command", args.test_cmd),
        ("--lint-cmd", "lint_command", getattr(args, "lint_cmd", "")),
        ("--auto-verify", "auto_verify", args.auto_verify),
        ("--auto-commit", "auto_commit", args.auto_commit),
        ("--auto-commit-branch", "auto_commit_branch", args.auto_commit_branch),
        ("--dual", "dual", args.dual),
        ("--dual-preset", "dual_preset", args.dual_preset),
        ("--judge-profile", "judge_profile", args.judge_profile),
        ("--judge-url", "judge_url", args.judge_url),
        ("--judge-cdp", "judge_cdp", args.judge_cdp),
        ("--judge-python", "judge_python", args.judge_python),
        ("--max-rounds", "max_rounds", args.max_rounds),
        ("--until-approved", "until_approved", args.until_approved),
        ("--max-stagnation-rounds", "max_stagnation_rounds", args.max_stagnation_rounds),
        ("--loop-cooldown", "loop_cooldown_seconds", args.loop_cooldown),
        ("--tab-mode", "tab_mode", args.tab_mode),
        ("--pick-tabs", "tab_mode", "pick"),
        ("--tab", "dev_tab", args.dev_tab),
        ("--dev-tab", "dev_tab", args.dev_tab),
        ("--judge-tab", "judge_tab", args.judge_tab),
        ("--prompt-style", "prompt_style", args.prompt_style),
        ("--max-output-chars", "max_output_chars", args.max_output_chars),
        ("--max-payload-chars", "max_payload_chars", args.max_payload_chars),
        ("--context-window", "context_window_tokens", args.context_window),
        ("--min-delay", "min_turn_delay_seconds", args.min_delay),
        ("--jitter", "turn_delay_jitter_seconds", args.jitter),
        ("--poll-interval", "poll_interval_seconds", args.poll_interval),
        ("--transport-retries", "transport_retries", args.transport_retries),
        ("--retry-backoff", "retry_backoff_seconds", args.retry_backoff),
    ]
    out: dict[str, Any] = {}
    for flag, key, val in mapping:
        if _flag_given(raw_argv, flag) and val is not None:
            out[key] = val
    return out


# ==============================================================================
# 3. OBSŁUGA KOMEND KONFIGURACJI I ZARZĄDZANIA
# ==============================================================================


def _resolve_target_store(args: argparse.Namespace) -> tuple[Any, str]:
    scope = args.config_scope
    if scope == "auto":
        scope = "project" if args.workspace else "user"
    if scope == "project":
        if not args.workspace:
            raise ValueError("Zakres --config-scope project wymaga podania katalogu projektu (workspace).")
        ws = Path(args.workspace).resolve()
        if not ws.is_dir():
            raise ValueError(f"Katalog projektu nie istnieje: {ws}")
        return project_config_store(ws), f"projekt ({ws / '.harness.json'})"
    store = global_config_store(args.state_dir)
    return store, f"globalna ({store.path})"


def _handle_config_commands(
    args: argparse.Namespace,
    raw_argv: list[str],
    profiles: dict[str, dict[str, Any]],
) -> int | None:
    """Obsługuje --config-keys, --validate-config, --config-set/get/unset/reset/show, --profile-set, --preset-save."""
    if args.config_keys:
        print(format_schema_keys())
        return 0

    if args.validate_config:
        ws = Path(args.workspace) if args.workspace and Path(args.workspace).is_dir() else None
        report, ok = validate_all_configs(args.profiles_file, args.dual_presets_file, args.state_dir, workspace=ws)
        print(report)
        return 0 if ok else 1

    if args.profile_set:
        prof_name, kv = args.profile_set
        if "=" not in kv:
            print("[BŁĄD] Użycie: --profile-set <profil> <klucz>=<wartość>", file=sys.stderr)
            return 2
        key, raw_val = kv.split("=", 1)
        try:
            dest, coerced = set_profile_field(args.profiles_file, prof_name, key.strip(), raw_val.strip())
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[CONFIG] Profil '{prof_name}': ustawiono {key.strip()} = {coerced!r} w {dest}")
        return 0

    if args.preset_save:
        try:
            dest = save_dual_preset(
                args.dual_presets_file,
                name=args.preset_save,
                dev_profile=args.profile,
                judge_profile=args.judge_profile,
                tab_mode="pick" if args.pick_tabs else (args.tab_mode or "new"),
                prompt_style=args.prompt_style or "standard",
                max_rounds=args.max_rounds,
                judge_cdp=args.judge_cdp or "",
            )
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[CONFIG] Zapisano preset Dual-Chat '{args.preset_save}' (DEV={args.profile}, JUDGE={args.judge_profile}) w {dest}")
        return 0

    if args.config_set:
        try:
            store, label = _resolve_target_store(args)
            for item in args.config_set:
                if "=" not in item:
                    raise ValueError(f"Oczekiwano formatu KLUCZ=WARTOŚĆ (otrzymano: {item!r}).")
                key, raw_val = item.split("=", 1)
                val = store.set_value(key.strip(), raw_val.strip())
                print(f"[CONFIG] ({label}) {key.strip()} = {val!r}")
            return 0
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2

    if args.config_unset:
        try:
            store, label = _resolve_target_store(args)
            removed = store.unset(args.config_unset.strip())
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(
            f"[CONFIG] ({label}) Usunięto klucz '{args.config_unset}'."
            if removed
            else f"[CONFIG] ({label}) Klucz '{args.config_unset}' nie był ustawiony."
        )
        return 0

    if args.config_reset:
        try:
            store, label = _resolve_target_store(args)
            removed = store.reset()
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[CONFIG] ({label}) Zresetowano plik konfiguracji." if removed else f"[CONFIG] ({label}) Brak pliku do usunięcia.")
        return 0

    if args.config_show or args.config_get:
        g_store = global_config_store(args.state_dir)
        g_cfg = g_store.load(warn=lambda m: print(m, file=sys.stderr))
        p_store = project_config_store(Path(args.workspace)) if args.workspace and Path(args.workspace).is_dir() else None
        p_cfg = p_store.load(warn=lambda m: print(m, file=sys.stderr)) if p_store else {}
        cli_vals = _extract_explicit_cli_values(args, raw_argv)

        eff_preset_name = cli_vals.get("dual_preset") or p_cfg.get("dual_preset") or g_cfg.get("dual_preset") or ""
        preset_cfg = None
        if eff_preset_name:
            try:
                presets = load_dual_presets(args.dual_presets_file)
                preset_cfg = presets.get(str(eff_preset_name))
            except ValueError:
                preset_cfg = None

        eff_profile = str(
            cli_vals.get("profile")
            or (preset_cfg.get("dev_profile") if preset_cfg else "")
            or p_cfg.get("profile")
            or g_cfg.get("profile")
            or DEFAULT_PROFILE
        )
        resolved = resolve_effective_settings(
            global_cfg=g_cfg,
            project_cfg=p_cfg,
            preset_cfg=preset_cfg,
            preset_name=str(eff_preset_name),
            profile_data=profiles.get(eff_profile),
            profile_name=eff_profile,
            cli_values=cli_vals,
        )
        if args.config_get:
            key = args.config_get.strip()
            if key not in resolved.values:
                print(f"[BŁĄD] Nieznany klucz '{key}'. Użyj `--config-keys`, aby zobaczyć listę.", file=sys.stderr)
                return 2
            print(f"{key} = {resolved.values[key]!r}  [źródło: {resolved.origins[key]}]")
            return 0
        print(format_config_table(resolved, global_path=g_store.path, project_path=p_store.path if p_store else None))
        return 0

    return None


def _handle_management_commands(args: argparse.Namespace, cfg: WebChatConfig, parser: argparse.ArgumentParser) -> int | None:
    """Obsługuje flagi zarządzania (bez uruchamiania przeglądarki). None = brak flagi zarządzania."""
    stats_store = StatsStore(args.state_dir / "stats.jsonl")
    thread_store = ThreadStore(args.state_dir / "threads.json")
    logs_dir = args.state_dir / "logs"
    backups_dir = args.state_dir / "backups"

    if args.reset_stats:
        removed = stats_store.reset()
        print("[STATS] Wyczyszczono stats.jsonl." if removed else "[STATS] Brak pliku statystyk do usunięcia.")
        return 0

    if args.stats or args.stats_export or args.stats_html:
        recs = stats_store.load(profile=args.stats_profile, days=args.stats_days)
        if args.stats_export:
            n = StatsStore.export_csv(recs, args.stats_export)
            print(f"[STATS] Wyeksportowano {n} rekordów do {args.stats_export}")
        if args.stats_html:
            audit_entries = AuditLogger(args.state_dir / "audit.jsonl").load(limit=50)
            n = StatsStore.export_html(recs, args.stats_html, audit_entries=audit_entries)
            print(f"[STATS] Wygenerowano dashboard HTML ({n} rekordów): {args.stats_html}")
        if not args.stats:
            return 0
        summary = StatsStore.aggregate(recs)
        print(json.dumps(summary, ensure_ascii=False, indent=2) if args.stats_json else StatsStore.format_report(summary, recent=recs))
        return 0

    if args.threads:
        rows = thread_store.list_all()
        if not rows:
            print("[WĄTKI] Brak przypisanych wątków.")
        else:
            print("Przypisane wątki (profil :: workspace -> URL):")
            for r in rows:
                print(f"  {r['profile']:10} | {r['updated']} | {r['workspace']}\n             -> {r['url']}")
        return 0

    if args.unbind_all:
        n = thread_store.clear()
        print(f"[WĄTKI] Usunięto wszystkie przypisania ({n}).")
        return 0

    if args.unbind:
        if not args.workspace:
            parser.error("--unbind wymaga podania katalogu workspace")
        ok = thread_store.remove(cfg.name, Path(args.workspace))
        print("[WĄTKI] Usunięto przypisanie wątku." if ok else "[WĄTKI] Brak przypisania dla tego profilu i projektu.")
        return 0

    if args.list_logs:
        logs = list_log_files(logs_dir)
        if not logs:
            print("[LOGI] Brak plików logów.")
        else:
            for item in logs:
                print(f"  {item['modified']} | {item['bytes']:>8} B | {item['name']}")
        return 0

    if args.tail_log is not None:
        p, content = tail_latest_log(logs_dir, lines=args.tail_log)
        if p is None:
            print("[LOGI] Brak plików logów.")
        else:
            print(f"=== {p} (ostatnie {args.tail_log} linii) ===")
            print(content)
        return 0

    if args.export_log is not None:
        if args.export_log:
            src_log = Path(args.export_log)
        else:
            latest = list_log_files(logs_dir, limit=1)
            if not latest:
                print("[LOGI] Brak plików logów do eksportu.", file=sys.stderr)
                return 2
            src_log = Path(latest[0]["path"])
        if not src_log.is_file():
            print(f"[BŁĄD] Plik logu nie istnieje: {src_log}", file=sys.stderr)
            return 2
        out_md = args.export_out or src_log.with_suffix(".md")
        sections = export_log_to_markdown(src_log, out_md)
        print(f"[LOGI] Wyeksportowano {sections} sekcji do Markdown: {out_md}")
        return 0

    if args.clean_logs is not None:
        removed = clean_old_logs(logs_dir, older_than_days=args.clean_logs)
        print(f"[LOGI] Usunięto {removed} plików logów starszych niż {args.clean_logs} dni.")
        return 0

    if args.list_backups:
        print(format_backups_list(backups_dir))
        return 0

    if args.sessions:
        reg = SessionRegistry(args.state_dir / "sessions")
        ws_filter = Path(args.workspace) if args.workspace and Path(args.workspace).is_dir() else None
        print(SessionRegistry.format_sessions_table(reg.list_sessions(limit=20, workspace=ws_filter)))
        return 0

    if args.rollback is not None:
        try:
            actions = rollback_backup_session(backups_dir, session_id=args.rollback or None, last_only=args.rollback_last)
        except (ValueError, PermissionError, FileNotFoundError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        if not actions:
            print("[BACKUPS] Brak niewycofanych edycji w wybranej sesji.")
        else:
            for a in actions:
                print(f"  [OK] {a}")
        return 0

    if args.audit is not None:
        al = AuditLogger(args.state_dir / "audit.jsonl")
        entries = al.load(limit=args.audit, only_rejected=args.audit_rejected)
        print(AuditLogger.format_entries(entries))
        return 0

    if args.show_config:
        sb = None
        if args.workspace:
            try:
                sb = WorkspaceSandbox(
                    root=Path(args.workspace),
                    auto_approve_cmd=args.auto_cmd,
                    approve_writes=args.approve_writes,
                    allow_shell_ops=args.allow_shell_ops,
                    cmd_policy=args.cmd_policy,
                    allow_pwsh=args.allow_pwsh,
                    read_only=args.read_only,
                    redact_outbound_secrets=not args.no_redact_secrets,
                    allow_sensitive_files=args.allow_sensitive_files,
                    lang=args.lang,
                    python=args.python,
                    max_output_chars=cfg.max_output_chars,
                    max_cmd_timeout=args.cmd_timeout_max,
                    max_file_bytes=args.max_file_bytes,
                    max_write_bytes=args.max_write_bytes,
                    max_list_items=args.max_list_items,
                    max_search_hits=args.max_search_hits,
                    test_command=getattr(args, "test_cmd", ""),
                    build_command=getattr(args, "_build_cmd", ""),
                    allow_fuzzy_edit=not bool(getattr(args, "no_fuzzy_edit", False)),
                )
            except ValueError as exc:
                print(f"[BŁĄD] {exc}", file=sys.stderr)
                return 2
        print(json.dumps(build_effective_config_dict(cfg, sb), ensure_ascii=False, indent=2))
        return 0

    return None


# ==============================================================================
# 4. DIAGNOSTYKA I SESJE (SINGLE-CHAT ORAZ DUAL-CHAT)
# ==============================================================================


def _run_diagnostic(args: argparse.Namespace, cfg: WebChatConfig, profiles: dict[str, dict[str, Any]] | None = None) -> int:
    driver_cls = _facade("WebChatDriver", WebChatDriver)
    driver = driver_cls(cfg, cdp_url=args.cdp, force_new=False)
    try:
        driver.start(wait_for_user=False, allow_any_tab=bool(args.probe))
        if args.probe:
            report = driver.run_probe()
            target_name = args.save_profile or cfg.name
            print(format_probe_summary(target_name, driver.current_url(), report))
            if args.probe_out:
                args.probe_out.parent.mkdir(parents=True, exist_ok=True)
                args.probe_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"\n[PROBE] Zapisano pełny raport JSON: {args.probe_out}")
            if args.save_profile:
                sug = dict(report.get("suggested") or {})
                patch = {
                    "url": driver.current_url(),
                    "input_selector": sug.get("input_selector") or "textarea",
                    "send_button_selector": sug.get("send_button_selector") or "",
                    "assistant_msg_selector": sug.get("assistant_msg_selector") or "",
                    "stop_button_selector": sug.get("stop_button_selector") or "",
                    "code_block_selector": sug.get("code_block_selector") or "pre",
                    "thinking_selector": sug.get("thinking_selector") or "",
                    "frame_selector": sug.get("frame_selector") or "",
                    "input_type": sug.get("input_type") or "auto",
                }
                saved_to = save_profile_to_file(args.profiles_file, args.save_profile, patch, base_profiles=profiles)
                print(f"\n[PROBE] Zapisano profil '{args.save_profile}' do {saved_to} (kopia zapasowa .bak utworzona).")
            return 0
        report = driver.inspect_dom()
        print(format_dom_check(cfg, report))
        return 0 if report.get("ok") else 1
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 1
    finally:
        driver.close()


def _dual_helpers() -> dict[str, Any]:
    return {
        "run_agent_task": _facade("run_agent_task", run_agent_task),
        "extract_actions": extract_actions,
        "normalize_action": normalize_action,
        "detect_transient_chat_error": detect_transient_chat_error,
        "format_tool_result": format_tool_result,
        "pause_for_hint": _pause_for_hint,
        "max_protocol_errors": MAX_PROTOCOL_ERRORS,
        "max_payload_chars": MAX_PAYLOAD_CHARS,
    }


def _run_dual_session(
    args: argparse.Namespace,
    dev_cfg: WebChatConfig,
    profiles: dict[str, dict[str, Any]],
    single_task: str | None,
    extra_ignored: list[str],
) -> int:
    """Tryb Dual-Chat: Chat 1 (Developer) + Chat 2 (Sędzia/Tester) na 2 kartach lub 2 oknach CDP."""
    driver_cls = _facade("WebChatDriver", WebChatDriver)
    launch_fn = _facade("launch_cdp_browser", launch_cdp_browser)

    judge_overrides = {k: v for k, v in cli_overrides(args).items() if k != "url"}
    if args.judge_url:
        judge_overrides["url"] = args.judge_url
    try:
        judge_cfg = config_from_profile(args.judge_profile, profiles, judge_overrides, warn=lambda m: print(m, file=sys.stderr))
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    effective_pwsh = not bool(getattr(args, "no_pwsh", False))
    try:
        backup_dir = None if args.no_backup else (
            args.state_dir / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}_{Path(args.workspace).resolve().name}_dual"
        )
        audit_logger = AuditLogger(args.state_dir / "audit.jsonl")
        common_sb_kwargs: dict[str, Any] = {
            "root": Path(args.workspace),
            "auto_approve_cmd": bool(args.auto_cmd or getattr(args, "turbo", False)),
            "approve_writes": False if getattr(args, "turbo", False) else args.approve_writes,
            "allow_shell_ops": args.allow_shell_ops,
            "cmd_policy": args.cmd_policy,
            "allow_pwsh": effective_pwsh,
            "read_only": args.read_only,
            "dry_run": bool(args.dry_run or getattr(args, "proposal_out", None)),
            "redact_outbound_secrets": not args.no_redact_secrets,
            "allow_sensitive_files": args.allow_sensitive_files,
            "lang": args.lang,
            "max_cmd_timeout": args.cmd_timeout_max,
            "max_file_bytes": args.max_file_bytes,
            "max_write_bytes": args.max_write_bytes,
            "max_list_items": args.max_list_items,
            "max_search_hits": args.max_search_hits,
            "backup_dir": backup_dir,
            "audit_logger": audit_logger,
            "extra_ignored_dirs": extra_ignored,
            "test_command": getattr(args, "test_cmd", ""),
            "build_command": getattr(args, "_build_cmd", ""),
            "lint_command": getattr(args, "lint_cmd", ""),
            "plan_mode": bool(getattr(args, "plan", False)),
            "context_files": getattr(args, "context_file", None) or [],
            "only_file": getattr(args, "only_file", "") or "",
            "proposal_file": getattr(args, "proposal_out", None),
            "allow_fuzzy_edit": not bool(getattr(args, "no_fuzzy_edit", False)),
        }
        dev_sandbox = WorkspaceSandbox(**common_sb_kwargs, python=args.python, max_output_chars=dev_cfg.max_output_chars)
        judge_sandbox = WorkspaceSandbox(
            **common_sb_kwargs,
            python=args.judge_python or args.python,
            max_output_chars=judge_cfg.max_output_chars,
            write_guard=make_judge_write_guard(allow_all_writes=bool(args.judge_can_edit_all)),
        )
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    dev_base_url = str(profiles[args.profile].get("url") or dev_cfg.url)
    judge_base_url = str(profiles[args.judge_profile].get("url") or judge_cfg.url)
    store = ThreadStore(args.state_dir / "threads.json")
    dev_store_key = f"{dev_cfg.name}:dev"
    judge_store_key = f"{judge_cfg.name}:judge"
    if not args.url and not args.new_thread:
        bound_dev = store.get(dev_store_key, dev_sandbox.root)
        if bound_dev:
            dev_cfg = dataclasses.replace(dev_cfg, url=bound_dev)
            print(f"[WĄTEK:DEV] Wznawiam wątek Developera: {bound_dev}")
    if not args.judge_url and not args.new_thread:
        bound_judge = store.get(judge_store_key, judge_sandbox.root)
        if bound_judge:
            judge_cfg = dataclasses.replace(judge_cfg, url=bound_judge)
            print(f"[WĄTEK:JUDGE] Wznawiam wątek Sędziego: {bound_judge}")

    for role_lbl, c in (("Developer", dev_cfg), ("Sędzia/Tester", judge_cfg)):
        probs = c.validate()
        if probs:
            print(f"[BŁĄD] Profil '{c.name}' ({role_lbl}) jest niekompletny:", file=sys.stderr)
            for prob in probs:
                print(f"  - {prob}", file=sys.stderr)
            return 2

    log_path = args.log_file or (args.state_dir / "logs" / f"{time.strftime('%Y%m%d-%H%M%S')}_{dev_sandbox.root.name}_dual.log")
    logger = RunLogger(log_path)
    stats_store = StatsStore(args.state_dir / "stats.jsonl")
    session_registry = SessionRegistry(args.state_dir / "sessions")
    session_id = f"dual_{time.strftime('%Y%m%d-%H%M%S')}_{dev_sandbox.root.name}"
    session_metrics: list[TaskMetrics] = []
    resume_brief = ""
    if getattr(args, "resume", None) is not None:
        prev_sess = session_registry.load_session(args.resume or None, workspace=dev_sandbox.root)
        if prev_sess:
            resume_brief = str(prev_sess.get("handoff_brief") or "").strip()
            print(f"[RESUME] Załadowano stan poprzedniej sesji: {prev_sess.get('session_id')} ({prev_sess.get('updated')})")
        else:
            print("[RESUME] Nie znaleziono poprzedniej sesji dla tego projektu — startuję na czysto.")

    effective_tab_mode = "pick" if getattr(args, "pick_tabs", False) else (getattr(args, "tab_mode", "auto") or "auto")
    if args.new_thread and effective_tab_mode == "auto":
        effective_tab_mode = "new"
    judge_cdp_url = getattr(args, "judge_cdp", None) or args.cdp
    same_cdp_window = judge_cdp_url.rstrip("/") == args.cdp.rstrip("/")

    if args.launch_browser and not same_cdp_window:
        try:
            jinfo = launch_fn(
                cdp_url=judge_cdp_url,
                user_data_dir=profile_dir_for_cdp(args.state_dir, judge_cdp_url),
                start_url=judge_cfg.url,
                browser=args.browser,
            )
            print(f"[BROWSER:JUDGE] {jinfo['browser']} gotowy na {judge_cdp_url} (profil: {jinfo['user_data_dir']})")
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 1

    rounds_hdr = "∞ (--until-approved)" if (bool(getattr(args, "until_approved", False)) or int(args.max_rounds) <= 0) else str(args.max_rounds)
    print(f"[DUAL v{__version__}] Workspace: {dev_sandbox.root} | PowerShell={effective_pwsh} | Max rund: {rounds_hdr} | Tryb kart: {effective_tab_mode}")
    print(f"  [DEV  ] profil={dev_cfg.name} cdp={args.cdp} url={dev_cfg.url} tab={args.dev_tab or 'auto'} python={dev_sandbox.project_python or '(system)'}")
    print(f"  [JUDGE] profil={judge_cfg.name} cdp={judge_cdp_url} url={judge_cfg.url} tab={args.judge_tab or 'auto'} python={judge_sandbox.project_python or '(system)'} "
          f"| tryb_zapisu={'wszystkie pliki' if args.judge_can_edit_all else 'tylko pliki testowe'}")

    dev_driver = driver_cls(
        dev_cfg,
        cdp_url=args.cdp,
        strict_url=_norm_url(dev_cfg.url) != _norm_url(dev_base_url),
        force_new=args.new_thread or effective_tab_mode == "new",
        tab_index=getattr(args, "dev_tab", None),
        tab_mode=effective_tab_mode,
        role_label="DEV",
    )
    judge_driver: Any = None
    dev_base_host = urlsplit(dev_base_url or dev_cfg.url).netloc.lower()
    judge_base_host = urlsplit(judge_base_url or judge_cfg.url).netloc.lower()
    dev_first = True
    judge_first = True

    def remember_dev() -> None:
        nonlocal dev_first
        dev_first = False
        if args.no_bind:
            return
        url = dev_driver.current_url()
        parts = urlsplit(url)
        if parts.netloc.lower() == dev_base_host and _norm_url(url) != _norm_url(dev_base_url):
            if store.get(dev_store_key, dev_sandbox.root) != url:
                store.set(dev_store_key, dev_sandbox.root, url)
                print(f"[WĄTEK:DEV] Przypisano wątek: {url}")

    def remember_judge() -> None:
        nonlocal judge_first
        judge_first = False
        if args.no_bind or judge_driver is None:
            return
        url = judge_driver.current_url()
        parts = urlsplit(url)
        if parts.netloc.lower() == judge_base_host and _norm_url(url) != _norm_url(judge_base_url):
            if store.get(judge_store_key, judge_sandbox.root) != url:
                store.set(judge_store_key, judge_sandbox.root, url)
                print(f"[WĄTEK:JUDGE] Przypisano wątek: {url}")

    def reset_both_contexts() -> None:
        nonlocal dev_first, judge_first
        dev_first = True
        judge_first = True

    dual_state: dict[str, Any] = {
        "judge_cfg": judge_cfg,
        "judge_driver": None,
        "max_rounds": int(args.max_rounds),
        "until_approved": bool(getattr(args, "until_approved", False)) or int(args.max_rounds) <= 0,
        "judge_test_only": not bool(args.judge_can_edit_all),
    }
    try:
        criteria_list = load_acceptance_criteria(
            cli_criteria=getattr(args, "criteria", None),
            criteria_file=getattr(args, "criteria_file", None),
            config_criteria=getattr(args, "_config_criteria", None),
            workspace=dev_sandbox.root,
        )
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2
    if criteria_list:
        print(f"[KRYTERIA] Załadowano {len(criteria_list)} założeń do potwierdzenia testami:")
        for c in criteria_list:
            print(f"  - [{c.id}] {c.description}")
    auto_committer = GitAutoCommitter(
        workspace=dev_sandbox.root,
        enabled=bool(getattr(args, "auto_commit", False)),
        branch=str(getattr(args, "auto_commit_branch", "") or ""),
        audit_logger=audit_logger,
    )
    if auto_committer.enabled:
        br_info = f", gałąź={auto_committer.branch}" if auto_committer.branch else ""
        print(f"[AUTO-COMMIT] Włączony (automatyczny zapis etapów w Git{br_info}; wrażliwe pliki są pomijane).")
    last_dual_task = ""

    def run_one_dual(task_text: str) -> DualRunResult:
        nonlocal dev_first, judge_first, resume_brief, last_dual_task
        assert judge_driver is not None
        effective_task = f"{resume_brief}\n\nNOWE POLECENIE:\n{task_text}" if resume_brief else task_text
        resume_brief = ""
        last_dual_task = task_text
        res = run_dual_task(
            dev_driver=dev_driver,
            judge_driver=judge_driver,
            dev_sandbox=dev_sandbox,
            judge_sandbox=judge_sandbox,
            task=effective_task,
            max_rounds=int(dual_state["max_rounds"]),
            dev_max_steps=args.max_steps,
            judge_max_steps=args.judge_max_steps,
            logger=logger,
            helpers=_dual_helpers(),
            dev_first_turn=dev_first,
            judge_first_turn=judge_first,
            judge_test_only=not bool(args.judge_can_edit_all),
            on_dev_reply=remember_dev,
            on_judge_reply=remember_judge,
            stats_store=stats_store,
            session_id=session_id,
            report_path=args.dual_report,
            max_tokens=args.max_tokens,
            max_duration_s=args.max_duration_s,
            until_approved=bool(dual_state["until_approved"]),
            criteria=criteria_list,
            max_stagnation_rounds=int(getattr(args, "max_stagnation_rounds", 3) or 3),
            loop_cooldown_seconds=float(getattr(args, "loop_cooldown", 1.5) or 0.0),
            auto_committer=auto_committer,
        )
        dev_first = False
        judge_first = False
        touched: list[str] = []
        for r in res.rounds:
            session_metrics.append(r.dev_metrics)
            touched.extend(r.dev_metrics.files_modified)
            if r.judge_metrics is not None:
                session_metrics.append(r.judge_metrics)
                touched.extend(r.judge_metrics.files_modified)
        brief_mon = ContextWindowMonitor(context_window_tokens=dev_cfg.context_window_tokens)
        for f in dict.fromkeys(touched):
            brief_mon.note_file_touched(f)
        fv = res.final_verdict
        extra_n = f"Werdykt Sędziego: {fv.summary}" if fv else ""
        session_registry.save_session(
            session_id=session_id,
            workspace=dev_sandbox.root,
            profile=dev_cfg.name,
            judge_profile=judge_cfg.name,
            mode="dual",
            status=res.status,
            task=task_text,
            thread_url=dev_driver.current_url(),
            judge_thread_url=judge_driver.current_url(),
            files_modified=list(dict.fromkeys(touched)),
            handoff_brief=brief_mon.build_handoff_brief(task_text, str(dev_sandbox.root), extra_notes=extra_n),
            log_path=str(log_path),
        )
        print("\n" + res.format_summary())
        return res

    try:
        dev_driver.start(wait_for_user=not args.no_wait)
        judge_driver = driver_cls(
            judge_cfg,
            cdp_url=judge_cdp_url,
            strict_url=_norm_url(judge_cfg.url) != _norm_url(judge_base_url),
            force_new=args.new_thread or effective_tab_mode == "new",
            shared_browser=dev_driver._browser if same_cdp_window else None,
            shared_pw=None if same_cdp_window else dev_driver._pw,
            exclude_pages=[dev_driver.page] if (same_cdp_window and dev_driver.page is not None) else [],
            tab_index=getattr(args, "judge_tab", None),
            tab_mode=effective_tab_mode,
            role_label="JUDGE",
        )
        judge_driver.start(wait_for_user=not args.no_wait)
        dual_state["judge_driver"] = judge_driver

        if single_task is not None:
            print(f"\n[DUAL TASK] Tryb jednorazowy. Log: {log_path}")
            try:
                res = run_one_dual(single_task)
                return 0 if res.status == "approved" else 1
            except KeyboardInterrupt:
                print("\n[STOP] Zadanie Dual-Chat przerwane.")
                return 130
            except (TimeoutError, RuntimeError) as exc:
                print(f"\n[BŁĄD TRANSPORTU] {exc}", file=sys.stderr)
                logger.log("ERROR", str(exc))
                return 1

        print(f"\nDual-Chat v{__version__} gotowy (DEV={dev_cfg.name} + JUDGE={judge_cfg.name}). Log: {log_path}")
        while True:
            try:
                task = read_task()
            except KeyboardInterrupt:
                break
            if task is None:
                break
            if not task:
                continue
            if task.startswith("/"):
                res_cmd = handle_slash_command(
                    task, dev_cfg, dev_driver, dev_sandbox, stats_store, session_metrics,
                    reset_context_cb=reset_both_contexts, log_path=log_path, dual_state=dual_state,
                    last_task=last_dual_task,
                    criteria_list=criteria_list,
                    auto_committer=auto_committer,
                )
                if res_cmd == "exit":
                    break
                continue
            try:
                run_one_dual(task)
            except KeyboardInterrupt:
                print("\n[STOP] Zadanie Dual-Chat przerwane.")
            except (TimeoutError, RuntimeError) as exc:
                print(f"\n[BŁĄD TRANSPORTU] {exc}")
                logger.log("ERROR", str(exc))
    except RuntimeError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 1
    finally:
        if judge_driver is not None:
            judge_driver.close()
        dev_driver.close()
    return 0


# ==============================================================================
# 5. GŁÓWNY PUNKT WEJŚCIA (`main`)
# ==============================================================================


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)

    try:
        profiles = load_profiles(args.profiles_file)
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    cfg_code = _handle_config_commands(args, raw_argv, profiles)
    if cfg_code is not None:
        return cfg_code

    if args.list_profiles:
        for name, prof in sorted(profiles.items()):
            print(f"{name:12} {prof.get('url') or '(brak url — uzupełnij profiles.json)'}")
        return 0

    if args.list_dual_presets:
        try:
            presets = load_dual_presets(args.dual_presets_file)
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(format_dual_presets(presets))
        return 0

    if args.wizard:
        try:
            presets = load_dual_presets(args.dual_presets_file)
        except ValueError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        ws_opt = Path(args.workspace) if args.workspace else None
        run_config_wizard(profiles=profiles, presets=presets, workspace=ws_opt, state_dir=args.state_dir)
        return 0

    if args.list_tabs:
        list_tabs_fn = _facade("list_cdp_tabs", list_cdp_tabs)
        try:
            tabs = list_tabs_fn(args.cdp)
        except RuntimeError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 1
        if not tabs:
            print(f"[TABS] Brak otwartych kart w {args.cdp}.")
        else:
            print(f"Otwarte karty w oknie CDP ({args.cdp}):")
            for t in tabs:
                title = f" ({t['title']})" if t["title"] else ""
                print(f"  {t['index']:>2}. {t['url']}{title}")
            print("\nUżycie: --tab NR (pojedynczy czat) lub --dev-tab NR --judge-tab NR (tryb --dual) lub --pick-tabs.")
        return 0

    if args.validate_profiles:
        report, _all_ok = format_profiles_validation(profiles, config_from_profile)
        print(report)
        return 0

    if args.compliance_audit or args.compliance_json:
        audit = run_compliance_audit(HARNESS_DIR)
        if args.compliance_json:
            print(json.dumps(audit, ensure_ascii=False, indent=2))
        else:
            print(format_compliance_report(audit))
        return 0 if audit["all_commercial_free"] else 1

    if args.doctor:
        ws_path = Path(args.workspace) if args.workspace else None
        rep = collect_doctor_report(
            cdp_url=args.cdp,
            profiles=profiles,
            build_cfg_fn=config_from_profile,
            state_dir=args.state_dir,
            ignored_dirs=IGNORED_DIRS,
            workspace=ws_path,
        )
        print(format_doctor_report(rep))
        return 0

    if args.init_vscode:
        target_ws = Path(args.workspace) if args.workspace else HARNESS_DIR
        try:
            out_path = init_vscode_workspace(target_ws, HARNESS_DIR, force=args.force)
        except (FileExistsError, OSError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[VSCODE] Wygenerowano zadania VS Code: {out_path}")
        print("Użyj w VS Code: Ctrl+Shift+P -> Tasks: Run Task -> harness: ...")
        return 0

    if args.init_project_config:
        if not args.workspace:
            parser.error("--init-project-config wymaga podania katalogu projektu (workspace)")
        try:
            cfg_path = init_project_config(Path(args.workspace), IGNORED_DIRS, profile=args.profile, force=args.force)
        except (FileExistsError, ValueError, OSError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[CONFIG] Wygenerowano {cfg_path}")
        if not args.init_criteria:
            return 0

    if args.init_criteria:
        if not args.workspace:
            parser.error("--init-criteria wymaga podania katalogu projektu (workspace)")
        try:
            crit_path = init_criteria_file(Path(args.workspace), IGNORED_DIRS, force=args.force)
        except (FileExistsError, ValueError, OSError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 2
        print(f"[KRYTERIA] Wygenerowano {crit_path}")
        return 0

    # --- Warstwy konfiguracji: global (~/.web_agent_harness/config.json) -> project (.harness.json) -> preset -> CLI ---
    global_cfg: dict[str, Any] = {}
    project_cfg: dict[str, Any] = {}
    try:
        global_cfg = global_config_store(args.state_dir).load(warn=lambda m: print(m, file=sys.stderr))
        if args.workspace and Path(args.workspace).is_dir():
            project_cfg = load_project_config(Path(args.workspace), warn=lambda m: print(m, file=sys.stderr))
        chat_overrides, extra_ignored = _apply_project_config(args, raw_argv, project_cfg, global_cfg=global_cfg)
    except (ValueError, TypeError) as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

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
        if pr.get("dev_profile") and not _flag_given(raw_argv, "--profile"):
            args.profile = str(pr["dev_profile"])
        if pr.get("judge_profile") and not _flag_given(raw_argv, "--judge-profile"):
            args.judge_profile = str(pr["judge_profile"])
        if pr.get("tab_mode") and not _flag_given(raw_argv, "--tab-mode") and not _flag_given(raw_argv, "--pick-tabs"):
            args.tab_mode = str(pr["tab_mode"])
        if pr.get("max_rounds") and not _flag_given(raw_argv, "--max-rounds"):
            args.max_rounds = int(pr["max_rounds"])
        if pr.get("judge_cdp") and not _flag_given(raw_argv, "--judge-cdp"):
            args.judge_cdp = str(pr["judge_cdp"])
        if pr.get("url") and not _flag_given(raw_argv, "--url"):
            chat_overrides["url"] = str(pr["url"])
        if pr.get("judge_url") and not _flag_given(raw_argv, "--judge-url"):
            args.judge_url = str(pr["judge_url"])
        if pr.get("prompt_style") and not _flag_given(raw_argv, "--prompt-style"):
            chat_overrides["prompt_style"] = str(pr["prompt_style"])

    try:
        cfg = config_from_profile(args.profile, profiles, chat_overrides, warn=lambda m: print(m, file=sys.stderr))
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    mgmt_code = _handle_management_commands(args, cfg, parser)
    if mgmt_code is not None:
        return mgmt_code

    if args.workspace and not args.check and not args.probe:
        if not Path(args.workspace).is_dir():
            print(f"[BŁĄD] Katalog projektu nie istnieje: {Path(args.workspace).resolve()}", file=sys.stderr)
            return 2

    if args.launch_browser:
        launch_fn = _facade("launch_cdp_browser", launch_cdp_browser)
        prof_dir = profile_dir_for_cdp(args.state_dir, args.cdp)
        try:
            info = launch_fn(
                cdp_url=args.cdp,
                user_data_dir=prof_dir,
                start_url=cfg.url,
                browser=args.browser,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 1
        if info["already_running"]:
            print(f"[BROWSER] Przeglądarka CDP już działa: {info['browser']} ({info['cdp_url']})")
        else:
            print(f"[BROWSER] Uruchomiono {info['browser']} (PID {info['pid']}) na {info['cdp_url']} (profil: {info['user_data_dir']})")
        if not args.workspace and not args.check and not args.probe:
            return 0

    if args.check or args.probe:
        if args.check:
            problems = cfg.validate()
            if problems:
                print(f"[BŁĄD] Profil '{cfg.name}' jest niekompletny:", file=sys.stderr)
                for prob in problems:
                    print(f"  - {prob}", file=sys.stderr)
                return 2
        return _run_diagnostic(args, cfg, profiles=profiles)

    if not args.workspace:
        parser.error("podaj katalog projektu (workspace)")

    single_task: str | None = None
    if args.task and args.task_file:
        parser.error("użyj tylko jednego z: --task albo --task-file")
    if args.task_file:
        try:
            single_task = args.task_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"[BŁĄD] Nie można odczytać --task-file: {exc}", file=sys.stderr)
            return 2
        if not single_task:
            print("[BŁĄD] Plik --task-file jest pusty.", file=sys.stderr)
            return 2
    elif args.task is not None:
        single_task = args.task.strip()
        if not single_task:
            print("[BŁĄD] Parametr --task jest pusty.", file=sys.stderr)
            return 2

    if args.dual:
        return _run_dual_session(args, cfg, profiles, single_task, extra_ignored)

    try:
        backup_dir = None if args.no_backup else (
            args.state_dir / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}_{Path(args.workspace).resolve().name}"
        )
        audit_logger = AuditLogger(args.state_dir / "audit.jsonl")
        sandbox = WorkspaceSandbox(
            root=Path(args.workspace),
            auto_approve_cmd=bool(args.auto_cmd or getattr(args, "turbo", False)),
            approve_writes=False if getattr(args, "turbo", False) else args.approve_writes,
            allow_shell_ops=args.allow_shell_ops,
            cmd_policy=args.cmd_policy,
            allow_pwsh=args.allow_pwsh,
            read_only=args.read_only,
            dry_run=bool(args.dry_run or getattr(args, "proposal_out", None)),
            redact_outbound_secrets=not args.no_redact_secrets,
            allow_sensitive_files=args.allow_sensitive_files,
            lang=args.lang,
            python=args.python,
            max_output_chars=cfg.max_output_chars,
            max_cmd_timeout=args.cmd_timeout_max,
            max_file_bytes=args.max_file_bytes,
            max_write_bytes=args.max_write_bytes,
            max_list_items=args.max_list_items,
            max_search_hits=args.max_search_hits,
            backup_dir=backup_dir,
            audit_logger=audit_logger,
            extra_ignored_dirs=extra_ignored,
            test_command=getattr(args, "test_cmd", ""),
            build_command=getattr(args, "_build_cmd", ""),
            lint_command=getattr(args, "lint_cmd", ""),
            plan_mode=bool(getattr(args, "plan", False)),
            context_files=getattr(args, "context_file", None) or [],
            only_file=getattr(args, "only_file", "") or "",
            proposal_file=getattr(args, "proposal_out", None),
            allow_fuzzy_edit=not bool(getattr(args, "no_fuzzy_edit", False)),
        )
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    base_url = str(profiles[args.profile].get("url") or cfg.url)
    store = ThreadStore(args.state_dir / "threads.json")
    if not args.url and not args.new_thread:
        bound = store.get(cfg.name, sandbox.root)
        if bound:
            cfg = dataclasses.replace(cfg, url=bound)
            print(f"[WĄTEK] Wznawiam wątek przypisany do projektu: {bound}  (--new-thread aby zacząć od nowa)")

    problems = cfg.validate()
    if problems:
        print(f"[BŁĄD] Profil '{cfg.name}' jest niekompletny:", file=sys.stderr)
        for prob in problems:
            print(f"  - {prob}", file=sys.stderr)
        print("Zobacz docs/CONFIGURATION.md (sekcja o profilu qwen i devtools_probe.js) albo użyj --probe.", file=sys.stderr)
        return 2

    log_path = args.log_file or (args.state_dir / "logs" / f"{time.strftime('%Y%m%d-%H%M%S')}_{sandbox.root.name}.log")
    logger = RunLogger(log_path)
    stats_store = StatsStore(args.state_dir / "stats.jsonl")
    session_registry = SessionRegistry(args.state_dir / "sessions")
    session_id = f"{time.strftime('%Y%m%d-%H%M%S')}_{sandbox.root.name}"
    session_metrics: list[TaskMetrics] = []
    ctx_monitor = ContextWindowMonitor(context_window_tokens=cfg.context_window_tokens)
    resume_brief = ""
    if getattr(args, "resume", None) is not None:
        prev_sess = session_registry.load_session(args.resume or None, workspace=sandbox.root)
        if prev_sess:
            resume_brief = str(prev_sess.get("handoff_brief") or "").strip()
            print(f"[RESUME] Załadowano stan sesji {prev_sess.get('session_id')} ({prev_sess.get('updated')})")
        else:
            print("[RESUME] Brak poprzedniej sesji dla tego projektu — startuję na czysto.")
    logger.log("START", json.dumps(build_effective_config_dict(cfg, sandbox), ensure_ascii=False, indent=1))

    print(f"[SANDBOX] {sandbox.root} (języki: {', '.join(sandbox.detected_languages()) or 'brak'} | polityka: {sandbox.cmd_policy})")
    if sandbox.python_source == "workspace":
        print(f"[ENV] Wykryto .venv projektu: {sandbox.project_python} — `python` w run_command użyje tego interpretera.")
    elif sandbox.python_source == "cli":
        print(f"[ENV] --python: {sandbox.project_python}")
    else:
        print("[ENV] Brak .venv w workspace — `python` = interpreter systemowy (środowisko harnessa usunięte z PATH).")
    print(
        f"[CHAT] profil={cfg.name} url={cfg.url} cdp={args.cdp} "
        f"max_output={cfg.max_output_chars} max_payload={cfg.max_payload_chars} "
        f"delay={cfg.min_turn_delay_seconds}s+{cfg.turn_delay_jitter_seconds}s"
    )

    single_tab_mode = "pick" if getattr(args, "pick_tabs", False) else (getattr(args, "tab_mode", "auto") or "auto")
    if args.new_thread and single_tab_mode == "auto":
        single_tab_mode = "new"
    driver_cls = _facade("WebChatDriver", WebChatDriver)
    driver = driver_cls(
        cfg,
        cdp_url=args.cdp,
        strict_url=_norm_url(cfg.url) != _norm_url(base_url),
        force_new=args.new_thread or single_tab_mode == "new",
        tab_index=getattr(args, "dev_tab", None),
        tab_mode=single_tab_mode,
    )
    base_host = urlsplit(base_url or cfg.url).netloc.lower()
    first_turn = True

    def remember_thread() -> None:
        nonlocal first_turn
        first_turn = False
        if args.no_bind:
            return
        url = driver.current_url()
        parts = urlsplit(url)
        if parts.netloc.lower() != base_host or _norm_url(url) == _norm_url(base_url):
            return
        if store.get(cfg.name, sandbox.root) != url:
            store.set(cfg.name, sandbox.root, url)
            print(f"[WĄTEK] Przypisano wątek do projektu: {url}")

    def reset_context() -> None:
        nonlocal first_turn
        first_turn = True

    last_single_task = ""
    task_counter = 0
    try:
        single_criteria = load_acceptance_criteria(
            cli_criteria=getattr(args, "criteria", None),
            criteria_file=getattr(args, "criteria_file", None),
            config_criteria=getattr(args, "_config_criteria", None),
            workspace=sandbox.root,
        )
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2
    single_committer = GitAutoCommitter(
        workspace=sandbox.root,
        enabled=bool(getattr(args, "auto_commit", False)),
        branch=str(getattr(args, "auto_commit_branch", "") or ""),
        audit_logger=audit_logger,
    )

    def execute_tracked_task(task_text: str) -> str:
        nonlocal resume_brief, last_single_task, task_counter
        task_counter += 1
        last_single_task = task_text
        if sandbox.backup_manager is not None:
            sandbox.backup_manager.create_checkpoint(f"before_task_{task_counter}")
        expanded_task, attached_files, mention_warns = expand_at_mentions(task_text, sandbox)
        for mw in mention_warns:
            print(f"[@MENTION WARN] {mw}")
        if attached_files:
            print(f"[@MENTION] Dołączono pliki do promptu: {', '.join(attached_files)}")
        crit_txt = format_criteria_checklist(single_criteria)
        task_with_crit = f"{expanded_task}\n\n{crit_txt}" if crit_txt else expanded_task
        effective_task = f"{resume_brief}\n\nNOWE POLECENIE:\n{task_with_crit}" if resume_brief else task_with_crit
        resume_brief = ""
        metrics = TaskMetrics(
            session_id=session_id,
            profile=cfg.name,
            workspace=str(sandbox.root),
            languages=sandbox.detected_languages(),
        )
        t0 = time.monotonic()
        run_fn = _facade("run_agent_task", run_agent_task)
        done_summaries: list[str] = []
        try:
            status = run_fn(
                driver, sandbox, effective_task, first_turn, args.max_steps,
                logger, on_reply=remember_thread, metrics=metrics,
                max_tokens=args.max_tokens, max_duration_s=args.max_duration_s,
                on_done=done_summaries.append,
                auto_verify=bool(getattr(args, "auto_verify", False)),
                context_monitor=ctx_monitor,
            )
            session_metrics.append(metrics)
            stats_store.record(metrics)
            if status == "done" and single_committer.enabled:
                single_committer.commit_stage(
                    stage=f"task-{task_counter}-done",
                    summary=done_summaries[-1] if done_summaries else task_text,
                    details=[f"Profil: {cfg.name}", f"Pliki: {', '.join(sorted(metrics.files_modified)) or '-'}"],
                    prefix="feat",
                )
            diff_res = sandbox.get_diff(".")
            diff_txt = str(diff_res.get("diff") or "") if diff_res.get("ok") else ""
            if not diff_txt and sandbox.backup_manager is not None:
                diff_txt = sandbox.backup_manager.export_unified_diff()
            last_cmd_entry = ctx_monitor.command_history[-1] if ctx_monitor.command_history else {}
            session_registry.save_session(
                session_id=session_id,
                workspace=sandbox.root,
                profile=cfg.name,
                mode="single",
                status=status,
                task=task_text,
                thread_url=driver.current_url(),
                files_modified=metrics.files_modified,
                last_cmd=str(last_cmd_entry.get("command") or ""),
                last_exit_code=last_cmd_entry.get("exit_code"),
                handoff_brief=ctx_monitor.build_handoff_brief(task_text, str(sandbox.root), diff_summary=diff_txt),
                log_path=str(log_path),
            )
            print(metrics.format_summary())
            if cfg.context_window_tokens > 0:
                used_tok = sum(m.est_tokens_sent + m.est_tokens_received for m in session_metrics)
                pct = 100.0 * used_tok / cfg.context_window_tokens
                if pct >= 75.0:
                    print(
                        f"[CONTEXT WARN] Szacowane zużycie kontekstu w wątku: ~{used_tok}/{cfg.context_window_tokens} tok. "
                        f"({pct:.0f}%) — użyj /handoff lub --new-thread --resume."
                    )
            return status
        except KeyboardInterrupt:
            metrics.finish("aborted", started_monotonic=t0)
            session_metrics.append(metrics)
            stats_store.record(metrics)
            raise
        except (TimeoutError, RuntimeError):
            metrics.finish("error", started_monotonic=t0)
            session_metrics.append(metrics)
            stats_store.record(metrics)
            raise

    try:
        driver.start(wait_for_user=not args.no_wait)
        if single_task is not None:
            print(f"\n[TASK] Tryb jednorazowy. Log: {log_path}")
            try:
                status = execute_tracked_task(single_task)
                return 0 if status == "done" else 1
            except KeyboardInterrupt:
                print("\n[STOP] Zadanie przerwane.")
                return 130
            except (TimeoutError, RuntimeError) as exc:
                print(f"\n[BŁĄD TRANSPORTU] {exc}", file=sys.stderr)
                logger.log("ERROR", str(exc))
                return 1

        print(f"\nHarness v{__version__} gotowy. Log: {log_path}  (wpisz /help dla komend, Ctrl+C = pauza)")
        while True:
            try:
                task = read_task()
            except KeyboardInterrupt:
                break
            if task is None:
                break
            if not task:
                continue
            if task.startswith("/"):
                prompt_slash = resolve_prompt_slash_command(task, sandbox)
                if prompt_slash is not None:
                    lbl, expanded_prompt = prompt_slash
                    print(f"[CMD] Wykonuję komendę promptową {lbl}...")
                    task = expanded_prompt
                else:
                    res = handle_slash_command(
                        task, cfg, driver, sandbox, stats_store, session_metrics,
                        reset_context_cb=reset_context, log_path=log_path,
                        context_monitor=ctx_monitor, last_task=last_single_task,
                        criteria_list=single_criteria,
                        auto_committer=single_committer,
                    )
                    if res == "exit":
                        break
                    continue
            try:
                execute_tracked_task(task)
            except KeyboardInterrupt:
                print("\n[STOP] Zadanie przerwane.")
            except (TimeoutError, RuntimeError) as exc:
                print(f"\n[BŁĄD TRANSPORTU] {exc}")
                logger.log("ERROR", str(exc))
    except RuntimeError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 1
    finally:
        driver.close()
    return 0
