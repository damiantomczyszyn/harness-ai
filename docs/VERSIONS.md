# Katalog wersji i kamieni milowych (`v0.2.0` → `v4.6.0`)

[README](../README.md) · [CLI Reference](CLI_REFERENCE.md) · [Configuration](CONFIGURATION.md) · [Operations](OPERATIONS.md) · [Architecture](ARCHITECTURE.md) · [User Manual (PL)](USER_MANUAL.md) · **Versions**

> [!NOTE]
> **`v4.6.0`** jest aktualnym publicznym wydaniem w czystej historii Git tego repozytorium. Wcześniejsze etapy rozwoju `v0.2.0` → `v4.5.0` zostały opisane poniżej dla przejrzystości ewolucji funkcji. Każde kolejne wydanie jest publikowane jako tag Git na `main` wraz z paczką `.vsix` w GitHub Releases.

---

## Jak przełączyć się na wybraną wersję (PowerShell)

### 1. Szybkie sprawdzenie listy wszystkich zapisanych wersji
```powershell
git tag -l --sort=v:refname -n1
```

### 2. Tymczasowe przełączenie na konkretną wersję (podgląd / test)
> **Wskazówka:** upewnij się najpierw, że nie masz niezapisanych zmian (`git status --short`).

```powershell
# Przełącz katalog roboczy na wybraną wersję (stan detached HEAD):
git checkout v3.1.0

# Przetestuj wybraną wersję:
.\harness.ps1 doctor
.\harness.ps1 test

# Powrót do najnowszej wersji na gałęzi main:
git checkout main
```

### 3. Praca na własnej gałęzi opartej na starszej wersji
Jeśli chcesz modyfikować lub rozwijać starszą wersję bez zmieniania `main`:
```powershell
git switch -c eksperyment-v2 v2.0.0
# ... Twoje zmiany ...
# Powrót na main:
git switch main
```

### 4. Uruchomienie dwóch wersji równolegle bez przełączania `main` (`git worktree`)
Najbezpieczniejszy sposób, gdy chcesz porównać np. `v2.2.1` i `v4.0.0` obok siebie:
```powershell
# Utwórz osobny katalog z wersją v3.0.0:
git worktree add ..\harness-v3.0 v3.0.0

# Uruchom starszą wersję z tamtego katalogu (używając tego samego .venv):
.\.venv\Scripts\python.exe ..\harness-v3.0\web_agent_harness.py --doctor

# Po zakończeniu usuń tymczasowy worktree:
git worktree remove ..\harness-v3.0
```

### 5. Porównanie dwóch dowolnych wersji
```powershell
# Lista commitów między wersjami:
git log --oneline v2.0.0..v4.0.0

# Podsumowanie zmienionych plików:
git diff --stat v3.0.0..v4.0.0
```

---

## Najważniejsze kamienie milowe (którą wersję wybrać?)

| Kamień milowy | Tag | Kiedy warto się na nią przełączyć? |
|---|---|---|
| **Minimalistyczny monolit** | `v0.2.0` | Gdy chcesz prosty, pojedynczy plik `web_agent_harness.py` z podstawowym sandboxem, `profiles.json` i `devtools_probe.js` (zero dodatkowych podmodułów). |
| **Stabilny Single-Chat 1.0** | `v1.0.0` | Kompletny, lekki agent pojedynczego czatu z zabezpieczeniami, backupami, statystykami `stats.jsonl` i obsługą Python/C#/PowerShell/Web (bez Dual-Chat). |
| **Uniwersalny WebUI / Qwen 3.8** | `v2.0.0` | Pierwsza wersja z pełnym parserem `<tool_call>` Qwena, przebijaniem Shadow DOM, wykluczaniem `<details>` thinking i profilem `webui`. |
| **Pierwszy Dual-Chat** | `v3.0.0` | Wprowadzenie pracy równoległej na 2 kartach (Developer + Sędzia/Tester) z raportem Markdown i podwójnym środowiskiem PowerShell + Python. |
| **Sprawdzone wzorce harnessowe** | `v3.3.0` | Ostatnia wersja przed rozbiciem monolitu — zawiera już fuzzy edit, `replace_lines`, `--auto-verify`, `ContextWindowMonitor`, `StuckDetector`, checkpointy i `--resume`. |
| **Czysta architektura + konfiguracja** | `v4.0.0` | Przejrzysty podział na moduły `harness/*`, warstwowa konfiguracja globalna/projektowa (`harness.ps1 config ...`), kreator `--wizard` i dokumentacja `docs/`. |
| **Pętla do zatwierdzenia + Kryteria + Auto-Commit + Przegląd zależności** | `v4.1.0` | Dodaje `--until-approved` (wieczna pętla aż Sędzia potwierdzi brak uwag), kryteria akceptacji (`--criteria` / `CRITERIA.md`), automatyczne commity etapowe Git (`--auto-commit`) i przegląd zależności/licencji (`.\harness.ps1 compliance`). |
| **Ergonomia Claude/Qwen-Code + Standalone `.vsix` (najnowsza)** | `v4.6.0` | **Zalecana.** Wtyczka VS Code Standalone Native (0 Python, 0 `.venv`, 1 plik `.vsix`) + pełny Python CLI ze wzmiankami `@plik`, `--plan`/`/plan`, `--lint-cmd`, własnymi komendami `.harness/commands/*.md`, `QWEN.md`/`CLAUDE.md` oraz odchudzoną gałęzią `minimal-qwen`. |

