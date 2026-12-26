# Code Guide — `qwen_harness.py` (`minimal-qwen`)

[README](README.md) · **Code Guide** · [Main Repository (`main`)](https://github.com/damiantomczyszyn/harness-ai)

Ten dokument wyjaśnia **krok po kroku, blok po bloku**, jak zbudowany jest cały 1-plikowy `qwen_harness.py` — tak, aby można było w kilka minut przejrzeć każdą funkcję i samodzielnie go rozwijać.

---

## 1. Architektura ogólna i przepływ danych

Cały harness składa się z **5 wyraźnie rozdzielonych warstw** w jednym pliku, bez żadnych ukrytych modułów ani magii:

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ 1. CLI & Konfiguracja (load_config / build_arg_parser / main)           │
│    Wczytuje config.json + flagi (--domain, --url, --pick-tab, --loop)   │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │
          ┌─────────────────────┴─────────────────────┐
          ▼                                           ▼
┌───────────────────────────────┐     ┌───────────────────────────────────┐
│ 2. Transport CDP              │     │ 3. Twardy Sandbox                 │
│    QwenWebChatDriver          │     │    WorkspaceSandbox               │
│  • assert_loopback_cdp()      │     │  • safe_path() — jail 1 katalogu  │
│  • select_open_page()         │     │  • validate_command() — --strict  │
│  • probe_dom() / check_dom()  │     │  • redact_secrets() — maskowanie  │
│  • send_and_receive()         │     │  • _backup_before_write() + /undo │
│  • Shadow DOM + <pre> text    │     │  • 6 narzędzi + izolacja .venv    │
└───────────────┬───────────────┘     └─────────────────┬─────────────────┘
                │                                       │
                └──────────────────┬────────────────────┘
                                   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 4. Parser & Pętla ciągłego ulepszania kodu                              │
│  • extract_action()  — <pre> / <tool_call> / ```json``` / bez <think>   │
│  • run_single_round() — kroki 1..N + obsługa pauzy Ctrl+C               │
│  • run_task_with_continuous_loop() — rundy ulepszania + stagnacja       │
│  • handle_slash() — sterowanie w locie (/turbo, /loop, /undo, /test)    │
└─────────────────────────────────────────────────────────────────────────┘
```

Jedyny zewnętrzny import w całym pliku to `from playwright.sync_api import sync_playwright` — wykonywany **leniwie** dopiero wewnątrz metody `QwenWebChatDriver.connect()`. Cała reszta korzysta wyłącznie z biblioteki standardowej Pythona (`argparse`, `dataclasses`, `difflib`, `json`, `os`, `pathlib`, `re`, `shutil`, `subprocess`, `sys`, `time`, `urllib.parse`). Brak wywołań `eval()`, `exec()`, `pickle` oraz zero bezpośrednich żądań sieciowych poza lokalnym portem `127.0.0.1`.

---

## 2. Szczegółowe omówienie sekcji kodu

### Sekcja A — Stałe bezpieczeństwa i konfiguracja (`HarnessConfig`, `load_config`, `save_config`)
- **`IGNORED_DIRS`**: katalogi pomijane przez `list_files` i `search_text` (`.git`, `.venv`, `node_modules`, `bin`, `obj`…), żeby nie zaśmiecać okna kontekstu modelu.
- **`SENSITIVE_FILES` / `SENSITIVE_EXTS`**: pliki całkowicie zablokowane dla agenta (`.env`, `.env.*`, `secrets.json`, `credentials.json`, `*.key`, `*.pem`, `*.pfx`, `*.p12`, `*.kdbx`, ścieżki `.ssh` i `.aws`).
- **`SECRET_PATTERNS` + `redact_secrets()`**: zestaw wyrażeń regularnych maskujących klucze prywatne PEM, tokeny API (`sk-`, `ghp_`, `AIza`, `AKIA`), nagłówki `Bearer` oraz pary `password=/api_key=` na `[REDACTED:...]` zanim jakikolwiek wynik narzędzia opuści komputer do czatu AI.
- **`HarnessConfig`**: dataclass przechowująca ustawienia z `config.json` (domena `chat.local`, opcjonalny konkretny `url`, `cdp_url`, tryb `approve`/`turbo`, `strict`, `allow_pwsh`, parametry pętli `--loop`, limity znaków i mapę `selectors`).

### Sekcja B — Parser odpowiedzi modelu (`_try_parse_action`, `extract_action`)
Hostowane modele (zwłaszcza Qwen 3.8 z trybem *thinking*) potrafią odpowiadać na kilka sposobów: w bloku ```` ```json ````, w natywnym tagu `<tool_call>...</tool_call>`, z włączonym blokiem myśli `<think>...</think>` albo z drobnym błędem składni (przecinek przed `}`).
1. Najpierw sprawdzane są bloki kodu `<pre>` odczytane z DOM przez `textContent` (najbardziej wiarygodne, bo zachowują dokładne wcięcia i znaki specjalne jak `__name__`).
2. Następnie `THINK_RE` usuwa z tekstu bloki `<think>`/`<thought>`/`<reasoning>`, aby fałszywy JSON z wewnętrznych rozważań modelu nigdy nie wykonał się jako akcja.
3. Obsługiwane są oba formaty wywołania: `{"tool": "...", "args": {...}}` oraz natywny Qwen `{"name": "...", "arguments": {...}}` (nawet gdy `arguments` jest zagnieżdżonym stringiem JSON).
4. Zawsze sprawdzana jest biała lista `ALLOWED_TOOLS` (dokładnie 7 dozwolonych nazw: 6 narzędzi + `done`).

### Sekcja C — Twardy Sandbox (`WorkspaceSandbox`)
To najważniejsza warstwa ochronna. Agent **nie może** wyjść poza katalog `self.root` nawet jeśli model halucynuje albo dostanie wstrzyknięty prompt z kodu źródłowego.

- **`safe_path(rel_path)`**:
  1. Odrzuca puste ścieżki, bajt zerowy `\x00`, dwukropek `:` (blokuje ścieżki dyskowe `C:\...` oraz ukryte strumienie NTFS ADS `plik.txt:ukryty`), `~`, `/`, `\` i segment `..`.
  2. Na Windows blokuje nazwy urządzeń systemowych (`CON`, `NUL`, `AUX`, `COM1..9`, `LPT1..9`).
  3. Rozwiązuje kanoniczną ścieżkę przez `.resolve()` i sprawdza `candidate.is_relative_to(self.root)` — dzięki temu również **symlinki wskazujące poza projekt** są natychmiast blokowane.
  4. Na końcu sprawdza `is_sensitive_path()` — agent nie odczyta ani nie nadpisze `.env` czy `*.key`.

- **`validate_command(command)`**:
  Wywoływana **zawsze** przed wykonaniem `run_command` (zarówno w `approve`, jak i w `turbo`!).
  - Blokuje operatory łańcuchowania i przekierowań (`&`, `|`, `;`, `>`, `<`, `` ` ``, `$()`, `^`, nowe linie).
  - Blokuje `..`, zmienne środowiskowe (`%USERPROFILE%`, `$HOME`, `$env:PATH`), ścieżki absolutne spoza katalogu projektu oraz komendy zawieszające terminal (`runserver`, `dotnet watch`, `npm start`, `--watch`).
  - Blokuje niebezpieczne programy (`cmd`, `bash`, `curl`, `wget`, `reg`, `certutil`, `bitsadmin`, `mshta`, `rundll32`…).
  - W trybie **`--strict`** dopuszcza **wyłącznie białą listę narzędzi deweloperskich** (`python`, `pytest`, `dotnet`, `node`, `npm`, `npx`, lokalny `.venv\Scripts\python.exe`, `git` wyłącznie read-only: `status`/`diff`/`log`/`show`/`branch`, `dotnet` wyłącznie `build`/`test`/`run`/`restore`/`clean`, `pip` wyłącznie read-only `list`/`show`/`check`/`freeze`).
  - Dla PowerShell (`--allow-pwsh`): wymusza `-NoProfile -NonInteractive -File <lokalny_skrypt.ps1>` (zweryfikowany przez `safe_path`), blokuje niedozwolone flagi (`-EncodedCommand`, `IEX`, `Invoke-WebRequest`, `DownloadString`, `-ExecutionPolicy Bypass`), a w **`run_command()`** dla `--strict` **ZAWSZE wymusza ręczną zgodę `[y/N]` bez opcji przełączenia na TURBO** (`allow_turbo_upgrade=False`).

