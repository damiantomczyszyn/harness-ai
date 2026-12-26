# Changelog

All notable changes to `harness-ai` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [4.6.0]

### Added
- **Terminal & Prompt Ergonomics (`harness/ux.py`):**
  - Inline `@path/to/file` prompt mentions (`expand_at_mentions`) validated through `safe_path()` with secret redaction, skipping emails/decorators and rejecting traversal or sensitive paths.
  - Read-only Plan Mode (`--plan`, `/plan [on|off]`) across both the Python CLI and the VS Code sidebar (Python CLI and Standalone Native engines).
  - Deterministic post-edit lint hook (`--lint-cmd`, `lint_command` in `.harness.json`, `/lint`) running sandbox-validated checks after each edit and feeding failures back to the model.
  - Reusable Markdown slash commands discovered from `.harness/commands/*.md`, `.qwen/commands/`, and `.claude/commands/` with `$ARGUMENTS` substitution, plus built-in `/add`, `/drop`, `/review`, `/commit`, `/memory`, and `/commands`.
  - Automatic loading and write-protection of `QWEN.md` and `CLAUDE.md` project memory files alongside `HARNESS.md` and `CRITERIA.md`.
- **Standard Python Packaging & Documentation:**
  - PEP 621 `pyproject.toml` with console entry point `harness-ai = "web_agent_harness:main"`.
  - Complete CLI, tool protocol, and Python API reference in `docs/CLI_REFERENCE.md`.
  - Minimalist two-column documentation portal (`site/`) with EN/PL toggle, Light/Dark theme, interactive CLI Command Builder, and Sandbox Policy Simulator.
  - Slim single-file `minimal-qwen` branch (`qwen_harness.py`, ~795 LOC) with live AST `--audit` and continuous `--loop`.

### Changed
- Improved test portability on clean CI clones (`tests/test_harness.py`, `tests/test_v120_to_v140.py`, `tests/test_v420_interactive_init_wizard_smoke.py`) by removing implicit dependency on untracked local `sandbox/` directories and normalizing Windows 8.3 short paths.

---

## [4.5.0]

### Added
- **Standalone Native JS Engine (`vscode-extension/native/`, 0 npm dependencies, 0 Python):**
  - `native/cdp_client.js`: RFC 6455 `LoopbackWebSocket` client over `net.Socket` restricted strictly to `127.0.0.1`/`localhost`, `CdpSession`, and `NativeWebChatDriver` supporting Shadow DOM piercing, `iframe`, `<details>`/`thinking` exclusion, `<pre>` `textContent`, React/Vue `<textarea>`, ProseMirror paste, and multi-tab Dual-Chat selection.
  - `native/sandbox.js`: Workspace jail (`safePath`), command policies (`strict`/`default`/`readonly`), manual PowerShell confirmation in `strict`, in-memory `copilot-review` proposals, and local Git auto-commit (`shell: false`, never invokes `git push`).
  - `native/agent_runner.js`: JSON and Qwen `<tool_call>` parser, `CRITERIA.md` loading, `runNativeSingleTask`, and `runNativeDualTask` (`--until-approved`).
- Single-file offline VS Code package (`harness-ai-vscode-4.5.0.vsix`) supporting both Standalone Native and Python CLI engines from one sidebar panel, with dedicated `Stop` control and `Harness AI (Native)` Output channel.

---

## [4.4.0]

### Added
- Decoupled **Approval Mode & Scope** card in VS Code sidebar (`Approve` / `TURBO` / `Preview Diff + Hunk Review`) separate from engine/model controls.
- Per-hunk diff review engine (`vscode-extension/review_engine.js`) with VS Code Diff view, inline hover previews, and clickable CodeLens actions (`✓ Accept hunk`, `✗ Reject hunk`, `⇄ Diff`, `✓ Accept file`).
- Separate `Harness AI: Agent` and `Harness AI: Tools` terminals so diagnostics never interrupt an active session.
- Single-file edit scoping (`--only-file`), dry-run proposal export (`--proposal-out`), and `--turbo` shortcut in full CLI.
- Strict PowerShell confirmation rule: under `--cmd-policy strict`, every PowerShell command always prompts manually `[y/N]` even when TURBO / `--auto-cmd` is active.
- Portable `.vscode/tasks.json`, `LICENSE` (MIT), `requirements.txt`, and `publish_github.ps1`.

---

## [4.3.0]

### Added
- Standalone single-file minimal edition (`minimal/qwen_mini_harness.py`, `minimal/run_mini.ps1`, `minimal/README.md`) with 6 core tools and explicit `--mode approve` / `--turbo` modes plus live `/turbo` and `/approve` switching.
- Native VS Code extension (`vscode-extension/`) with Activity Bar panel, status bar CDP indicator, editor context menu with Problems diagnostics integration (`vscode.languages.getDiagnostics`), zero `npm` dependencies, and offline Python stdlib `.vsix` packager (`build_vsix.py`).

---

## [4.2.0]

### Added
- Interactive `/rounds <0-20|until>`, `/criteria`, `/autocommit`, and `/compliance` slash commands.
- One-command project initialization (`.\harness.ps1 init <dir>`) generating `.harness.json`, `CRITERIA.md`, and `.vscode/tasks.json`.
- Machine-readable JSON dependency/license report (`--compliance-json`).
- Full `--until-approved`, `--criteria`, and `--auto-commit` support in `smoke_live.py` and step-by-step Polish manual (`docs/USER_MANUAL.md`).

