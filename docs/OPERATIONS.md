# Podręcznik codziennej pracy (`v4.6`)

[README](../README.md) · [CLI Reference](CLI_REFERENCE.md) · [Configuration](CONFIGURATION.md) · **Operations** · [Architecture](ARCHITECTURE.md) · [User Manual (PL)](USER_MANUAL.md) · [Versions](VERSIONS.md)

Wszystkie komendy w VS Code możesz uruchamiać przez **`.\harness.ps1`** (automatycznie wybiera lokalne `.venv\Scripts\python.exe`), bezpośrednio przez `python web_agent_harness.py` albo przez `Ctrl+Shift+P` → `Tasks: Run Task` → `harness: ...`.

---

## 1. Ściągawka komend `.\harness.ps1`

### Start, diagnostyka i konfiguracja
```powershell
.\harness.ps1 doctor                          # pełna diagnostyka: Python, dotnet, node, npm, PowerShell, Edge, CDP, profile
.\harness.ps1 init C:\twoj\projekt            # przygotuj projekt: .harness.json + CRITERIA.md + .vscode/tasks.json
.\harness.ps1 mini C:\twoj\projekt --mode approve --strict # minimalny 1-plikowy harness pod Qwena (albo --turbo)
.\harness.ps1 install-vscode-ext              # zbuduj offline .vsix i zainstaluj natywną wtyczkę VS Code
.\harness.ps1 wizard C:\twoj\projekt          # kreator 5-krokowy (w tym preset strict-full i --until-approved)
.\harness.ps1 config show C:\twoj\projekt     # tabela efektywnych ustawień ze źródłem każdego parametru
.\harness.ps1 config validate C:\twoj\projekt # walidacja profiles.json, dual_presets.json, config.json i .harness.json
.\harness.ps1 browser deepseek                # uruchom Edge z CDP 9222 i otwórz czat
.\harness.ps1 tabs                            # ponumerowana lista otwartych kart CDP (do --tab / --dev-tab / --judge-tab)
.\harness.ps1 presets                         # lista presetów Dual-Chat z dual_presets.json
.\harness.ps1 check deepseek                  # weryfikacja selektorów DOM (bez wysyłania wiadomości)
```

### Praca Single-Chat i bramka `--auto-verify`
```powershell
# Standardowa sesja na projekcie:
.\harness.ps1 run C:\twoj\projekt --profile deepseek --launch-browser

# Z bramką pre-done (harness sam odpala testy przed zaakceptowaniem done i wraca do modelu przy FAIL):
.\harness.ps1 run C:\twoj\projekt --profile deepseek --test-cmd "dotnet test --nologo" --auto-verify

# Podgląd zmian bez modyfikowania plików na dysku + twardy budżet:
.\harness.ps1 run C:\twoj\projekt --profile deepseek --dry-run --max-tokens 12000 --max-duration-s 300

# Wznowienie ostatniej sesji projektu na świeżym wątku z gotowym briefem handoff:
.\harness.ps1 sessions
.\harness.ps1 run C:\twoj\projekt --profile deepseek --new-thread --resume
```

### Praca Dual-Chat (Developer + niezależny Sędzia/Tester)
```powershell
# 2 osobne NOWE karty w samym DeepSeeku (Developer + Sędzia):
.\harness.ps1 dual C:\twoj\projekt --preset deepseek-dual --dual-report dual_report.md

# 2 osobne karty w hostowanym Qwen 3.8 (kompaktowy prompt):
.\harness.ps1 dual C:\twoj\projekt --preset qwen-dual

# Sam wybierasz interaktywnie, na których otwartych kartach pracują oba czaty:
.\harness.ps1 dual C:\twoj\projekt deepseek --pick-tabs

# Albo wprost po numerach z `.\harness.ps1 tabs`:
.\harness.ps1 dual C:\twoj\projekt deepseek --dev-tab 1 --judge-tab 2

# 2 osobne okna Edge (9222 = DEV, 9223 = SĘDZIA):
.\harness.ps1 dual C:\twoj\projekt deepseek deepseek --cdp http://127.0.0.1:9222 --judge-cdp http://127.0.0.1:9223 --launch-browser

# Wieczna pętla aż Sędzia potwierdzi WSZYSTKIE założenia + automatyczne commity etapowe na bezpiecznej gałęzi:
.\harness.ps1 dual C:\twoj\projekt --preset deepseek-dual --until-approved `
  --criteria "Obsługa wartości 0 i ujemnych potwierdzona testem" `
  --criteria "Wszystkie testy PowerShell i Python kończą się exit_code 0" `
  --auto-commit --auto-commit-branch harness/zadanie-1 --dual-report dual_report.md

