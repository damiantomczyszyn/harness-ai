# harness-ai

**Local, sandboxed coding agent harness for browser web-chat UIs.**

[![CI](https://github.com/damiantomczyszyn/harness-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/damiantomczyszyn/harness-ai/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages%20(EN%20%2F%20PL)-0969da)](https://damiantomczyszyn.github.io/harness-ai/)
[![Release](https://img.shields.io/badge/release-v4.6.0-2da44e)](https://github.com/damiantomczyszyn/harness-ai/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-6e7781)](LICENSE)

`harness-ai` connects any browser-based AI chat — including self-hosted **Qwen 3.8**, **Open WebUI (Docker)**, **DeepSeek**, and **Google Gemini** — to a strictly sandboxed local workspace in Visual Studio Code and the terminal.

All communication runs over local loopback **Chrome DevTools Protocol (`127.0.0.1:9222`)** against an already-open Edge or Chrome session. There are no external API calls, no telemetry, and only a single optional Python runtime dependency (`playwright`).

---

## Highlights

- **Zero-API Browser Transport:** Works with any web-chat UI (standard `<textarea>`, `contenteditable` / ProseMirror, Shadow DOM, `iframe`, reasoning `<details>` / `<think>` blocks, and `<tool_call>` formats) while never closing the user's browser window.
- **Strict Workspace Sandbox:** Confines every file read, write, and command to a single workspace directory (`safe_path`, symlink resolution checks, NTFS ADS and reserved device guards, `.env`/`*.key` blocking, token redaction, and `strict` / `default` / `readonly` command policies).
- **Terminal & Prompt Ergonomics:** Supports inline `@path/to/file` mentions, read-only `--plan` / `/plan` mode, deterministic post-edit `--lint-cmd` hooks, custom Markdown slash commands (`.harness/commands/*.md`, `.qwen/commands/`, `.claude/commands/`), and write-protected project memory (`HARNESS.md`, `QWEN.md`, `CLAUDE.md`, `CRITERIA.md`).
- **Dual-Chat Review Loop:** Orchestrates two browser tabs (or two browser windows) in parallel — a **Developer** chat implementing changes and an independent **Judge/Tester** chat writing and executing tests against acceptance criteria (`CRITERIA.md`) in an `--until-approved` loop with local Git milestone commits (`--auto-commit`).
- **Multi-Language Support:** Built-in project detection, BOM/CRLF preservation, syntax validation, and error-location parsing for **Python**, **C# / .NET**, **PowerShell**, and **HTML / CSS / JS / TS**.
- **Standalone VS Code Extension (`.vsix`):** Ships a self-contained ~50 KB extension (`0` npm dependencies, `0` Python required) with a native RFC 6455 loopback WebSocket CDP engine, per-hunk Diff + CodeLens review, and optional switching to the open-source Python CLI.

---

## Editions

| Edition | Runtime Requirements | Footprint | Typical Use |
|---|---|---|---|
| **Full Python CLI (`main`)** | Python 3.10+, `playwright` | Modular package (`harness/`) | Full CLI & terminal workflow (`@file`, `/plan`, `--lint-cmd`, Dual-Chat, checkpoints, HTML stats) |
| **Standalone VS Code Extension (`.vsix`)** | VS Code + Edge/Chrome | 1 file (~50 KB), `0` npm deps, `0` Python | Sidebar UI, per-hunk CodeLens review, Single & Dual-Chat directly inside VS Code |
| **Minimal 1-File Python ([`minimal-qwen`](https://github.com/damiantomczyszyn/harness-ai/tree/minimal-qwen))** | Python 3.10+, `playwright` | 1 script (`qwen_harness.py`, ~795 LOC) | Lightweight CLI attaching to an open Qwen/web-chat tab with continuous `--loop` |

---

## Installation

### Full Python CLI (`main`)

```powershell
git clone https://github.com/damiantomczyszyn/harness-ai.git
cd harness-ai
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> [!NOTE]
> `playwright install` is not required. `harness-ai` attaches to an existing local Microsoft Edge or Google Chrome installation over CDP (`127.0.0.1:9222`).

### Standalone VS Code Extension (`.vsix`, no Python required)

Download `harness-ai-vscode-4.6.0.vsix` from [Releases](https://github.com/damiantomczyszyn/harness-ai/releases/latest) and install:

```powershell
code --install-extension .\harness-ai-vscode-4.6.0.vsix --force
```

### Minimal Single-File Branch (`minimal-qwen`)

```powershell
git clone -b minimal-qwen --single-branch https://github.com/damiantomczyszyn/harness-ai.git C:\Tools\qwen-harness
cd C:\Tools\qwen-harness
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

---

## Quickstart

### 1. Check the local environment

```powershell
.\harness.ps1 doctor
.\harness.ps1 compliance
```

### 2. Launch an isolated Edge profile with loopback CDP and verify selectors

```powershell
.\harness.ps1 browser deepseek
# Sign in once inside the opened Edge window, then verify DOM selectors (sends 0 messages):
.\harness.ps1 check deepseek
```

> [!TIP]
> For a self-hosted WebUI (such as Qwen 3.8 or Open WebUI), auto-detect selectors once and store them in `profiles.json`:
> ```powershell
> .\harness.ps1 probe qwen --url https://qwen.local --save-profile qwen
> ```

### 3. Run an autonomous edit-and-test loop on a project

```powershell
# Single-Chat with pre-done test verification gate and post-edit lint hook:
.\harness.ps1 run C:\path\to\project --profile deepseek --test-cmd "pytest -q" --auto-verify --lint-cmd "python -m py_compile {file}"

# Dual-Chat (Developer + Judge/Tester) with acceptance criteria and local Git checkpoints:
.\harness.ps1 dual C:\path\to\project --preset deepseek-dual --until-approved --auto-commit --auto-commit-branch harness/work
```

Example session transcript:

```text
================ KROK 1/20 ================
[AGENT -> read_files] {"paths": ["calc.py", "test_calc.py"], "max_lines_per_file": 200}

================ KROK 2/20 [ctx ~2%] ================
[AGENT -> run_command] {"command": "python -m unittest discover -v", "timeout": 60}
[EXIT 1] (0.1s)  AssertionError: 6 != 8

================ KROK 3/20 [ctx ~3%] ================
[AGENT -> replace_in_file] {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}

================ KROK 4/20 [ctx ~3%] ================
[AGENT -> run_command] {"command": "python -m unittest discover -v", "timeout": 60}
[EXIT 0] (0.1s)  Ran 2 tests — OK

================ KROK 5/20 [ctx ~4%] ================
[AGENT -> done] {"summary": "Fixed power() in calc.py; all unit tests pass (exit_code=0)."}
```

---

## Terminal Workflow

In interactive mode, paste multi-line prompts terminated by `END`, or invoke slash commands directly:

| Feature | Syntax | Behavior |
|---|---|---|
| Inline file mentions | `@src/calc.py` | Validated via `safe_path()`, redacted, and attached directly to the prompt |
| Read-only Plan Mode | `--plan` / `/plan [on\|off]` | Explores codebase and produces a step-by-step plan while blocking file writes |
| Post-edit lint hook | `--lint-cmd "ruff check {file}"` | Runs automatically after every file edit and feeds errors back to the model |
| Custom commands | `.harness/commands/<name>.md` | Reusable prompt templates with `$ARGUMENTS` (also scans `.qwen/` & `.claude/`) |
| Context & review | `/add`, `/drop`, `/review`, `/commit` | Pin/unpin context files, review `git diff`, or create a local Git commit (`shell=False`) |
| Checkpoints & resume | `/checkpoint save`, `--resume` | Snapshot/restore workspace edits and carry a compact `/handoff` brief across threads |

---

## Architecture

```text
VS Code Sidebar / PowerShell CLI
  ├── Standalone Native Engine  (vscode-extension/native/*.js — Node.js stdlib, 0 npm, 0 Python)
  └── Open-Source Python Engine (web_agent_harness.py -> harness/* | minimal/qwen_mini_harness.py)
                │
                │  Loopback WebSocket CDP (127.0.0.1:9222 only)
                ▼
Isolated Edge / Chrome Profile (--user-data-dir=.web_agent_harness/browser-profile)
                │
                │  Standard browser HTTPS session
                ▼
Self-hosted Qwen 3.8  |  Open WebUI (Docker)  |  DeepSeek  |  Google Gemini
```

---

## Documentation

Full searchable documentation with EN / PL switcher, Command Builder, and Sandbox Simulator is published at **[https://damiantomczyszyn.github.io/harness-ai/](https://damiantomczyszyn.github.io/harness-ai/)**.

| Category | Document | Scope |
|---|---|---|
| **Reference** | [docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md) | CLI flags, subcommands, slash commands, JSON tool protocol, and Python API |
| **Reference** | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | 6-layer config cascade (`config.json`, `.harness.json`, `profiles.json`, `dual_presets.json`) |
| **Architecture** | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Package module map (`harness/*`, `vscode-extension/native/*`) and sandbox boundaries |
| **How-To Guide** | [docs/OPERATIONS.md](docs/OPERATIONS.md) | Day-to-day CLI cheatsheet, `/slash` commands, checkpoints, and troubleshooting |
| **Tutorial (PL)** | [docs/USER_MANUAL.md](docs/USER_MANUAL.md) | Complete step-by-step Polish manual (`v4.6`) |
| **Editions** | [vscode-extension/README.md](vscode-extension/README.md) | Standalone `.vsix` extension, CodeLens per-hunk Diff review, and VS Code settings |
| **Editions** | [minimal/README.md](minimal/README.md) | Single-file minimal harness (`approve` / `turbo`, 6 tools) |
| **Releases** | [CHANGELOG.md](CHANGELOG.md) · [docs/VERSIONS.md](docs/VERSIONS.md) | Keep-a-Changelog release history and Git milestone guide |

---

## Development & Testing

```powershell
# Python unit & integration tests (270 tests) + Node.js extension tests + syntax checks
.\harness.ps1 test

# End-to-end tests against real headless Microsoft Edge CDP (18 tests)
.\harness.ps1 test-cdp

# Build offline VS Code .vsix package (Python stdlib zipfile, 0 npm)
.\harness.ps1 install-vscode-ext --build-only
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines and pull request checks.

---

## License

`harness-ai` is distributed under the terms of the [MIT License](LICENSE).
