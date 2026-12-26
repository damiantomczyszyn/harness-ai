# Wtyczka VS Code dla `harness-ai` (`vscode-extension/`, v4.6.0)

Natywna, **lokalna i zero-zależnościowa wtyczka do Visual Studio Code** (`0` paczek `npm`, `0` `node_modules`) z **dwoma równoległymi silnikami do wyboru**:

1. **Standalone Native (0 Python, 0 `.venv`, 0 Playwright — 1 plik `.vsix`):**
   - Cały silnik agentowy (`native/cdp_client.js`, `native/sandbox.js`, `native/agent_runner.js`) jest spakowany w jednym pliku `harness-ai-vscode-4.6.0.vsix` (~50 KB).
   - Działa bezpośrednio wewnątrz VS Code Extension Host (czysty Node.js stdlib: `http`, `net`, `crypto`, `fs`, `child_process`), rozmawiając z lokalnym Edge przez WebSocket CDP (`127.0.0.1:9222`).
   - Nie wymaga instalacji Pythona, `.venv`, `pip`, `playwright` ani `git clone` — instalujesz jeden `.vsix` i pracujesz (Single-Chat, Dual-Chat, Approve, TURBO, Plan Mode, Diff + CodeLens, `--only-file`, `--auto-commit`, ręczny PowerShell w `strict`).
2. **Otwarty kod Python CLI (`minimal/`, `harness/`):**
   - Jeśli masz sklonowane repozytorium `harness-ai`, w panelu bocznym możesz w dowolnym momencie przełączyć silnik na **Python CLI** (`Minimal Qwen`, `Pełny Single-Chat` lub `Pełny Dual-Chat`) i korzystać z dodatkowych narzędzi (`@file`, `--lint-cmd`, własne komendy slash, Dashboard HTML SVG, `smoke_live.py`, backupy/checkpointy, pełny `--doctor`).

---

## Najważniejsze funkcje w VS Code

1. **Panel boczny w pasku Activity Bar (`Harness AI`):**
   - **Karta 1 — Stan środowiska:** status Edge CDP (`127.0.0.1:9222`), informacja o silniku (`Tryb: 1-plik .vsix` / `Python CLI: OK`), `.harness.json`, `CRITERIA.md`, status działającego agenta Native oraz przyciski `Odśwież`, `Edge CDP`, `Karty`, `Logi Native`.
   - **Karta 2 — Oddzielna kontrola zatwierdzania:** `Zatwierdzanie ręczne (Approve)` / `Tryb TURBO` / **`Podgląd Diff + akceptacja bloków`** / **`Tryb PLAN (tylko odczyt)`** + checkbox **`--only-file`** (tylko aktywny plik).
   - **Karta 3 — Model i tryb pracy:** 5 silników (2× Standalone Native + 3× Python CLI), profil (`qwen`, `deepseek`, `gemini`, `openwebui`, `webui`), polityka komend (`strict`/`default`/`readonly`), preset Dual-Chat, pętla `--until-approved`, `--auto-commit`, `--pick-tabs`.
   - **Karta 4 — Zadanie i przycisk `Stop`:** pole promptu, `+ Zaznaczenie / błędy`, `Uruchom`, `Stop` (natychmiastowe zatrzymanie agenta Native) oraz 1-klik `Podpowiedź tylko dla aktywnego pliku (Diff + bloki)`.
2. **Natywna recenzja blok po bloku:**
   - W trybie `Podgląd Diff + akceptacja bloków` dysk pozostaje nietknięty.
   - Nad każdym zmienionym blokiem pojawiają się klikalne przyciski CodeLens: **`✓ Zaakceptuj blok` | `✗ Odrzuć blok` | `⇄ Podgląd Diff` | `✓ Zaakceptuj cały plik`** oraz podświetlenie inline z podglądem diffu po najechaniu myszką.
3. **Menu kontekstowe prawym przyciskiem w edytorze (`PPM -> Harness AI`):**
   - Przekazuje ścieżkę pliku, zaznaczony kod oraz **błędy kompilatora/lintera z panelu Problems** (`vscode.languages.getDiagnostics`).
4. **Dwa osobne terminale (`Harness AI: Agent` i `Harness AI: Tools`)** dla silników Python CLI — `Dashboard` / `Doctor` nigdy nie przerywają aktywnego agenta.

---

## Instalacja (1 plik `.vsix`, 0 Pythona)

```powershell
code --install-extension .\harness-ai-vscode-4.6.0.vsix --force
# albo w VS Code: Extensions (Ctrl+Shift+X) -> ... -> Install from VSIX...
```
Po instalacji przeładuj okno VS Code (`Ctrl+Shift+P` → `Developer: Reload Window`). Po lewej stronie pojawi się ikona **`Harness AI`**.

> **Uwaga o profilach VS Code:** jeśli używasz własnego profilu VS Code (np. `Offline Local AI`), zainstaluj w tym profilu:
> `code --profile "Offline Local AI" --install-extension .\harness-ai-vscode-4.6.0.vsix --force`

### Budowanie `.vsix` z repozytorium (offline, bez `npm` / `vsce`)
```powershell
.\harness.ps1 install-vscode-ext               # zbuduj i zainstaluj
.\harness.ps1 install-vscode-ext --build-only  # tylko zbuduj vscode-extension/dist/harness-ai-vscode-4.6.0.vsix
.\harness.ps1 install-vscode-ext --uninstall   # odinstaluj
```

### Ustawienia w VS Code (`Ctrl+,` → wyszukaj `Harness AI`)
- `harnessAi.defaultEngine` — domyślny silnik (`native-single`, `native-dual`, `minimal`, `full-single`, `full-dual`),
- `harnessAi.approvalMode` — domyślny tryb zatwierdzania (`approve`, `turbo`, `copilot-review`, `plan`),
- `harnessAi.defaultProfile` — domyślny profil (`qwen`, `deepseek`, `gemini`, `openwebui`, `webui`),
- `harnessAi.qwenUrl` — opcjonalny URL instancji Qwen 3.8,
- `harnessAi.cmdPolicy` — polityka komend (`strict`: lista dozwolonych narzędzi, PowerShell zawsze pyta ręcznie),
- `harnessAi.cdpUrl` — wyłącznie lokalny port CDP (`http://127.0.0.1:9222`),
- `harnessAi.repoPath` — opcjonalna ścieżka do repozytorium Python (nie wymagana dla trybu Standalone Native).

---

## Techniczne podstawy działania i licencja
- **Licencja:** `MIT`.
- **0 paczek `npm`** (`dependencies: {}`, brak `node_modules`) — kod działa w pełni lokalnie wewnątrz procesu VS Code.
- **Tylko pętla zwrotna:** komunikacja HTTP/WebSocket CDP jest ograniczona wyłącznie do `127.0.0.1` / `localhost` (`assertLoopbackUrl`).
- **Polityka `strict` dla PowerShell:** każde polecenie PowerShell zawsze pokazuje modalne okno zgody (bez przycisku TURBO).
- Ścisłe Content Security Policy (`default-src 'none'`) z losowym `nonce` w Webview oraz cytowanie argumentów PowerShell (`quotePsArg`).