---

## Pełny spis wszystkich 34 wersji zapisanych w Git

### Seria `v0.x` — Fundamenty, bezpieczeństwo, wielojęzyczność i zarządzanie

| Wersja (tag) | Commit | Co dodano w tej wersji |
|---|---|---|
| `v0.2.0` | `0192d15` | Bazowy refaktor harnessa: twardy sandbox (`safe_path`, `validate_command`), izolacja `.venv`, obsługa `textarea`/`contenteditable`, odczyt `<pre>` przez `text_content()`, `profiles.json`, `devtools_probe.js`, `smoke_live.py`, 84 testy jednostkowe. |
| `v0.3.0` | `b8444ca` | Moduł `harness/payload.py`: budżetowanie `max_payload_chars`, pacer tempa (`--min-delay`, `--jitter`), `--poll-interval`, `--typing-delay-ms` oraz ponowienia transportu (`--transport-retries`, `--retry-backoff`). |
| `v0.4.0` | `1bfc3a7` | Moduł `harness/security.py`: ochrona wrażliwych plików (`.env`, `*.key`, `secrets.json`), automatyczna redakcja sekretów przed wysłaniem, polityki komend `default`/`strict`/`readonly`, bezpieczny `--allow-pwsh`, automatyczne backupy (`BackupManager`) i rollback. |
| `v0.5.0` | `c84a772` | Moduł `harness/languages.py`: wykrywanie Python / C#(.NET) / PowerShell / HTML+JS+TS, zachowanie UTF-8 BOM i CRLF, sprawdzanie składni po edycji bez shella, generator `.vscode/tasks.json` (`--init-vscode`). |
| `v0.6.0` | `08b4eee` | Moduły `harness/stats.py` i `harness/management.py`: lokalna baza metryk `stats.jsonl` (`--stats`), pełne CLI zarządzania (`--threads`, `--unbind`, `--list-logs`, `--tail-log`, `--clean-logs`, `--list-backups`, `--rollback`, `--show-config`) oraz komendy `/slash` w trakcie sesji. |
| `v0.7.0` | `a9819dc` | Nowe narzędzia `delete_file` i `get_diff`, strażnik powtarzania identycznych akcji w pętli (loop guard), scenariusz smoke `web-bugfix` (HTML+JS), rozszerzony `README.md`. |
| `v0.8.0` | `0264988` | Narzędzie `outline_file` (symbole z numerami linii), konfiguracja projektowa `.harness.json` (`--init-project-config`), dziennik audytu `audit.jsonl` (`--audit`), `--save-profile`, `--validate-profiles` oraz scenariusz smoke `ps-bugfix` (PowerShell). |
| `v0.9.0` | `dae0df6` | Ochrona przed nazwami urządzeń Windows (`CON`, `NUL`, `COM1`…) i obejściami cmd, filtrowanie tagów `<think>`/`<thought>`, atomowe `multi_replace_in_file` oraz eksport statystyk CSV (`--stats-export`). |

### Seria `v1.x` — Produkcja, testy na realnym Edge CDP, VS Code i C#/PowerShell/Web

