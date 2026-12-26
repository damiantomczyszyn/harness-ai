# Architektura `harness-ai` (`v4.6`)

[README](../README.md) · [CLI Reference](CLI_REFERENCE.md) · [Configuration](CONFIGURATION.md) · [Operations](OPERATIONS.md) · **Architecture** · [User Manual (PL)](USER_MANUAL.md) · [Versions](VERSIONS.md)

`harness-ai` ma warstwową budowę modułową:
- Zero zależności poza biblioteką standardową Pythona + `playwright` (a w silniku Standalone Native wtyczki VS Code — zero zależności poza Node.js stdlib).
- Cały transport CDP działa wyłącznie na lokalnej pętli zwrotnej `127.0.0.1` — brak zewnętrznych API i telemetrii.
- [`web_agent_harness.py`](../web_agent_harness.py) pełni rolę lekkiego punktu wejścia i publicznej fasady API zgodnej ze starszymi importami.

---

## Mapa modułów

```mermaid
flowchart TB
    CLI["web_agent_harness.py (fasada)<br/>harness/cli.py (CLI & orkiestracja)"]
    CFG["harness/config.py<br/>Profile + 6-warstwowa konfiguracja"]
    WIZ["harness/wizard.py<br/>Kreator --wizard"]
    LOOP["harness/agent_loop.py<br/>Pętla Single-Chat"]
    DUAL["harness/dual.py<br/>Dual-Chat (--until-approved, kryteria AC)"]
    GIT["harness/git_auto.py<br/>Bezpieczny --auto-commit Git"]
    COMP["harness/compliance.py<br/>Sprawdzenie licencji i importów AST"]
    PROTO["harness/protocol.py<br/>Parser JSON/&lt;tool_call&gt;, prompty, logi"]
    DRV["harness/driver.py<br/>Transport Playwright CDP + DOM"]
    SB["harness/sandbox.py<br/>WorkspaceSandbox + run_command"]
    EDIT["harness/edit_engine.py<br/>Fuzzy replace, replace_lines, SHA-256"]
    GUARD["harness/context_guard.py<br/>ContextMonitor, StuckDetector, Sessions"]
    SEC["harness/security.py<br/>Sekrety, polityki komend, Backup/Checkpoint, Audit"]
    LANG["harness/languages.py<br/>Python/C#/PS/Web, składnia, VS Code"]
    PAY["harness/payload.py<br/>Limity payloadu, TurnPacer"]
    STATS["harness/stats.py &amp; management.py<br/>stats.jsonl, dashboard SVG, /slash, init"]

    CLI --> CFG
    CLI --> WIZ
    CLI --> COMP
    CLI --> LOOP
    CLI --> DUAL
    CLI --> STATS
    DUAL --> LOOP
    DUAL --> GIT
    LOOP --> PROTO
    LOOP --> DRV
    LOOP --> SB
    LOOP --> GUARD
    GIT --> SEC
    DRV --> PAY
    SB --> EDIT
    SB --> SEC
    SB --> LANG
```

### Opis odpowiedzialności każdego pliku

