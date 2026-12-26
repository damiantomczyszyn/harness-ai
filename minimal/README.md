# Minimalna wersja testowa (`minimal/`)

Samodzielna, **jednoplikowa** (~740 linii) edycja `harness-ai` dla **jednego czatu AI** (Qwen 3.8 / DeepSeek / Gemini / Open WebUI).

- **Zero importów z reszty repozytorium** — folder `minimal/` działa niezależnie od pakietu `harness/`.
- **Zależności:** wyłącznie biblioteka standardowa Pythona (`PSF-2.0`) + `playwright` (`Apache-2.0`). Zero telemetrii, zero `eval`/`exec`/`pickle`.
- **Tylko 6 podstawowych narzędzi:** `list_files`, `read_file`, `replace_in_file`, `write_file`, `run_command`, `done`.
- **Sandbox jednego katalogu zawsze aktywny (w obu trybach):** walidacja ścieżek (`safe_path`), blokada `.env`/`*.key`/`secrets.json`, maskowanie wrażliwych ciągów, blokada `..`, operatorów powłoki (`& | ; > <`), zmiennych środowiskowych i komend `watch`.

---

## Dwa tryby pracy

| Tryb | Flaga CLI | Jak działa? |
|---|---|---|
| **Zatwierdzanie (domyślny)** | `--mode approve` | Przed **każdą** edycją pliku pokazuje diff i pyta `[y/N/t=turbo]`, oraz przed **każdą** komendą pyta `[y/N/t=turbo]`. |
| **Tryb TURBO** | `--mode turbo` lub `--turbo` | Automatycznie zatwierdza edycje i dozwolone komendy w sandboxie (z wyjątkiem PowerShell w `--strict`, który zawsze wymaga ręcznej zgody). W trakcie sesji możesz przełączać się wpisując `/turbo` albo `/approve` (albo wciskając `t`). |

---

## Szybki start (3 kroki)

### 1. Otwórz Edge z lokalnym portem CDP (`127.0.0.1:9222`) i otwórz swój czat AI
```powershell
& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$env:USERPROFILE\.web_agent_harness\browser-profile" `
  "https://qwen.local"
```

### 2. Zweryfikuj selektory DOM (bez wysyłania żadnej wiadomości)
```powershell
.\minimal\run_mini.ps1 --check --profile qwen --url https://qwen.local
# (albo na DeepSeek:)
.\minimal\run_mini.ps1 --check --profile deepseek
```

### 3. Uruchom na projekcie w trybie `approve` albo `turbo`
```powershell
# Tryb wymagający zatwierdzenia każdej edycji i komendy + lista dozwolonych narzędzi --strict:
.\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --url https://qwen.local --mode approve --strict

# Tryb TURBO (szybka pętla analiza -> edycja -> test -> poprawka wewnątrz sandboxa):
.\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --url https://qwen.local --turbo --strict

# Z obsługą skryptów testowych PowerShell (.ps1):
.\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --mode approve --strict --allow-pwsh
```

### Komendy w trakcie sesji
- Wklej zadanie (wiele linii) i zakończ słowem **`END`**.
- Wpisz `/turbo` lub `/approve`, aby przełączyć tryb w locie; `/exit`, aby wyjść (okno Edge pozostaje otwarte).
- `Ctrl+C` w trakcie kroku agenta pozwala wstrzyknąć podpowiedź albo przerwać zadanie.