| Wersja (tag) | Commit | Co dodano w tej wersji |
|---|---|---|
| `v1.0.0` | `3b2507b` | Wydanie produkcyjne Single-Chat: wykrywanie i ponawianie przejściowych błędów po stronie web-chatu (rate-limit / server busy), ostrzeżenia okna kontekstowego i `CHANGELOG.md`. |
| `v1.1.0` | `5bb4fe8` | Offline symulator 4 web-chatów (`tests/mock_webchat.py`) oraz zestaw prawdziwych testów E2E na bezgłowym Edge CDP (`tests/test_real_cdp_e2e.py`: DeepSeek, Gemini, Open WebUI, Qwen `iframe`). |
| `v1.2.0` | `1c9bb09` | Narzędzie `repo_map` (mapa architektury w 1 turze), `read_file(around_line=...)` oraz lokalny offline dashboard HTML (`--stats-html`). |
| `v1.3.0` | `35e730a` | Moduł `harness/diagnostics.py`: diagnostyka `--doctor` (sprawdzanie `dotnet`, `node`, `npm`, `git`, `powershell`, Edge/Chrome, CDP, profili) oraz parser lokalizacji błędów Python/C#/PowerShell/JS. |
| `v1.4.0` | `964fe21` | Tryb symulacji zapisu `--dry-run`, budżety zadania (`--max-tokens`, `--max-duration-s`), eksport logów do Markdown (`--export-log`), scenariusz smoke `csharp-bugfix` (.NET). |
| `v1.5.0` | `2b99e0d` | Moduł `harness/browser_launcher.py`: automatyczne uruchamianie Edge/Chrome z CDP (`--launch-browser`, `--browser auto\|edge\|chrome`), poprawki wykrywania wersji `npm`/`powershell` w `--doctor`. |
| `v1.6.0` | `0076abf` | Kompaktowy styl promptu `--prompt-style compact` (~45% mniej tokenów pod Qwena), rozszerzone `list_files(file_glob)` i `search_text(ignore_case, context_lines)`, benchmark profili `smoke_live --compare --html-report`. |
| `v1.7.0` | `4a7224e` | Launcher PowerShell `harness.ps1` (bez ręcznej aktywacji `.venv`), nowe komendy `/diff`, `/tabs`, `/doctor`, `/export`, `/prompt-style`, `/dry-run` oraz zaktualizowane `.vscode/tasks.json`. |
| `v1.8.0` | `c81ce2f` | Hurtowy odczyt plików `read_files` (do 6 plików w 1 turze), `test_command`/`build_command` w `.harness.json` i `--test-cmd`, interaktywna komenda `/verify`. |
| `v1.9.0` | `6b30346` | Blokada strumieni NTFS ADS (`:`), rozszerzona redakcja sekretów (Azure/PS/NuGet), zaostrzona polityka `--cmd-policy strict` (`dotnet`/`npm`/`pip`), inteligentny dobór kart na wspólnym hoście (`exact -> prefix -> host`), realne testy Edge CDP dla C# i HTML+JS. |
| `v1.9.1` | `566aa2e` | Poprawka splattingu pojedynczego argumentu w PowerShell 5.1 w `harness.ps1`, walidacja katalogu projektu przed `--launch-browser` oraz `--prompt-style` w `smoke_live.py`. |

### Seria `v2.x` — Gotowość pod hostowany Qwen 3.8 i dowolne WebUI (Shadow DOM / Docker)

| Wersja (tag) | Commit | Co dodano w tej wersji |
|---|---|---|
| `v2.0.0` | `15c1e96` | Parser `<tool_call>` oraz `{"name","arguments"}` / `{"function","parameters"}` z białą listą narzędzi, naprawa końcowych przecinków w JSON, atomowe wykluczanie `thinking_selector` (`<details>`, `model-thoughts`, `.ds-think-content`) + przebijanie Shadow DOM, fallback `DataTransfer` `paste` dla ProseMirror/TipTap, pamięć metody wysyłania (`_preferred_submit`), sonda `devtools_probe.js` v2, uniwersalny profil `webui`, `smoke_live --new-thread --record-stats`. |
| `v2.0.1` | `580e075` | Oczekiwanie na hydrację SPA na nowo otwartych kartach w `--check` i `--probe` (Gemini / Open WebUI / Qwen). |
| `v2.1.0` | `9c46564` | Czysta obsługa błędów `page.goto()` bez zostawiania kart `chrome-error://`, ścisła izolacja `--probe --url`, mądrzejsze filtrowanie przycisków nawigacji w `devtools_probe.js`. |
| `v2.2.0` | `a80bccb` | Automatyczne ładowanie instrukcji projektu (`.harness-instructions.md` / `HARNESS.md`, chronione przed edycją), przypinanie plików `--context-file` / `/context`, eksport łatek `/patch`, metryki `Tur/z` i `s/tura`, `.\harness.ps1 compare`, realny test Edge CDP dla PowerShell (`ps-bugfix`). |
| `v2.2.1` | `04c50ae` | Obsługa niecytowanego przecinka z PowerShell w `.\harness.ps1 compare deepseek,gemini`. |