| Moduł | Rola i kluczowe klasy / funkcje |
|---|---|
| [web_agent_harness.py](../web_agent_harness.py) | Lekka fasada i punkt wejścia CLI — re-eksportuje całe publiczne API pakietu `harness/`. |
| [harness/config.py](../harness/config.py) | Stałe, `WebChatConfig`, `load_profiles()`, `CONFIG_SCHEMA`, `JsonConfigStore` (globalny `config.json` i projektowy `.harness.json`), `resolve_effective_settings()`, `set_profile_field()`, `save_dual_preset()`, `validate_all_configs()`. |
| [harness/cli.py](../harness/cli.py) | `build_arg_parser()`, scalanie warstw konfiguracji, obsługa `--config-*`, `--stats`/`--backups`/`--sessions`, `--check`/`--probe`/`--doctor`, sesji Single-Chat i Dual-Chat (`main()`). |
| [harness/sandbox.py](../harness/sandbox.py) | `WorkspaceSandbox` (jail katalogu projektu): `safe_path()`, `validate_command()`, `build_subprocess_env()` (izolacja `.venv` + `PYTHONDONTWRITEBYTECODE=1`), `_WinJob` (Windows Job Object), wszystkie narzędzia plikowe i `run_command`. |
| [harness/edit_engine.py](../harness/edit_engine.py) | `smart_replace()` (waterfall: `exact -> line_number_strip -> rstrip_lines -> indent_flexible` + `closest_snippet`), `replace_line_range()`, `sha256_short()` dla ochrony `stale_file`. |
| [harness/driver.py](../harness/driver.py) | `WebChatDriver`: `connect_over_cdp`, `select_page()`, obsługa `textarea`/`contenteditable`/ProseMirror paste, znakowanie `data-harness-seen`, atomowy odczyt bloków kodu z pominięciem thinking i przebiciem Shadow DOM, `--check`/`--probe`. |
| [harness/protocol.py](../harness/protocol.py) | `extract_actions()`, `normalize_action()`, `_strip_think_tags()`, `SYSTEM_PROMPT`, `COMPACT_SYSTEM_PROMPT`, `format_tool_result()`, `read_task()`, `RunLogger`, `ThreadStore`. |
| [harness/agent_loop.py](../harness/agent_loop.py) | `run_agent_task()`: budżety tokenów/czasu, wywołania modelu, detekcja zapętleń, deduplikacja odczytów, bramka `--auto-verify` i strażnik przed `done`. |
| [harness/dual.py](../harness/dual.py) | `run_dual_task()` (w tym `--until-approved` z bezpiecznikiem stagnacji), `run_judge_task()`, `AcceptanceCriterion` / `load_acceptance_criteria()` / `validate_criteria_verdict()`, `make_judge_write_guard()`, `load_dual_presets()`, `DualRunResult` + raport Markdown z macierzą kryteriów i commitów. |
| [harness/git_auto.py](../harness/git_auto.py) | `GitAutoCommitter` i `CommitRecord`: bezpieczne automatyczne commity etapowe (`shell=False`, `-c core.quotepath=false`, filtr `is_sensitive_path()`, redakcja sekretów, izolacja gałęzi, nigdy `git push`). |
| [harness/compliance.py](../harness/compliance.py) | `run_compliance_audit()` i `format_compliance_report()`: skan AST zewnętrznych importów, wykaz licencji SPDX w `.venv`, weryfikacja braku `eval`/`exec`/`pickle` oraz raport tekstowy/JSON. |
| [harness/context_guard.py](../harness/context_guard.py) | `ContextWindowMonitor` (`[ctx ~X%]`, progi 70%/85%, `/handoff`), `StuckDetector` (A-A-A, ping-pong A-B-A-B, error-storm), `SessionRegistry` (`--sessions`/`--resume`), `validate_target_url()`. |
| [harness/security.py](../harness/security.py) | Ochrona plików wrażliwych i NTFS ADS, redakcja sekretów, polityki komend (`strict`/`readonly`/`--allow-pwsh`), `BackupManager` + nazwane checkpointy, `AuditLogger`. |
| [harness/payload.py](../harness/payload.py) | `truncate_output()`, `enforce_payload_limit()`, `fit_tool_result_payload()`, `TurnPacer`, `detect_transient_chat_error()`. |
| [harness/languages.py](../harness/languages.py) | Detekcja Python/C#/PowerShell/Web, zachowanie BOM/CRLF, walidacja składni bez shella, `outline_file_symbols()`, generator `.vscode/tasks.json`. |
| [harness/diagnostics.py](../harness/diagnostics.py) | `--doctor` oraz wielojęzykowy parser lokalizacji błędów (`extract_error_locations`). |
| [harness/browser_launcher.py](../harness/browser_launcher.py) | Wykrywanie Edge/Chrome, uruchamianie CDP na `127.0.0.1`, osobne profile per port (`profile_dir_for_cdp`), `list_cdp_tabs()`. |
| [harness/stats.py](../harness/stats.py) | `TaskMetrics`, `StatsStore` (`stats.jsonl`), raport CLI, eksport CSV oraz 100% offline dashboard HTML z wykresami inline SVG i filtrem ról `DEV`/`JUDGE`/`SINGLE`. |
| [harness/management.py](../harness/management.py) | Zarządzanie logami (w tym eksport Markdown), rollback backupów, inicjalizacja `.harness.json` i `CRITERIA.md` oraz obsługa wszystkich komend `/slash` (w tym `/rounds`, `/criteria`, `/autocommit`, `/compliance`). |
| [harness/ux.py](../harness/ux.py) | Ergonomia terminalowa w stylu Claude Code / Qwen Code / Aider: bezpieczne wzmianki `@plik` (`expand_at_mentions`), własne komendy `.harness/commands/*.md` (oraz `.qwen/` / `.claude/`), przegląd pamięci `/memory` (`QWEN.md`, `CLAUDE.md`, `HARNESS.md`) oraz `/review`. |
| [harness/wizard.py](../harness/wizard.py) | Interaktywny 5-krokowy kreator konfiguracji (`--wizard`, w tym preset `strict-full` i `--until-approved`). |
| [minimal/qwen_mini_harness.py](../minimal/qwen_mini_harness.py) | Samodzielna, 1-plikowa wersja minimalna pod Qwena / web-chaty (~740 linii, 0 importów z `harness/`, tryb `--mode approve` oraz `--turbo`). |
| [vscode-extension/](../vscode-extension/README.md) | Natywna wtyczka do VS Code (0 zależności `npm`, offline builder `.vsix` w Pythonie): panel boczny, recenzja bloków `review_engine.js`, oraz wbudowany **silnik Standalone Native (0 Python, 0 `.venv`)**: `native/cdp_client.js` (klient RFC 6455 WebSocket CDP po `127.0.0.1` + Shadow DOM), `native/sandbox.js` (twardy sandbox + `strict` PowerShell + Copilot Diff w pamięci + auto-commit Git) i `native/agent_runner.js` (pętla Single-Chat i Dual-Chat). |

