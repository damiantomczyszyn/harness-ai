# Przewodnik konfiguracji (`v4.6`)

[README](../README.md) · [CLI Reference](CLI_REFERENCE.md) · **Configuration** · [Operations](OPERATIONS.md) · [Architecture](ARCHITECTURE.md) · [User Manual (PL)](USER_MANUAL.md) · [Versions](VERSIONS.md)

Wszystkie ustawienia w `harness-ai` działają w jednym, walidowanym systemie warstwowym ([`harness/config.py`](../harness/config.py)). Zamiast ręcznej edycji plików JSON możesz użyć kreatora (`.\harness.ps1 wizard`) lub poleceń `.\harness.ps1 config ...`.

---

## 1. Jak działa kaskada warstw konfiguracji

Każda kolejna warstwa nadpisuje poprzednią (najwyżej stoją jawne flagi CLI):

```mermaid
flowchart LR
    D["1. Domyślne<br/>(CONFIG_SCHEMA)"] --> P["2. Profil czatu<br/>(profiles.json)"]
    P --> G["3. Globalne użytkownika<br/>(~/.web_agent_harness/config.json)"]
    G --> PR["4. Projekt<br/>(&lt;workspace&gt;/.harness.json)"]
    PR --> DP["5. Preset Dual-Chat<br/>(dual_presets.json)"]
    DP --> CLI["6. Flagi CLI<br/>(zawsze wygrywają)"]
```

Aby w każdej chwili zobaczyć **efektywną wartość każdego parametru i jego dokładne źródło**, uruchom:
```powershell
.\harness.ps1 config show
.\harness.ps1 config show C:\twoj\projekt
```

---

## 2. Zarządzanie konfiguracją w 1 komendzie (`harness.ps1 config`)

| Cel | Komenda PowerShell |
|---|---|
| Interaktywny kreator (5 pytań, zapis globalny lub w projekcie) | `.\harness.ps1 wizard [C:\twoj\projekt]` |
| Podgląd wszystkich efektywnych ustawień i ich źródeł | `.\harness.ps1 config show [C:\twoj\projekt]` |
| Pełna lista dostępnych kluczy, typów i opisów | `.\harness.ps1 config keys` |
| Ustawienie **globalne** (dla wszystkich projektów) | `.\harness.ps1 config set profile deepseek` |
| Ustawienie **dla konkretnego projektu** (`.harness.json`) | `.\harness.ps1 config set auto_verify true --project C:\twoj\projekt` |
| Sprawdzenie pojedynczego klucza + skąd pochodzi | `.\harness.ps1 config get max_payload_chars C:\twoj\projekt` |
| Usunięcie nadpisania (powrót do warstwy niższej) | `.\harness.ps1 config unset min_turn_delay_seconds` |
| Reset całego pliku konfiguracji (globalnego lub projektu) | `.\harness.ps1 config reset [--project C:\twoj\projekt]` |
| Sprawdzenie poprawności WSZYSTKICH plików JSON naraz | `.\harness.ps1 config validate [C:\twoj\projekt]` |
| Zmiana pola profilu w `profiles.json` (z automatyczną kopią `.bak`) | `.\harness.ps1 config profile qwen url http://192.168.1.50:3000` |
| Zapisanie własnego presetu Dual-Chat w `dual_presets.json` | `.\harness.ps1 config preset custom-qwen qwen deepseek --tab-mode new --prompt-style compact` |

---

## 3. Najważniejsze klucze konfiguracji

Pełną, zawsze aktualną listę ze wszystkimi typami i zakresami wypisze `.\harness.ps1 config keys`.