### Seria `v3.x` — Dual-Chat (Developer + Sędzia/Tester) i sprawdzone wzorce harnessowe

| Wersja (tag) | Commit | Co dodano w tej wersji |
|---|---|---|
| `v3.0.0` | `1285ae2` | Moduł `harness/dual.py` — tryb **Dual-Chat**: Chat 1 (Developer) + Chat 2 (Sędzia/Tester) na 2 kartach CDP (`shared_browser` + `exclude_pages`), strażnik zapisu tylko plików testowych (`is_judge_test_path`), strażnik weryfikacji (wymagany `exit_code == 0`), domyślny PowerShell + opcjonalny `--judge-python`, scenariusz `ps-py-dual`, raport Markdown `--dual-report`. |
| `v3.1.0` | `b719227` | Gotowe presety `dual_presets.json` (`deepseek-dual`, `qwen-dual`, `openwebui-dual`, `deepseek-gemini`, `qwen-gemini`, `gemini-dual`), `--list-tabs` / `.\harness.ps1 tabs`, `--pick-tabs`, `--tab-mode {auto,new,pick,existing}`, `--tab`/`--dev-tab`/`--judge-tab`, opcjonalne drugie okno przeglądarki `--judge-cdp`. |
| `v3.2.0` | `1cb0a52` | Kreator konfiguracji `harness/wizard.py` (`--wizard`), dashboard HTML v3.2 z lokalnymi wykresami inline **SVG** (`s/tura`, `tok/t`), etykietami i filtrem ról `DEV`/`JUDGE`/`SINGLE`, responsywnymi tabelami `.table-wrap`, dual `/status` / `/tabs` / `/rounds` oraz test E2E **2 osobnych okien Edge CDP**. |
| `v3.3.0` | `2ddfbb6` | Sprawdzone wzorce harnessowe: `harness/edit_engine.py` (elastyczne search-replace: strip numerów linii, `rstrip`, `indent_flexible`, `closest_snippet`, `replace_lines`, strażnik `stale_file` SHA-256), `harness/context_guard.py` (`ContextWindowMonitor`, deduplikacja odczytów, `/handoff`, `StuckDetector` ping-pong + error-storm, `SessionRegistry` `--sessions`/`--resume`, `validate_target_url`), bramka `--auto-verify`, nazwane checkpointy `/checkpoint` oraz `PYTHONDONTWRITEBYTECODE=1`. |

### Seria `v4.x` — Czytelna architektura modułowa i zunifikowana konfiguracja