---

## Granice bezpieczeństwa

1. **Ścieżki (`WorkspaceSandbox.safe_path`):** blokuje `../`, ścieżki absolutne, symlinki uciekające poza `root`, znak `NUL`, strumienie NTFS ADS (`:`) oraz nazwy urządzeń Windows (`CON`, `PRN`, `NUL`, `COM1`…).
2. **Komendy (`WorkspaceSandbox.validate_command`):** wywoływane **zawsze** (również z `--auto-cmd`). Blokuje operatory łańcuchowania (`&`, `|`, `;`, `>`, `<`, `` ` ``, `$()`, `^`), `cd`/`pushd`, zmienne środowiskowe (`%VAR%`, `$VAR`), serwery/tryby `watch` i zagnieżdżone powłoki. Na Windows wszystkie procesy potomne działają w Windows Job Object (`KILL_ON_JOB_CLOSE`).
3. **Sekrety i dane wrażliwe:** blokada odczytu `.env`, `*.key`, `secrets.json` (chyba że jawnie `--allow-sensitive-files`) oraz automatyczne maskowanie kluczy/tokenów/haseł (API, JWT, SQL, Azure, PowerShell, NuGet) zanim cokolwiek trafi do przeglądarki.
4. **Ochrona zapisu:** `.harness.json`, `HARNESS.md`, `.harness-instructions.md`, `CRITERIA.md` i `.harness-criteria.md` są chronione przed edycją agenta; w trybie Dual-Chat Sędzia domyślnie może modyfikować wyłącznie pliki testowe (`is_judge_test_path`).

> [!NOTE]
> `validate_command` chroni przed przypadkowym wyjściem komend poza katalog roboczy i blokuje niebezpieczne konstrukcje powłoki. Kod uruchamiany przez `python`, `dotnet` czy `node` nadal działa z uprawnieniami bieżącego konta użytkownika — w przypadku całkowicie niezaufanego kodu uruchamiaj go w maszynie wirtualnej lub kontenerze.

---

## Jak łatwo rozbudować projekt

- **Nowy profil web-chatu:** uruchom `.\harness.ps1 probe <nazwa> --url https://... --save-profile <nazwa>` albo dodaj wpis przez `.\harness.ps1 config profile <nazwa> ...`.
- **Nowy preset Dual-Chat:** uruchom `.\harness.ps1 config preset <nazwa> <dev_profil> <judge_profil>` (zapisuje do `dual_presets.json`).
- **Nowe narzędzie agenta:**
  1. Dodaj metodę w `WorkspaceSandbox` ([harness/sandbox.py](../harness/sandbox.py)) i zarejestruj ją w `dispatch()`.
  2. Dopisz nazwę do `KNOWN_TOOL_NAMES` oraz opisu w `SYSTEM_PROMPT` / `COMPACT_SYSTEM_PROMPT` ([harness/protocol.py](../harness/protocol.py)).
  3. Dodaj test jednostkowy w `tests/`.
- **Nowa opcja konfiguracyjna:** dopisz jeden `SettingSpec` w `CONFIG_SCHEMA` ([harness/config.py](../harness/config.py)) — automatycznie zadziała walidacja, `config keys`, `config set/get/show` oraz `.harness.json`!