### Czat i tempo
- `profile` — domyślny profil czatu (`deepseek`, `gemini`, `openwebui`, `qwen`, `webui`).
- `cdp` — port CDP głównego okna Edge/Chrome (domyślnie `http://127.0.0.1:9222`).
- `prompt_style` — `standard` albo `compact` (~45% mniej tokenów, zalecane dla lokalnego Qwena 16k).
- `max_output_chars` / `max_payload_chars` — limity wielkości wyników narzędzi i całego promptu na turę.
- `context_window_tokens` — rozmiar okna kontekstu modelu (ostrzeżenia przy 70% i 85%, licznik `[ctx ~X%]`).
- `min_turn_delay_seconds` / `turn_delay_jitter_seconds` — minimalna przerwa i losowy jitter między turami.

### Sandbox, edycja i testy
- `lang` — `auto` | `python` | `csharp` | `powershell` | `web`.
- `cmd_policy` — `default` (blocklista groźnych komend) | `strict` (allowlista narzędzi dev) | `readonly` (tylko odczyt i testy).
- `allow_pwsh` — zezwala na kontrolowany PowerShell (`-NoProfile -NonInteractive -File ...` lub `Invoke-Pester`).
- `allow_fuzzy_edit` — `true` (domyślnie): elastyczne dopasowanie wcięć i numerów linii w `replace_in_file`.
- `test_command` / `build_command` — domyślne komendy projektu (używane w prompcie, `/verify` i `--auto-verify`).
- `auto_verify` — `true`: bramka pre-`done`, która sama odpala `test_command` przed zaakceptowaniem zakończenia.
- `context_files` — lista plików projektu przypinanych na stałe do promptu systemowego (maks. 5).
- `dry_run` / `read_only` / `approve_writes` / `auto_cmd` — tryby bezpieczeństwa i zatwierdzania.

### Dual-Chat, wieczna pętla, kryteria i auto-commit Git
- `dual` / `dual_preset` — domyślny tryb Dual-Chat oraz preset (`deepseek-dual`, `qwen-dual`, `openwebui-dual`, `deepseek-gemini`, `qwen-gemini`, `gemini-dual`).
- `judge_profile`, `judge_url`, `judge_cdp`, `judge_python` — profil, URL, osobne okno Edge i osobny Python dla Sędziego/Testera.
- `tab_mode` — `auto` | `new` (nowe czyste karty) | `pick` (interaktywny wybór kart) | `existing` (wyłącznie już otwarte karty).
- `dev_tab`, `judge_tab`, `max_rounds` — jawne numery kart (`.\harness.ps1 tabs`) oraz limit rund poprawkowych (`0..20`, gdzie `0` = bez limitu, jak `--until-approved`).
- `until_approved`, `max_stagnation_rounds`, `loop_cooldown_seconds` — wieczna pętla do pełnego zatwierdzenia Sędziego, bezpiecznik stagnacji (domyślnie `3`) oraz pauza między rundami (s).
- `acceptance_criteria` — lista założeń projektu (`AC-1..AC-N`), które testy Sędziego muszą potwierdzić (łączona automatycznie z `CRITERIA.md`, `--criteria-file` i `--criteria`).
- `auto_commit`, `auto_commit_branch` — bezpieczne automatyczne commity Git w kluczowych etapach (z pomijaniem `.env`/`*.key` i opcjonalną gałęzią roboczą).

---

## 4. Podpięcie poszczególnych modeli i web-chatów

### DeepSeek i Google Gemini (gotowe od razu)
```powershell
.\harness.ps1 browser deepseek       # uruchamia Edge z CDP 9222 i otwiera DeepSeek
# Zaloguj się w oknie Edge (opcjonalnie otwórz też drugą kartę https://gemini.google.com/app)
.\harness.ps1 check deepseek
.\harness.ps1 check gemini
```

### Lokalny Docker Open WebUI (np. Qwen / Ollama / vLLM)
```powershell
.\harness.ps1 config profile openwebui url http://192.168.1.50:3000
.\harness.ps1 check openwebui
.\harness.ps1 dual C:\twoj\projekt --preset openwebui-dual
```

