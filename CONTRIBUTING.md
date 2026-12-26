# Contributing to `harness-ai`

Contributions, bug reports, WebUI selector profiles, and documentation improvements are welcome.

## Design Principles

1. **Minimal Dependencies & Loopback-Only Transport:** Keep the Python core dependent solely on the Python standard library + `playwright`, and keep `vscode-extension/` at **0 `npm` dependencies** (Node.js stdlib only). All browser transport stays strictly on `127.0.0.1` / `localhost`.
2. **Sandbox First:** Every file or command tool must pass through `safe_path` / `safePath` and `validate_command` / `validateCommand`, accompanied by negative unit tests verifying invalid paths and commands are rejected.
3. **Engine Parity:** Command policies and core workflows should stay aligned between the Standalone Native VS Code engine (`vscode-extension/native/`) and the open-source Python CLI (`harness/`, `minimal/`).

## Local Development Setup

```powershell
git clone https://github.com/damiantomczyszyn/harness-ai.git
cd harness-ai
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Verification Suite

Run all checks locally before opening a pull request:

```powershell
# 1. Python syntax (-W error), unit & integration tests, and VS Code Node.js tests
.\harness.ps1 test

# 2. Real headless Microsoft Edge CDP end-to-end tests
.\harness.ps1 test-cdp

# 3. License and AST import check
.\harness.ps1 compliance

# 4. Offline VSIX packaging check (0 npm)
.\harness.ps1 install-vscode-ext --build-only
```

## Pull Request Guidelines

- Target the `main` branch with focused, well-tested commits.
- Follow existing typing (`from __future__ import annotations`), docstrings, and zero-external-dependency conventions.
- Update the relevant documentation under `docs/` and `site/` whenever adding or changing CLI flags, slash commands, or VS Code settings.
