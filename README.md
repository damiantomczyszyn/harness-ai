# harness-ai (`minimal-qwen`)

**Single-file Python coding agent harness for an open browser web-chat tab.**

[![Branch](https://img.shields.io/badge/branch-minimal--qwen-0969da)](https://github.com/damiantomczyszyn/harness-ai/tree/minimal-qwen)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages%20(EN%20%2F%20PL)-0969da)](https://damiantomczyszyn.github.io/harness-ai/)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-6e7781)](LICENSE)

`minimal-qwen` is the minimal, single-file edition of [`harness-ai`](https://github.com/damiantomczyszyn/harness-ai): one self-contained Python script (`qwen_harness.py`, ~795 LOC) with no VS Code extension, no database, and only one external dependency (`playwright`, lazily imported).

It attaches exclusively to an already-open Edge or Chrome tab over loopback CDP (`127.0.0.1:9222`) and executes an autonomous improvement loop inside the current project terminal:

```text
PROMPT -> INSPECT -> EDIT (diff + /undo backup) -> TEST -> READ LOGS -> FIX -> IMPROVE
```

---

## Repository Layout

| File | Description |
|---|---|
| `qwen_harness.py` | Self-contained runtime: workspace sandbox, CDP transport, Qwen/JSON parser, continuous loop |
| `config.json` | Domain (`chat.local`), DOM selectors, loopback CDP port, approval and loop defaults |
| `run.ps1` | PowerShell launcher using the harness `.venv` against the current working directory |
| `requirements.txt` | Single runtime dependency: `playwright>=1.50.0` (`Apache-2.0`) |
| `CODE_GUIDE.md` | Section-by-section walkthrough of `qwen_harness.py` |
| `tests/test_qwen_harness.py` | Unit tests plus optional live headless Edge CDP E2E test |
| `LICENSE` | MIT License |

---

## Installation

```powershell
git clone -b minimal-qwen --single-branch https://github.com/damiantomczyszyn/harness-ai.git C:\Tools\qwen-harness
cd C:\Tools\qwen-harness
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> [!NOTE]
> `playwright install` is not required — `qwen_harness.py` connects to your existing local Edge/Chrome browser over CDP (`127.0.0.1:9222`).

Inspect line count, external AST imports, and installed package licenses at any time:

```powershell
.\run.ps1 --audit
```

---

## Quickstart

### 1. Start an isolated Edge profile with loopback CDP and detect selectors

```powershell
& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$env:USERPROFILE\.qwen_harness\edge-profile" `
  "https://chat.local"
```

Open your chat thread in that browser window, then run once:

```powershell
# Detect DOM selectors (supports Shadow DOM / textarea / contenteditable) and save to config.json:
C:\Tools\qwen-harness\run.ps1 --probe --save-config

# Verify readiness without sending any message:
C:\Tools\qwen-harness\run.ps1 --check
```

### 2. Run from any project terminal in VS Code

```powershell
# Default: attach to open tab matching domain in config.json (approve mode):
C:\Tools\qwen-harness\run.ps1

# Pick an open tab interactively and enable continuous improvement rounds:
C:\Tools\qwen-harness\run.ps1 --pick-tab --loop --improve-rounds 3 --test-cmd "pytest -q"

# Target a specific thread URL:
C:\Tools\qwen-harness\run.ps1 --url "https://chat.local/chat/abc-123" --loop

# Attach to the currently active Edge tab in TURBO mode:
C:\Tools\qwen-harness\run.ps1 --active --turbo --loop
```

---

## Interactive Session & Slash Commands

- Type a prompt at `qwen>`, or type `MULTI` to paste multi-line input terminated by `END`.
- Press `Ctrl+C` during a step to pause, inject guidance, undo edits, or switch modes without exiting.

| Command | Action |
|---|---|
| `/approve` · `/turbo` | Switch between manual confirmation and automatic sandbox execution |
| `/loop [on\|off\|N]` | Toggle continuous refinement rounds or set maximum round count |
| `/test <cmd>` | Set the test command passed to the improvement prompt |
| `/undo` | Restore the latest edited file from backup |
| `/tabs` · `/audit` · `/status` · `/quit` | List open CDP tabs, inspect AST/licenses, show status, or disconnect |

---

## Sandbox Guarantees

- **Loopback CDP only:** `assert_loopback_cdp()` rejects any non-`127.0.0.1` / `localhost` endpoint.
- **Single-directory containment:** `safe_path()` blocks `..`, absolute paths, escaping symlinks, NTFS ADS (`:`), Windows reserved device names (`CON`, `NUL`, …), and sensitive files (`.env`, `*.key`, `secrets.json`), while `redact_secrets()` masks tokens before output is sent to the chat.
- **Strict PowerShell confirmation:** under `--strict`, every PowerShell command always prompts `[y/N]` even in `--turbo` mode, and rejects `-EncodedCommand`, `IEX`, `Invoke-WebRequest`, and `-ExecutionPolicy Bypass`.

See [CODE_GUIDE.md](CODE_GUIDE.md) for the complete function-by-function walkthrough.

---

## Testing

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## License

Released under the [MIT License](LICENSE).