- **Izolacja środowiska Pythona (`_detect_project_python` i `run_command`)**:
  Harness uruchamia się z własnego `.venv` (np. `C:\Tools\qwen-harness\.venv`), ale w otwartym projekcie automatycznie szuka `<projekt>\.venv\Scripts\python.exe`. Jeśli istnieje — wstrzykuje go na początek `PATH` procesu testowego; jeśli nie istnieje — czyści `VIRTUAL_ENV`, żeby testy projektu **nigdy nie mieszały się ze środowiskiem harnessa**.

- **Kopie zapasowe i `/undo` (`_backup_before_write`, `undo_last`)**:
  Przed każdą modyfikacją lub utworzeniem pliku zapisywana jest kopia w `%USERPROFILE%\.qwen_harness\backups\` (poza repozytorium projektu) i trafia na stos `self.backup_stack`. Wpisanie `/undo` natychmiast przywraca poprzedni stan pliku (albo usuwa nowo utworzony plik).

- **6 narzędzi w `dispatch()`**:
  1. `list_files(path, max_depth)` — lista plików projektu bez katalogów technicznych i bez plików wrażliwych (limit 250 wpisów).
  2. `read_file(path, start_line, end_line)` — odczyt z numeracją linii (`   1 | ...`), redakcją sekretów i przycinaniem `truncate_output()`.
  3. `search_text(pattern, path)` — szybkie wyszukiwanie tekstu (bez regex DoS, pomija pliki > 1 MB i pliki wrażliwe).
  4. `replace_in_file(path, old_str, new_str)` — bezpieczna edycja punktowa: zachowuje oryginalne końce linii (`CRLF` / `LF`) oraz UTF-8 BOM, automatycznie zdejmuje przypadkowo skopiowane przez model numery linii (`  12 | `), odrzuca niejednoznaczne dopasowania (`> 1`), pokazuje `unified_diff` i pyta o zgodę w trybie `approve`.
  5. `write_file(path, content)` — utworzenie lub nadpisanie pliku (z diffem, zgodą i kopią `/undo`).
  6. `run_command(command, timeout)` — wykonanie zweryfikowanej komendy z zamkniętym `stdin` (`subprocess.DEVNULL`), limitem czasu oraz zwrotem `{ok, exit_code, duration_s, stdout, stderr}`.

### Sekcja D — Transport Playwright CDP (`select_open_page`, `QwenWebChatDriver`)
- **`assert_loopback_cdp()`**: twardo gwarantuje, że `connect_over_cdp()` połączy się wyłącznie z lokalnym portem `127.0.0.1` lub `localhost`.
- **`select_open_page()`**: wybiera **wyłącznie jedną z już otwartych kart HTTP/HTTPS** w Edge w ustalonej, przewidywalnej kolejności:
  1. `--tab N` — dokładny numer karty z listy `--list-tabs`.
  2. `--pick-tab` — interaktywne menu numerowane (opcjonalnie przefiltrowane do `--domain`).
  3. `--active` — sprawdza `document.hasFocus()` + `document.visibilityState === 'visible'` i bierze aktualnie otwartą/aktywną kartę.
  4. `--url` — szuka dokładnego adresu wątku → prefiksu ścieżki → hosta.
  5. `--domain` (np. `chat.local`) — dopasowuje host lub subdomenę (`*.chat.local`) i wybiera najbardziej aktywną kartę tej domeny; jeśli żadna nie pasuje, łagodnie przechodzi na aktualnie otwartą kartę.
- **`_DOM_HELPERS_JS`**: mały zestaw 3 funkcji JS wstrzykiwany do wywołań `page.evaluate()`:
  - `queryDeep(root, sel)` — rekurencyjnie przebija **Shadow DOM** (częsty w nowoczesnych WebUI Qwena / Lit / Web Components),
  - `getDocRoot(frameSel)` — opcjonalnie wchodzi do `iframe`,
  - `isVisible(el)` — ignoruje ukryte pola tekstowe i przyciski.
- **`_mark_seen()` + `send_and_receive()`**:
  1. Przed wysłaniem promptu oznacza wszystkie dotychczasowe bąbelki odpowiedzi atrybutem `data-harness-seen="1"` — dzięki temu **virtual scroll** w czatach webowych nie gubi licznika wiadomości.
  2. `_fill_and_submit()` obsługuje zarówno `<textarea>` (natywny setter React/Vue + zdarzenia `input`/`change`), jak i edytory `contenteditable` / ProseMirror (zdarzenie `ClipboardEvent('paste')` + fallback `InputEvent`), a potem wysyła sprawdzając po każdym kroku czy pole się wyczyściło (`Enter` → `Control+Enter` → kliknięcie przycisku Send) i zapamiętuje działającą metodę (`_preferred_submit`).
  3. Pętla odbioru klonuje ostatnią nieoznaczoną wiadomość, usuwa z klonu panel myślenia (`thinking_selector`), czyta bloki `<pre>` wyłącznie przez **`textContent`** (nigdy `innerText`, żeby przeglądarka nie zwijała spacji ani nie gubiła wcięć Pythona!), czeka dopóki widoczny jest przycisk Stop (`stop_button_selector`) ORAZ dopóki treść nie pozostanie stabilna przez `stability_seconds`.
- **`close()`**: wywołuje jedynie `self._pw.stop()` — **nigdy** nie zamyka okna Edge ani sesji zalogowania.

### Sekcja E — Pętla ciągłego ulepszania kodu i REPL (`run_single_round`, `run_task_with_continuous_loop`, `handle_slash`)
- **`run_single_round()`**: wykonuje do `max_steps` kroków narzędziowych (domyślnie 15). W pierwszym kroku wstrzykuje zwarty `build_system_prompt()` (system operacyjny, wykryty `.venv` projektu, opcjonalny `--test-cmd` i `--only-file`). W przypadku `KeyboardInterrupt` (`Ctrl+C`) nie zabija programu, tylko wchodzi w interaktywną **pauzę**, gdzie możesz wstrzyknąć podpowiedź tekstową, wpisać `/undo`, `/turbo`, `/approve` albo przerwać zadanie.
- **`run_task_with_continuous_loop()`**:
  - Bez `--loop`: wykonuje dokładnie 1 rundę dla Twojego promptu i wraca do znaku zachęty `qwen>`.
  - Z **`--loop`** (lub po wpisaniu `/loop 3`): po zakończeniu rundy 1 automatycznie uruchamia kolejne rundy przeglądowo-ulepszające (do `max_improve_rounds`), prosząc model o przegląd zmian, uruchomienie testów i poprawienie przypadków brzegowych. Pętla kończy się automatycznie, gdy model zwróci `"no_more_improvements": true` **lub** gdy runda ulepszania nie wprowadziła już żadnych zmian w plikach (bezpiecznik stagnacji `changed_any == False`).
- **`run.ps1`**: prosty skrypt rozruchowy w PowerShell, który rozwiązuje ścieżkę do własnego `.venv\Scripts\python.exe` względem swojego położenia (`$PSScriptRoot`), ale jako `--workspace` przekazuje **bieżący katalog roboczy terminala VS Code** (`(Get-Location).Path`) — dzięki czemu jednym poleceniem uruchamiasz ten sam harness w dowolnym otwartym projekcie.