# Przegląd zainstalowanych zależności, licencji i lokalnych importów AST (tekst lub JSON):
.\harness.ps1 compliance
.\harness.ps1 compliance --json
```

### Statystyki, raporty i testy samego harnessa
```powershell
.\harness.ps1 stats                           # raport statystyk z stats.jsonl (Tur/z, s/tura, tokeny, błędy)
.\harness.ps1 dashboard dashboard.html        # offline dashboard HTML z wykresami SVG i filtrem ról DEV/JUDGE/SINGLE
.\harness.ps1 export-log ostatnia_sesja.md    # eksport najnowszego logu do czytelnego Markdown
.\harness.ps1 smoke csharp-bugfix deepseek    # bezpieczny smoke test E2E na izolowanym katalogu tymczasowym
.\harness.ps1 smoke-dual ps-py-dual --preset deepseek-dual --until-approved --auto-commit --record-stats
.\harness.ps1 compare deepseek,gemini csharp-bugfix
.\harness.ps1 test                            # wszystkie testy jednostkowe (bez przeglądarki)
.\harness.ps1 test-cdp                        # wszystkie realne testy E2E na bezgłowym Edge CDP
```

---

## 2. Komendy interaktywne `/slash` (w trakcie sesji, bez wpisywania `END`)

Podczas normalnego promptu wklejasz treść wieloliniową i kończysz linią `END`. Komendy zaczynające się od `/` wykonują się natychmiast:

| Komenda | Działanie |
|---|---|
| `/help` | Wyświetla skróconą pomoc wszystkich komend. |
| `/status` | Bieżący profil, URL karty (w Dual-Chat obie karty), polityka, zużycie kontekstu, zmodyfikowane pliki. |
| `/diff [ścieżka]` | Aktualne zmiany w workspace (`git diff` albo migawki `BackupManager`). |
| `/patch [plik.patch]` | Eksport zmian do pliku unified diff (z redakcją sekretów). |
| `/verify [komenda]` | Ręczne uruchomienie komendy testowej projektu (`test_command`). |
| `/context add <plik>` / `/context clear` | Przypinanie / czyszczenie plików kontekstowych w `SYSTEM_PROMPT`. |
| `/checkpoint save [nazwa]` | Zapisuje lekki punkt kontrolny workspace (bez duplikacji plików). |
| `/checkpoint list` / `/checkpoint restore <nazwa>` | Lista punktów kontrolnych i cofnięcie workspace dokładnie do wskazanego punktu. |
| `/handoff [plik.md]` | Generuje zwarty brief przekazania stanu (idealny przy przepełnieniu okna kontekstu Qwena). |
| `/undo` / `/undo-all` / `/backups` | Cofnięcie ostatniej lub wszystkich edycji bieżącej sesji. |
| `/delay <sek> [jitter]` | Zmiana tempa między turami w locie (np. `/delay 2.0 0.5`). |
| `/payload <znaki>` / `/output <znaki>` | Zmiana limitów payloadu / wyjścia narzędzia w locie. |
| `/policy <default\|strict\|readonly>` | Zmiana polityki komend w locie. |
| `/prompt-style <standard\|compact>` | Przełączenie stylu promptu (odświeży prompt w kolejnym zadaniu). |
| `/dry-run <on\|off>` | Włączenie/wyłączenie symulacji zapisu. |
| `/rounds <0-20\|until>` | Zmiana limitu rund Dual-Chat w locie (`0` lub `until` włącza wieczną pętlę `--until-approved`). |
| `/criteria [list\|add <opis>\|clear\|save]` | Podgląd, dodawanie, czyszczenie lub zapis kryteriów akceptacji do `CRITERIA.md`. |
| `/autocommit [status\|on [gałąź]\|off]` | Podgląd historii automatycznych commitów Git albo przełączenie w locie. |
| `/compliance` | Szybkie sprawdzenie zależności, licencji i importów AST bez przerywania sesji. |
| `/tabs` / `/doctor` / `/stats` / `/config` / `/export` | Diagnostyka i eksport bez przerywania sesji. |
| `/reset-context` / `/exit` | Ponowne wysłanie pełnego `SYSTEM_PROMPT` / zakończenie sesji. |

> [!TIP]
> **Pauza w trakcie pętli (`Ctrl+C`):** naciśnięcie `Ctrl+C` podczas kroku agenta zatrzymuje bieżącą pętlę i pozwala wstrzyknąć podpowiedź (zakończoną `END`) albo przerwać zadanie (samo `END`).

---

## 3. Rozwiązywanie najczęstszych problemów

- **`CDP http://127.0.0.1:9222 nie nasłuchuje`** — uruchom `.\harness.ps1 browser deepseek` (albo dodaj `--launch-browser` do polecenia `run`/`dual`). Pamiętaj, że Edge/Chrome wymaga osobnego `--user-data-dir`, co launcher robi automatycznie w `~/.web_agent_harness/browser-profile`.
- **`Niepoprawny numer portu w adresie URL`** — zastąp placeholdery typu `TWOJ_IP:PORT` prawdziwym adresem (np. `http://192.168.1.50:3000`).
- **Model nie kończy generowania / urywa odpowiedź (tryb „thinking”)** — ustaw `stop_button_selector` i zwiększ `stability_seconds` (`.\harness.ps1 config profile qwen stability_seconds 4.5`).
- **Wątek Qwena przekracza 80% okna kontekstowego** — wywołaj `/handoff`, otwórz nowy wątek (`--new-thread --resume`) i użyj `--prompt-style compact`.
- **Agent zepsuł kilka plików** — wywołaj `/checkpoint list` i `/checkpoint restore before_task_1` (albo z zewnątrz `python web_agent_harness.py --rollback`).
