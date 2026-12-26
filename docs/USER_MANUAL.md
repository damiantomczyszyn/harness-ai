# Pełna instrukcja obsługi `harness-ai` (`v4.6`)

[README](../README.md) · [CLI Reference](CLI_REFERENCE.md) · [Configuration](CONFIGURATION.md) · [Operations](OPERATIONS.md) · [Architecture](ARCHITECTURE.md) · **User Manual (PL)** · [Versions](VERSIONS.md)

Ten podręcznik prowadzi **krok po kroku** — od pierwszego uruchomienia, przez podpięcie DeepSeek, Gemini, Open WebUI (Docker) i lokalnie hostowanego Qwena 3.8, aż po autonomiczną pracę **Dual-Chat (`--until-approved` + kryteria akceptacji + automatyczne commity Git)** w VS Code dla projektów **C# / .NET**, **PowerShell**, **Python** oraz **HTML / CSS / JS / TS**.

---

## Spis treści
1. [Jak działa `harness-ai` (w 30 sekund)](#1-jak-działa-harness-ai-w-30-sekund)
2. [Wymagania i pierwsza konfiguracja środowiska](#2-wymagania-i-pierwsza-konfiguracja-środowiska)
3. [Uruchomienie przeglądarki Edge z CDP (automatyczne i ręczne)](#3-uruchomienie-przeglądarki-edge-z-cdp-automatyczne-i-ręczne)
4. [Podpięcie czatu AI (DeepSeek, Gemini, Open WebUI, Qwen 3.8)](#4-podpięcie-czatu-ai-deepseek-gemini-open-webui-qwen-38)
5. [Przygotowanie dowolnego projektu (`.harness.json`, `CRITERIA.md`, `HARNESS.md`)](#5-przygotowanie-dowolnego-projektu-harnessjson-criteriamd-harnessmd)
6. [Tryb Single-Chat — codzienna praca z jednym agentem](#6-tryb-single-chat--codzienna-praca-z-jednym-agentem)
7. [Tryb Dual-Chat — Developer + niezależny Sędzia/Tester](#7-tryb-dual-chat--developer--niezależny-sędziatester)
8. [Wieczna pętla `--until-approved`, kryteria akceptacji i `--auto-commit`](#8-wieczna-pętla---until-approved-kryteria-akceptacji-i---auto-commit)
9. [Komendy interaktywne `/slash` w trakcie sesji](#9-komendy-interaktywne-slash-w-trakcie-sesji)
10. [6-warstwowy system konfiguracji (`.\harness.ps1 config` i `wizard`)](#10-6-warstwowy-system-konfiguracji-harnessps1-config-i-wizard)
11. [Statystyki, dashboard HTML, logi, checkpointy i wznawianie sesji](#11-statystyki-dashboard-html-logi-checkpointy-i-wznawianie-sesji)
12. [Polityka `strict`, zależności i licencje](#12-polityka-strict-zależności-i-licencje)
13. [Wersja minimalna pod Qwena (`minimal/` — tryb `approve` i `turbo`)](#13-wersja-minimalna-pod-qwena-minimal--tryb-approve-i-turbo)
14. [Natywna wtyczka do VS Code (`vscode-extension/` — panel, PPM, offline `.vsix`)](#14-natywna-wtyczka-do-vs-code-vscode-extension--panel-ppm-offline-vsix)
15. [Przełączanie wersji Git i rozwiązywanie problemów](#15-przełączanie-wersji-git-i-rozwiązywanie-problemów)

---

## 1. Jak działa `harness-ai` (w 30 sekund)

`harness-ai` zamienia zwykły przeglądarkowy chat AI (który **nie ma API**) w lokalnego agenta programistycznego pracującego w pętli:

```text
ANALIZA (repo_map / list_files / search_text / read_file)
   -> EDYCJA (replace_in_file / replace_lines / write_file z kopią zapasową)
   -> TEST / KOMPILACJA (run_command: dotnet / pytest / unittest / powershell / node)
   -> ODCZYT LOGÓW (exit_code, stdout, stderr)
   -> POPRAWKA -> WERYFIKACJA -> done (albo przekazanie do Sędziego w Dual-Chat)
```

- **Zero zewnętrznych usług i telemetrii:** Python rozmawia wyłącznie z lokalnym portem CDP przeglądarki (`http://127.0.0.1:9222`). Cały ruch do czatu AI idzie przez Twoją otwartą sesję przeglądarki Microsoft Edge.
- **Twardy sandbox jednego katalogu:** agent widzi i może modyfikować **wyłącznie pliki wewnątrz wskazanego katalogu projektu**. Wszystkie ścieżki przechodzą przez `safe_path()`, a każda komenda (nawet z `--auto-cmd`) przez `validate_command()`.
- **Jeden przypisany wątek per projekt:** harness zapamiętuje URL wątku czatu w `~/.web_agent_harness/threads.json` i wraca do niego przy kolejnym uruchomieniu (chyba że użyjesz `--new-thread`).

---

## 2. Wymagania i pierwsza konfiguracja środowiska

- **System:** Windows 10/11 (PowerShell 5.1+ lub 7+) albo Linux/macOS.
- **Python:** 3.10+ (zalecane `.venv` obok `web_agent_harness.py`) + dokładnie jedna paczka: `playwright` (licencja Apache-2.0; korzysta z zainstalowanego lokalnie Edge — **nie musisz** pobierać dodatkowego Chromium).
- **Narzędzia języków (opcjonalne, zależnie od Twoich projektów):** `.NET SDK` (`dotnet`), `PowerShell`, `Python`, `Node.js` (`node`/`npm`), `Git`.

### Sprawdzenie środowiska w 2 komendach (w katalogu `harness-ai`)
> [!NOTE]
> Nie musisz ręcznie aktywować `.venv` — launcher **`.\harness.ps1`** automatycznie używa `.venv\Scripts\python.exe`.

```powershell
# 1. Diagnostyka wszystkich narzędzi, przeglądarek, CDP i profili:
.\harness.ps1 doctor

# 2. Sprawdzenie zainstalowanych zależności, licencji i importów AST:
.\harness.ps1 compliance
```

Jeśli tworzysz `.venv` od zera na nowej maszynie (np. w katalogu `C:\DevTools\harness-ai`):
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install playwright
.\harness.ps1 doctor
.\harness.ps1 compliance
```

---

## 3. Uruchomienie przeglądarki Edge z CDP (automatyczne i ręczne)

Harness podłącza się do otwartego okna Microsoft Edge przez **Chrome DevTools Protocol (CDP)** na `127.0.0.1:9222` (i **nigdy** nie zamyka okna przeglądarki przy wyjściu).

### Wariant A — automatyczny przez launcher
```powershell
.\harness.ps1 browser deepseek
# (albo z automatycznym startem przy uruchomieniu agenta: dopisz --launch-browser)
```
Otworzy się osobne okno Edge z izolowanym profilem `C:\Users\<Ty>\.web_agent_harness\browser-profile`. **Zaloguj się w nim raz** — sesja logowania pozostanie zapisana w tym katalogu.

### Wariant B — ręczny z PowerShell
Uruchom Edge bezpośrednio z PowerShell (niezależnie od procesu Pythona):
```powershell
& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$env:USERPROFILE\.web_agent_harness\browser-profile" `
  "https://qwen.local"
```
Jeśli chcesz użyć **dwóch osobnych okien Edge** w trybie Dual-Chat, odpal drugie okno na porcie `9223` z osobnym profilem `browser-profile-9223` i przekaż `--judge-cdp http://127.0.0.1:9223`.

---

## 4. Podpięcie czatu AI (DeepSeek, Gemini, Open WebUI, Qwen 3.8)

### DeepSeek i Google Gemini (gotowe profile)
```powershell
.\harness.ps1 browser deepseek
# Zaloguj się w Edge (możesz też otworzyć drugą kartę https://gemini.google.com/app)
.\harness.ps1 check deepseek
.\harness.ps1 check gemini
```

### Lokalny Docker Open WebUI (np. Qwen / Ollama / vLLM)
```powershell
.\harness.ps1 config profile openwebui url http://192.168.1.50:3000
.\harness.ps1 check openwebui
```

### Własna instancja Qwen 3.8 (dowolny interfejs WebUI, Shadow DOM lub `iframe`)
1. Otwórz chat Qwena w oknie Edge z CDP 9222, zaloguj się i wyślij jedną krótką testową wiadomość (np. *"Napisz 3 linie w Pythonie w bloku kodu"*), żeby w DOM istniała co najmniej jedna odpowiedź AI.
2. Uruchom automatyczną sondę (nie wysyła prywatnych danych; zapisuje wykryte selektory do `profiles.json` z automatyczną kopią zapasową `.bak`):
   ```powershell
   .\harness.ps1 probe qwen --url https://qwen.local --save-profile qwen
   ```
3. Zweryfikuj i dostrój profil bez ręcznej edycji JSON:
   ```powershell
   .\harness.ps1 check qwen
   .\harness.ps1 config profile qwen stability_seconds 4.0
   .\harness.ps1 config profile qwen max_payload_chars 12000
   .\harness.ps1 config profile qwen prompt_style compact
   .\harness.ps1 config validate
   ```

> [!TIP]
> **Alternatywa ręczna (F12):** wklej [`devtools_probe.js`](../devtools_probe.js) do konsoli DevTools na karcie Qwena — skrypt skopiuje sugerowany JSON selektorów do schowka (wspiera Shadow DOM i `iframe`).

---

## 5. Przygotowanie dowolnego projektu (`.harness.json`, `CRITERIA.md`, `HARNESS.md`)

W katalogu docelowego projektu (np. `C:\Dev\MojProjekt`) możesz uruchomić **jedną komendę inicjalizującą**:

```powershell
.\harness.ps1 init C:\Dev\MojProjekt
```

Wygeneruje ona trzy bezpieczne pliki startowe dopasowane do wykrytych języków (C# / Python / PowerShell / Web):
1. **`C:\Dev\MojProjekt\.harness.json`** — lokalna konfiguracja projektu (`test_command`, `build_command`, `cmd_policy`, `max_payload_chars`, opcjonalnie `until_approved`, `auto_commit`, `acceptance_criteria`). **Chroniony przed edycją agenta.**
2. **`C:\Dev\MojProjekt\CRITERIA.md`** — checklista założeń `AC-1..AC-N`, które Sędzia/Tester musi potwierdzić testami zanim wyda `approved: true`. **Chroniony przed edycją agenta.**
3. **`C:\Dev\MojProjekt\.vscode\tasks.json`** — gotowe zadania w VS Code (`Ctrl+Shift+P` → `Tasks: Run Task` → `harness: ...`).

Możesz dodatkowo dodać w projekcie plik **`HARNESS.md`** (lub `.harness-instructions.md`) z zasadami projektu (np. konwencje nazewnictwa, zakaz modyfikacji migracji SQL) — harness automatycznie wstrzyknie go do `SYSTEM_PROMPT` i zablokuje agentowi jego edycję.

---

## 6. Tryb Single-Chat — codzienna praca z jednym agentem

```powershell
# Standardowa sesja interaktywna (wklejasz wieloliniowy prompt i kończysz linią END):
.\harness.ps1 run C:\Dev\MojProjekt --profile deepseek

# Z bramką testową --auto-verify (harness sam odpala test_command przed zaakceptowaniem done):
.\harness.ps1 run C:\Dev\MojProjekt --profile deepseek --test-cmd "dotnet test --nologo" --auto-verify

# Bezpieczny podgląd proponowanych zmian bez zapisu na dysk + budżet tokenów i czasu:
.\harness.ps1 run C:\Dev\MojProjekt --profile deepseek --dry-run --max-tokens 15000 --max-duration-s 300

# Jednorazowe zadanie z CLI (z automatycznym commitem Git po sukcesie):
.\harness.ps1 run C:\Dev\MojProjekt --profile deepseek --task "Napraw błąd w Calculator.cs i dodaj test" --auto-verify --auto-commit
```

**Jak pisać polecenia w sesji interaktywnej:**
- Wklej treść zadania (może mieć wiele linii i wklejone logi błędów), w nowej linii wpisz **`END`** i naciśnij Enter.
- W trakcie pracy agenta naciśnij **`Ctrl+C`**, aby wstrzymać pętlę i wstrzyknąć podpowiedź (albo samo `END`, aby przerwać zadanie).
- Przed wykonaniem każdej komendy `run_command` harness pyta `[y/N/a]` (`y` = tak raz, `a` = zatwierdzaj automatycznie w tej sesji — walidacja bezpieczeństwa **zawsze** działa).

---

## 7. Tryb Dual-Chat — Developer + niezależny Sędzia/Tester

W trybie Dual-Chat pracują **dwa niezależne czaty jednocześnie** na tym samym katalogu projektu:
- **Chat 1 (DEVELOPER):** analizuje projekt, edytuje kod, uruchamia testy i zgłasza gotowość (`done`).
- **Chat 2 (SĘDZIA / TESTER):** dostaje diff zmian i założenia, krytycznie przegląda kod, **pisze obok własne niezależne testy** (`test_judge.ps1`, `*.Tests.ps1`, `test_judge.py`, `tests/*` — domyślnie ma **blokadę edycji kodu produkcyjnego**!), uruchamia je w PowerShell i/lub Pythonie i wydaje strukturalny `verdict`. Jeśli odrzuci zmiany, uwagi + napisane testy + log błędów wracają do Developera na kolejną rundę.

### Najpopularniejsze układy kart i okien

```powershell
# 1. Lista dostępnych presetów i otwartych kart CDP:
.\harness.ps1 presets
.\harness.ps1 tabs

# 2. 2 osobne NOWE karty w samym DeepSeeku (Developer=DeepSeek + Sędzia=DeepSeek):
.\harness.ps1 dual C:\Dev\MojProjekt --preset deepseek-dual --dual-report dual_report.md

# 3. 2 osobne NOWE karty w Qwen 3.8 (kompaktowy prompt):
.\harness.ps1 dual C:\Dev\MojProjekt --preset qwen-dual

# 4. DeepSeek jako Developer + Google Gemini jako niezależny Sędzia:
.\harness.ps1 dual C:\Dev\MojProjekt --preset deepseek-gemini

# 5. Sam wskazujesz interaktywnie, na których JUŻ OTWARTYCH kartach mają pracować czaty:
.\harness.ps1 dual C:\Dev\MojProjekt deepseek --pick-tabs

# 6. Jawne numery kart z `.\harness.ps1 tabs`:
.\harness.ps1 dual C:\Dev\MojProjekt deepseek --dev-tab 1 --judge-tab 2

# 7. 2 osobne okna Edge (9222 = DEV, 9223 = SĘDZIA):
.\harness.ps1 dual C:\Dev\MojProjekt deepseek deepseek --cdp http://127.0.0.1:9222 --judge-cdp http://127.0.0.1:9223 --launch-browser

# 8. Osobne środowisko Python dla Sędziego (np. z dodatkowym pytest/mypy):
.\harness.ps1 dual C:\Dev\MojProjekt --preset deepseek-dual --judge-python C:\Dev\test-venv\Scripts\python.exe
```

---

## 8. Wieczna pętla `--until-approved`, kryteria akceptacji i `--auto-commit`

To najpotężniejszy tryb autonomiczny wprowadzony w serii `v4.1+`:

```powershell
.\harness.ps1 dual C:\Dev\MojProjekt --preset deepseek-dual `
  --until-approved --max-stagnation-rounds 3 --loop-cooldown 2 `
  --criteria "Wszystkie testy PowerShell i Python kończą się exit_code 0" `
  --criteria "Dzielenie przez zero rzuca ValueError — potwierdzone testem jednostkowym" `
  --criteria "Obsługa wartości 0 i ujemnych potwierdzona w test_judge.ps1" `
  --auto-commit --auto-commit-branch harness/zadanie-1 `
  --dual-report raport_dual.md
```

### Co dokładnie gwarantuje ten tryb?
1. **Brak przedwczesnego zakończenia:** `--until-approved` (lub `--max-rounds 0`) powtarza rundy Developer ↔ Sędzia dopóki Sędzia nie spełni jednocześnie **4 warunków**:
   - uruchomił testy po ostatniej edycji i uzyskał `exit_code == 0`,
   - każde zdefiniowane kryterium `AC-1..AC-N` ma `passed: true` oraz konkretny dowód w polu `evidence`,
   - lista `issues` jest pusta (`[]`),
   - lista `remaining_improvements` jest pusta (`[]`).
2. **Bezpiecznik stagnacji (`--max-stagnation-rounds 3`):** jeśli Sędzia przez 3 rundy z rzędu zgłasza identyczne problemy, pętla pauzuje i pyta Cię o podpowiedź (albo przerywa ze statusem `stagnated`, gdy wpiszesz samo `END`).
3. **Automatyczne, bezpieczne commity etapowe Git (`--auto-commit`):**
   - `chore(harness): [dev-round-N]` — po każdej rundzie Developera,
   - `test(harness): [judge-tests-round-N]` — zapisuje niezależne testy dopisane przez Sędziego po odrzuceniu,
   - `feat(harness): [verified-round-N] APPROVED (X/10)` — końcowy commit-kamień milowy zawierający dowody spełnienia `AC-1..AC-N` w opisie commita.
   - Zawsze `shell=False`, **nigdy `git push`**, **nigdy `reset --hard`**, automatyczne pomijanie plików wrażliwych (`.env`, `*.key`, `secrets.json`, `*.pem`) i redakcja sekretów z treści commitów.
4. **Szybki test na żywo bez własnego projektu (na izolowanej kopii tymczasowej):**
   ```powershell
   .\harness.ps1 smoke-dual ps-py-dual --preset deepseek-dual --until-approved --auto-commit --dual-report dual_smoke.md
   ```

---

## 9. Komendy interaktywne `/slash` w trakcie sesji

W trybie interaktywnym wpisujesz je bezpośrednio (bez `END`):

| Grupa | Komenda | Działanie |
|---|---|---|
| **Stan i podgląd** | `/help` | Lista wszystkich komend `/slash`. |
| | `/status` | Profil, URL kart, polityka, kryteria, auto-commit, zużycie kontekstu `[ctx ~X%]`. |
| | `/diff [ścieżka]` | Podgląd bieżących zmian (`git diff` lub backupy). |
| | `/patch [plik.patch]` | Eksport zmian do pliku unified diff (z redakcją sekretów). |
| | `/tabs` / `/doctor` / `/stats` / `/config` | Karty CDP, środowisko, statystyki historyczne, pełna konfiguracja JSON. |
| **Kryteria i pętla** | `/rounds <0-20\|until>` | Zmiana limitu rund Dual-Chat w locie (`0` lub `until` włącza `--until-approved`). |
| | `/criteria [list\|add <opis>\|clear\|save]` | Podgląd, dodawanie, czyszczenie i zapis kryteriów akceptacji do `CRITERIA.md`. |
| | `/autocommit [status\|on [gałąź]\|off]` | Podgląd historii commitów sesji lub włączenie/wyłączenie auto-commitu w locie. |
| | `/verify [komenda]` | Ręczne uruchomienie testów projektu (`test_command`). |
| **Kontekst i bezpieczeństwo** | `/context add <plik>` / `/context clear` | Przypinanie plików projektu do `SYSTEM_PROMPT`. |
| | `/checkpoint save [nazwa]` / `list` / `restore <nazwa>` | Nazwane punkty kontrolne workspace i natychmiastowy powrót do zapisanego stanu. |
| | `/undo` / `/undo-all` / `/backups` | Cofnięcie ostatniej lub wszystkich edycji bieżącej sesji. |
| | `/handoff [plik.md]` | Zwarty brief stanu zadania do przeniesienia do nowego wątku czatu. |
| | `/compliance` | Natychmiastowy przegląd zależności, licencji i importów AST wewnątrz sesji. |
| **Strojenie w locie** | `/delay <sek> [jitter]` | Tempo między turami (np. `/delay 2.0 0.5`). |
| | `/payload <znaki>` / `/output <znaki>` | Limity wielkości promptu i wyniku narzędzia. |
| | `/policy <default\|strict\|readonly>` | Zmiana polityki komend w locie. |
| | `/prompt-style <standard\|compact>` | Przełączenie stylu promptu (`compact` = ~45% mniej tokenów). |
| | `/dry-run <on\|off>` | Włączenie/wyłączenie symulacji zapisu. |
| | `/export [plik.md]` / `/reset-context` / `/exit` | Eksport logu do Markdown / odświeżenie `SYSTEM_PROMPT` / wyjście. |

---

## 10. 6-warstwowy system konfiguracji (`.\harness.ps1 config` i `wizard`)

Kolejność nadpisywania (od najniższej do najwyższej):
`1. Domyślne` → `2. Profil (profiles.json)` → `3. Globalne użytkownika (~/.web_agent_harness/config.json)` → `4. Projekt (<workspace>/.harness.json)` → `5. Preset Dual-Chat (dual_presets.json)` → `6. Flagi CLI (zawsze wygrywają)`.

```powershell
# Interaktywny kreator (5 kroków, w tym opcja '4. strict-full' oraz '0/until' dla --until-approved):
.\harness.ps1 wizard C:\Dev\MojProjekt

# Podgląd wszystkich efektywnych wartości z dokładnym źródłem każdego klucza:
.\harness.ps1 config show C:\Dev\MojProjekt
.\harness.ps1 config keys

# Ustawienia globalne i projektowe:
.\harness.ps1 config set cmd_policy strict
.\harness.ps1 config set auto_verify true --project C:\Dev\MojProjekt
.\harness.ps1 config set until_approved true --project C:\Dev\MojProjekt
.\harness.ps1 config set auto_commit true --project C:\Dev\MojProjekt
.\harness.ps1 config set auto_commit_branch harness/dev --project C:\Dev\MojProjekt

# Edycja profili i tworzenie własnych presetów Dual-Chat:
.\harness.ps1 config profile qwen url http://192.168.1.50:3000
.\harness.ps1 config preset custom-qwen qwen qwen --tab-mode pick --prompt-style compact --max-rounds 0

# Walidacja wszystkich plików JSON naraz:
.\harness.ps1 config validate C:\Dev\MojProjekt
```

Szczegóły wszystkich kluczy i gotowe szablony `.harness.json` są w [docs/CONFIGURATION.md](CONFIGURATION.md).

---

## 11. Statystyki, dashboard HTML, logi, checkpointy i wznawianie sesji

```powershell
# Raport statystyk w konsoli (Tur/z, s/tura, tokeny, błędy protokołu, porównanie profili):
.\harness.ps1 stats

# Offline dashboard HTML z wykresami inline SVG i filtrem DEV / JUDGE / SINGLE:
.\harness.ps1 dashboard dashboard.html
start .\dashboard.html

# Benchmark 2+ profili na tym samym zadaniu + raport porównawczy HTML:
.\harness.ps1 compare deepseek,gemini csharp-bugfix

# Eksport najnowszego logu sesji do czytelnego Markdown (z redakcją sekretów):
.\harness.ps1 export-log ostatnia_sesja.md

# Wznowienie przerwanej sesji na czystym wątku z gotowym briefem handoff:
.\harness.ps1 sessions C:\Dev\MojProjekt
.\harness.ps1 run C:\Dev\MojProjekt --new-thread --resume

# Cofnięcie edycji z zewnątrz (nawet po zamknięciu harnessa):
.venv\Scripts\python.exe web_agent_harness.py --list-backups
.venv\Scripts\python.exe web_agent_harness.py --rollback
```

---

## 12. Polityka `strict`, zależności i licencje

1. **Licencje permisywne (ZERO GPL/AGPL):** `harness-ai` (`MIT`), `Python 3` (`PSF-2.0`), `playwright` (`Apache-2.0`), `greenlet` (`MIT AND PSF-2.0`).
2. **Szybkie sprawdzenie zależności, licencji i importów AST (tekst lub JSON):**
   ```powershell
   .\harness.ps1 compliance
   .\harness.ps1 compliance --json > compliance_report.json
   ```
3. **Konfiguracja restrykcyjnej polityki `--cmd-policy strict` (ustaw raz globalnie):**
   ```powershell
   .\harness.ps1 config set cmd_policy strict
   .\harness.ps1 config set profile qwen
   .\harness.ps1 config set prompt_style compact
   .\harness.ps1 config set auto_cmd false
   .\harness.ps1 config set auto_verify true
   ```
   W trybie `--cmd-policy strict` dozwolone są wyłącznie standardowe narzędzia developerskie (`python`, `dotnet`, `node`, `npm`, `git` read-only), a każde wywołanie PowerShell zawsze wymaga ręcznej zgody `[y/N]`.

---

## 13. Wersja minimalna pod Qwena (`minimal/` — tryb `approve` i `turbo`)

Jeśli chcesz uruchomić **najmniejszy, jednoplikowy** wariant (1 plik `minimal/qwen_mini_harness.py`, ZERO importów z `harness/`, tylko 6 narzędzi: `list_files`, `read_file`, `replace_in_file`, `write_file`, `run_command`, `done`):

```powershell
# 1. Sprawdź selektory DOM instancji Qwena (zero wysłanych wiadomości):
.\minimal\run_mini.ps1 --check --profile qwen --url https://qwen.local

# 2. Tryb ZATWIERDZANIA (domyślny — pyta [y/N/t=turbo] przed każdą edycją z diffem i każdą komendą):
.\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --url https://qwen.local --mode approve --strict

# 3. Tryb TURBO (autonomiczna pętla edycji i testów, sandbox nadal działa!):
.\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --url https://qwen.local --turbo --strict
# (można też wywołać z głównego launchera: .\harness.ps1 mini C:\Dev\MojProjekt --turbo --strict)
```
W trakcie sesji wpisz `/turbo` lub `/approve`, aby przełączyć tryb w locie (szczegóły: [minimal/README.md](../minimal/README.md)).

---

## 14. Natywna wtyczka do VS Code (`vscode-extension/` — Standalone 0-Python + Python CLI, offline `.vsix`)

Wtyczka VS Code jest **w 100% samowystarczalna jako jeden plik `.vsix` (~50 KB, `0` paczek `npm`)**, a jednocześnie zachowuje pełną obsługę otwartego kodu Python CLI:

- **Instalacja 1-plikowa `.vsix` (ZERO Pythona / `.venv` / Playwrighta / `git clone`):**
  ```powershell
  code --install-extension .\harness-ai-vscode-4.6.0.vsix --force
  # (albo w VS Code: Extensions -> ... -> Install from VSIX...)
  ```
  W panelu bocznym wybierasz **`Standalone Native — Single-Chat (0 Python)`** lub **`Standalone Native — Dual-Chat (0 Python)`**. Wtyczka łączy się bezpośrednio po lokalnym WebSocket CDP (`127.0.0.1:9222`) i obsługuje Shadow DOM Qwena, `<tool_call>`, `Approve`, `TURBO`, `Plan Mode`, `Diff + CodeLens`, `--only-file`, `--pick-tabs`, `--auto-commit` oraz regułę ręcznego PowerShell w `strict`.
- **Na maszynie z otwartym repozytorium Python (`harness/` + `minimal/`):**
  ```powershell
  .\harness.ps1 install-vscode-ext               # buduje offline .vsix i instaluje
  .\harness.ps1 install-vscode-ext --build-only  # tylko buduje plik .vsix do ręcznej instalacji
  ```
  W karcie **3. Model i tryb pracy** możesz przełączać się 1 kliknięciem między silnikiem **Standalone Native (0 Python)** a otwartymi silnikami **Python CLI (`Minimal Qwen` / `Pełny Single-Chat` / `Pełny Dual-Chat`)**.
- **Oddzielna karta „Tryb zatwierdzania i zakres zmian”:** `Approve` / `TURBO` / **Podgląd Diff + akceptacja bloków** / **Tryb PLAN (read-only)** z przyciskami CodeLens **`✓ Zaakceptuj blok` | `✗ Odrzuć blok` | `⇄ Podgląd Diff` | `✓ Zaakceptuj cały plik`** oraz checkboxem **Tylko aktywny plik (`--only-file`)**.
- **Dwa osobne terminale (`Harness AI: Agent` i `Harness AI: Tools`)** dla Python CLI oraz dedykowany kanał **Output → `Harness AI (Native)`** i przycisk **`Stop`** dla silnika Native.
- **Publikacja na GitHub:** użyj `.\publish_github.ps1 -CheckOnly`, a potem `.\publish_github.ps1 -CreatePrivate` lub `-RepoUrl https://github.com/TWOJ_LOGIN/harness-ai.git` (szczegóły: [vscode-extension/README.md](../vscode-extension/README.md)).

---

## 15. Przełączanie wersji Git i rozwiązywanie problemów

### Przełączanie się między zapisanymi wersjami Git (`v0.2.0` → `v4.5.0`)
```powershell
git tag -l --sort=v:refname -n1               # lista wszystkich 34 zapisanych wersji
git checkout v4.0.0                           # przełączenie na starszą wersję
git checkout main                             # powrót do najnowszej wersji
git worktree add ..\harness-v3.3 v3.3.0       # równoległe porównanie dwóch wersji bez przełączania main
```
Pełny opis każdej wersji znajduje się w [docs/VERSIONS.md](VERSIONS.md).

### Najczęstsze problemy i szybkie rozwiązania
- **`Katalog projektu nie istnieje: C:\sciezka\do\projektu`** — zamień przykładową ścieżkę na realny katalog istniejący na dysku (np. `C:\Dev\MojProjekt` albo `.`).
- **`CDP http://127.0.0.1:9222 nie nasłuchuje`** — uruchom najpierw `.\harness.ps1 browser deepseek` (albo przycisk `Edge CDP` we wtyczce / ręcznie Edge z `--remote-debugging-port=9222 --user-data-dir=...`).
- **Model z trybem „thinking” urywa odpowiedzi** — ustaw `stop_button_selector` i zwiększ `stability_seconds` (`.\harness.ps1 config profile qwen stability_seconds 4.5`).
- **Wątek lokalnego Qwena zbliża się do limitu kontekstu (`[ctx ~85%]`)** — wpisz `/handoff`, a następnie uruchom z `--new-thread --resume --prompt-style compact`.
- **Testy samego harnessa (zawsze bezpieczne — nigdy nie dotykają `sandbox/` ani `sandbox2/`):**
  ```powershell
  .\harness.ps1 test       # wszystkie testy jednostkowe (Python + Node.js wtyczki)
  .\harness.ps1 test-cdp   # wszystkie 18 realnych testów E2E na bezgłowym Edge CDP (w tym czysty silnik Native JS!)
  ```