### Własna instancja Qwen 3.8 (dowolny interfejs WebUI, Shadow DOM lub `iframe`)
1. Otwórz adres swojej instancji Qwena w oknie Edge uruchomionym przez `.\harness.ps1 browser`, zaloguj się i wyślij jedną krótką wiadomość (np. *"Napisz 3 linie w Pythonie w bloku kodu"*), żeby w DOM była co najmniej jedna odpowiedź z blokiem `<pre>`.
2. Uruchom automatyczną sondę (nie wysyła ani nie odczytuje prywatnych treści — zapisuje selektory w `profiles.json` z kopią `.bak`):
   ```powershell
   .\harness.ps1 probe qwen --url https://qwen.local --save-profile qwen
   ```
3. Zweryfikuj wykryty profil i zwaliduj całą konfigurację:
   ```powershell
   .\harness.ps1 check qwen
   .\harness.ps1 config validate
   ```
4. Jeśli coś wymaga ręcznej korekty (np. `stop_button_selector`, `stability_seconds`, `max_payload_chars`), ustaw to jednym poleceniem bez grzebania w JSON:
   ```powershell
   .\harness.ps1 config profile qwen stability_seconds 4.0
   .\harness.ps1 config profile qwen max_payload_chars 12000
   .\harness.ps1 config profile qwen prompt_style compact
   ```
5. Uruchom Single-Chat albo Dual-Chat na 2 kartach Qwena:
   ```powershell
   .\harness.ps1 dual C:\twoj\projekt --preset qwen-dual --pick-tabs
   ```

> [!TIP]
> **Alternatywa ręczna (konsola F12):** jeśli wolisz ręczną inspekcję zamiast `--probe`, otwórz DevTools (F12) na karcie czatu i wklej zawartość [`devtools_probe.js`](../devtools_probe.js) do konsoli — skrypt skopiuje do schowka proponowany JSON selektorów (wspiera Shadow DOM i `iframe`).

---

## 5. Gotowe szablony `.harness.json` dla różnych projektów

Pliki `.harness.json` oraz `CRITERIA.md` w katalogu projektu są **chronione przed edycją agenta** (`is_write_protected_path`). Możesz wygenerować komplet startowy (`.harness.json` + `CRITERIA.md` + `.vscode/tasks.json`) jednym poleceniem:
```powershell
.\harness.ps1 init C:\twoj\projekt
```

### Projekt C# / .NET z bramką `--auto-verify`
```json
{
  "profile": "deepseek",
  "lang": "csharp",
  "cmd_policy": "strict",
  "build_command": "dotnet build --nologo",
  "test_command": "dotnet test --nologo",
  "auto_verify": true,
  "max_steps": 20
}
```

### Projekt PowerShell + Python w trybie Dual-Chat (`--until-approved` + kryteria + `--auto-commit` na 2 kartach Qwena)
```json
{
  "dual": true,
  "dual_preset": "qwen-dual",
  "tab_mode": "pick",
  "allow_pwsh": true,
  "cmd_policy": "strict",
  "prompt_style": "compact",
  "max_payload_chars": 12000,
  "until_approved": true,
  "max_rounds": 0,
  "max_stagnation_rounds": 3,
  "auto_commit": true,
  "auto_commit_branch": "harness/work",
  "acceptance_criteria": [
    "Wszystkie testy PowerShell i Python kończą się exit_code 0",
    "Przypadki brzegowe (0, puste dane, wartości ujemne) są pokryte testem Sędziego"
  ],
  "test_command": "python -m unittest discover -v",
  "auto_verify": true
}
```

### Lokalne pliki instrukcji i założeń (`HARNESS.md`, `CRITERIA.md`)
- **`HARNESS.md`** (lub `.harness-instructions.md`) — stałe zasady projektu automatycznie wstrzykiwane do `SYSTEM_PROMPT`.
- **`CRITERIA.md`** (lub `.harness-criteria.md`) — checklista celów `AC-1..AC-N`, które Sędzia musi udowodnić testami przed `approved: true`.
Oba pliki są twardo **chronione przed modyfikacją przez agenta**.