| Wersja (tag) | Commit | Co dodano w tej wersji |
|---|---|---|
| `v4.0.0` | `006d699` | Refaktoryzacja 4450-liniowego monolitu `web_agent_harness.py` na przejrzystą ~200-liniową fasadę i 6 nowych, małych modułów (`harness/config.py`, `sandbox.py`, `driver.py`, `protocol.py`, `agent_loop.py`, `cli.py`) przy 100% wstecznej zgodności API; warstwowa konfiguracja globalna (`~/.web_agent_harness/config.json`) + projektowa (`.harness.json`) + CLI `.\harness.ps1 config ...`; rozbudowany kreator `--wizard` i kompletna dokumentacja w `docs/`. |
| `v4.1.0` | `32cc1f0` | Tryb wiecznej pętli **`--until-approved`** (z bezpiecznikiem stagnacji `--max-stagnation-rounds` i pauzą `--loop-cooldown`), formalne **kryteria akceptacji** (`--criteria`, `--criteria-file`, `CRITERIA.md`, macierz PASS/FAIL w raporcie i twarda blokada zatwierdzenia przy brakach), bezpieczne **automatyczne commity Git** w kluczowych etapach (`harness/git_auto.py`, `--auto-commit`, `--auto-commit-branch`) oraz narzędzie przeglądu zależności i licencji (`harness/compliance.py`, `.\harness.ps1 compliance`). |
| `v4.2.0` | `7ae5b78` | Interaktywne komendy `/criteria`, `/autocommit`, `/compliance` i rozszerzone `/rounds <0-20\|until>` w trakcie sesji; szybki onboarding projektu `.\harness.ps1 init <projekt>` (`.harness.json` + `CRITERIA.md` + `.vscode/tasks.json`); eksport wykazu zależności `.\harness.ps1 compliance --json`; opcja `strict-full` i `--until-approved` w kreatorze `--wizard`; pełne wsparcie `--until-approved`, `--criteria` i `--auto-commit` w `smoke_live.py`; naprawa poszanowania konfiguracji globalnej/projektowej w `.\harness.ps1 dual`; **kompletna instrukcja obsługi `docs/USER_MANUAL.md`**. |
| `v4.3.0` | `70242e5` | **Oddzielna wersja minimalna (`minimal/qwen_mini_harness.py` + `minimal/run_mini.ps1` + `minimal/README.md`):** samodzielny 1-plikowy harness dla 1 czatu (Qwen 3.8 / DeepSeek / Gemini / Open WebUI, 6 narzędzi, Shadow DOM + `<tool_call>` + sandbox) z dwoma jawnymi trybami **`--mode approve`** (zatwierdzanie każdej edycji/komendy `[y/N/t=turbo]`) i **`--turbo`** oraz przełączaniem w locie (`/turbo`, `/approve`). **Natywna wtyczka do VS Code (`vscode-extension/`):** panel boczny Activity Bar, status bar CDP, menu PPM z pobieraniem błędów z panelu Problems, **0 zależności `npm`**, offline builder `.vsix` (Python stdlib `zipfile`) i instalator `.\harness.ps1 install-vscode-ext`. |
| `v4.4.0` | `e5ba92a` | **Recenzja zmian blok po bloku w VS Code + ręczne zatwierdzanie PowerShell w `strict` + publikacja GitHub:** rozdzielenie w panelu VS Code karty **Tryb zatwierdzania** (`Approve` / `TURBO` / `Podgląd Diff + akceptacja bloków`) od **Modelu i trybu pracy**; dwa osobne terminale (`Harness AI: Agent` i `Harness AI: Tools` — Dashboard/Doctor nigdy nie przerywają agenta); blokada edycji jednego pliku **`--only-file`** oraz tryb propozycji **`--proposal-out`** w Full i Minimal; silnik `vscode-extension/review_engine.js` z natywnym VS Code Diff + klikalnymi przyciskami CodeLens (`✓ Zaakceptuj blok` / `✗ Odrzuć blok` / `⇄ Diff`) i dekoracjami inline; reguła w `strict`: **każde polecenie PowerShell wymaga ręcznej zgody `[y/N]`** nawet w TURBO; przenośny `.vscode/tasks.json` (0 ścieżek użytkownika), `LICENSE` (MIT), `requirements.txt` i skrypt `publish_github.ps1`. |
| `v4.5.0` | `8fa24ae` | **Samowystarczalny silnik Standalone Native (0 Python, 0 `.venv`, 0 Playwright — 1 plik `.vsix`!) obok otwartego kodu Python CLI:** pierwsze publiczne wydanie Open Source; wbudowany klient RFC 6455 WebSocket CDP (`127.0.0.1`), twardy sandbox, Copilot Diff + CodeLens w pamięci, Dual-Chat i dwujęzyczna strona GitHub Pages. |
| `v4.6.0` | *(HEAD / `main`)* | **Ergonomia terminala i VS Code w stylu Claude Code / Qwen Code / Aider + minimalistyczna dokumentacja z interaktywnymi przykładami:** wzmianki plików `@plik` w promptach (`harness/ux.py`), tryb planowania read-only `--plan` / `/plan` (CLI + wtyczka VS Code), deterministyczny hook post-edit `--lint-cmd` / `/lint`, własne komendy Markdown `.harness/commands/*.md` (`.qwen/`, `.claude/`), pamięć `QWEN.md`/`CLAUDE.md` chroniona przed zapisem, komendy `/add`, `/drop`, `/review`, `/commit`, `/memory`, `/commands` oraz schludna strona GitHub Pages z interaktywnym Generatorem Komend i Symulatorem Sandboxa. |

---

## Uwagi przy przełączaniu wstecz (kompatybilność stanu)

- Katalog stanu użytkownika **`C:\Users\<user>\.web_agent_harness`** (logi, `stats.jsonl`, `threads.json`, `backups/`, `browser-profile/`) jest współdzielony między wersjami — starsze wersje ignorują nowsze pliki (np. `config.json`, `sessions/`).
- W wersjach starszych niż **`v1.7.0`** nie istnieje jeszcze skrypt `harness.ps1` — uruchamiaj wtedy bezpośrednio `.venv\Scripts\python.exe web_agent_harness.py ...`.
- W wersjach starszych niż **`v3.0.0`** nie ma flag `--dual`, `--dual-preset`, `--pick-tabs` ani `dual_presets.json`.
- W wersjach starszych niż **`v4.0.0`** nie ma podkomendy `.\harness.ps1 config ...` ani pliku `~/.web_agent_harness/config.json`.