### Fixed
- `.\harness.ps1 dual <project>` now respects global/project `config.json`, `.harness.json`, and `dual_preset` when explicit profile arguments are omitted.

---

## [4.1.0]

### Added
- Continuous Dual-Chat loop (`--until-approved` / `--max-rounds 0`) with stagnation fuse (`--max-stagnation-rounds`) and configurable cooldown (`--loop-cooldown`).
- Formal acceptance criteria (`--criteria`, `--criteria-file`, `CRITERIA.md`, `acceptance_criteria`) with strict Judge verification (`validate_criteria_verdict`) and Markdown report matrix.
- Local milestone Git auto-commits (`harness/git_auto.py`, `--auto-commit`, `--auto-commit-branch`) using `shell=False`, never pushing remotely, and excluding sensitive files.
- Local dependency, SPDX license, and AST import checker (`harness/compliance.py`, `.\harness.ps1 compliance`).

---

## [4.0.0]

### Changed
- Refactored monolithic `web_agent_harness.py` into focused modules (`harness/config.py`, `sandbox.py`, `driver.py`, `protocol.py`, `agent_loop.py`, `cli.py`) behind a 100% backwards-compatible facade.
- Introduced a typed, 6-layer configuration cascade (`default → profile → global config.json → project .harness.json → dual preset → CLI`) with `.\harness.ps1 config ...` subcommands and modular documentation in `docs/`.

---

## [3.0.0 – 3.3.0]

### Added
- **3.3.0:** Multi-stage fuzzy search-replace (`harness/edit_engine.py`), `replace_lines`, SHA-256 stale-file guard, `ContextWindowMonitor` + `/handoff`, `StuckDetector` (repeat, ping-pong, error-storm), `SessionRegistry` (`--sessions`, `--resume`), pre-`done` `--auto-verify` test gate, and named `/checkpoint` snapshots.
- **3.2.0:** Interactive configuration wizard (`harness/wizard.py`), offline HTML dashboard with inline SVG charts and role filters (`DEV`/`JUDGE`/`SINGLE`), and dual-window Edge CDP E2E tests.
- **3.1.0:** `dual_presets.json`, `--list-tabs`, `--pick-tabs`, `--tab-mode {auto,new,pick,existing}`, explicit `--dev-tab`/`--judge-tab`, and second-window `--judge-cdp`.
- **3.0.0:** Dual-Chat orchestration (`harness/dual.py`) with Developer + Judge/Tester on shared CDP browser (`exclude_pages`), Judge test-only write guard (`is_judge_test_path`), PowerShell + Python hybrid smoke scenario (`ps-py-dual`), and `--dual-report`.

---

## [2.0.0 – 2.2.1]

### Added
- **2.2.x:** Auto-loaded project instructions (`HARNESS.md`), `--context-file` / `/context`, `/patch` unified diff export, `s/turn` & `turns/task` stats metrics, `.\harness.ps1 compare`, and real Edge CDP E2E test for PowerShell (`ps-bugfix`).
- **2.1.0:** Clean navigation error cleanup (`chrome-error://`), stricter `--probe --url` isolation, and improved `devtools_probe.js` button heuristics.
- **2.0.x:** Qwen `<tool_call>` and `{"name","arguments"}` parser, `<think>` stripping, atomic DOM `thinking_selector` exclusion, Shadow DOM piercing, ProseMirror/TipTap paste fallback, SPA hydration waits, and universal `webui` profile.

---

## [1.0.0 – 1.9.1]

### Added
- **1.8 – 1.9:** Batch `read_files`, `.harness.json` `test_command`/`build_command`, `/verify`, NTFS ADS blocking, strict policy tightening, prefix-aware CDP tab selection, and real Edge CDP E2E tests for C# and HTML/JS.
- **1.5 – 1.7:** `harness.ps1` PowerShell wrapper, `--launch-browser` (`harness/browser_launcher.py`), `--prompt-style compact`, `smoke_live --compare`, and interactive `/diff`, `/tabs`, `/doctor`, `/export`.
- **1.0 – 1.4:** Transient web-chat error retry, offline mock web-chat server + real headless Edge CDP E2E test suite (`tests/test_real_cdp_e2e.py`), `repo_map`, `read_file(around_line)`, `--doctor`, error-location extraction, `--dry-run`, token/duration budgets, and `csharp-bugfix` scenario.

---

## [0.2.0 – 0.9.0]

### Added
- Initial architecture: `WorkspaceSandbox` (`safe_path`, `validate_command`, Windows Job Object, `.venv` isolation), Playwright CDP driver (`data-harness-seen`, `<textarea>` + `contenteditable`, `<pre>` `text_content()`), `profiles.json`, `devtools_probe.js`, `harness/payload.py`, `harness/security.py` (secret redaction, `BackupManager`, `AuditLogger`), `harness/languages.py` (Python/C#/PowerShell/Web + syntax checks), `harness/stats.py`, `harness/management.py`, `multi_replace_in_file`, `outline_file`, `delete_file`, and `get_diff`.
