# CLI, Protocol & API Reference (`v4.6`)

[README](../README.md) · **CLI Reference** · [Configuration](CONFIGURATION.md) · [Operations](OPERATIONS.md) · [Architecture](ARCHITECTURE.md) · [User Manual (PL)](USER_MANUAL.md) · [Versions](VERSIONS.md)

Complete technical reference for the `harness-ai` command-line interface, interactive slash commands, JSON agent tool protocol, and public Python API.

---

## 1. Entry Points

```powershell
# PowerShell wrapper (automatically selects local .venv\Scripts\python.exe)
.\harness.ps1 <subcommand> [arguments...]

# Direct Python invocation (cross-platform)
python web_agent_harness.py [workspace] [flags...]

# Editable package install entry point (defined in pyproject.toml)
harness-ai [workspace] [flags...]
```

---

## 2. Launcher Subcommands (`harness.ps1`)

| Subcommand | Equivalent Python invocation | Purpose |
|---|---|---|
| `doctor [dir]` | `--doctor` | Inspect Python, Playwright, language toolchains, Edge/Chrome, CDP, and profiles |
| `compliance [--json]` | `--compliance-audit` / `--compliance-json` | AST external import scan and SPDX license listing for installed packages |
| `init <dir> [--force]` | `--init-project-config --init-criteria --init-vscode` | Generate `.harness.json`, `CRITERIA.md`, and `.vscode/tasks.json` |
| `browser [profile]` | `--launch-browser` | Start isolated Edge/Chrome profile with loopback CDP (`127.0.0.1:9222`) |
| `tabs` | `--list-tabs` | Print numbered list of open CDP browser tabs |
| `check <profile>` | `--check` | Verify DOM selectors against an open tab without sending messages |
| `probe <profile> --url <url>` | `--probe --save-profile <name>` | Auto-detect DOM selectors (including Shadow DOM / `iframe`) and save to `profiles.json` |
| `run <dir> [flags]` | `<dir> [flags]` | Start Single-Chat interactive or one-shot (`--task`) session |
| `dual <dir> [flags]` | `<dir> --dual [flags]` | Start Dual-Chat (Developer + Judge/Tester) session |
| `mini <dir> [flags]` | `minimal/qwen_mini_harness.py` | Run the standalone 1-file minimal harness (`--mode approve` / `--turbo`) |
| `wizard [dir]` | `--wizard` | Interactive 5-step configuration builder |
| `config <action>` | `--config-*` | Manage layered settings (`show`, `keys`, `set`, `get`, `unset`, `reset`, `validate`, `profile`, `preset`) |
| `presets` | `--list-presets` | List Dual-Chat presets from `dual_presets.json` |
| `sessions [dir]` | `--sessions` | List saved session checkpoints available for `--resume` |
| `stats` | `--stats` | Display aggregated run metrics from `stats.jsonl` |
| `dashboard [out.html]` | `--stats-html` | Generate offline HTML dashboard with inline SVG charts |
| `export-log [out.md]` | `--export-log --export-out` | Export latest session log to sanitized Markdown |
| `smoke <scenario> [profile]` | `smoke_live.py` | Run isolated end-to-end smoke scenario (`bugfix`, `csharp-bugfix`, `ps-bugfix`, `web-bugfix`) |
| `smoke-dual <scenario>` | `smoke_live.py --dual` | Run isolated Dual-Chat end-to-end scenario (`ps-py-dual`) |
| `compare <p1,p2> [scenario]` | `smoke_live.py --compare` | Benchmark multiple profiles on the same scenario |
| `install-vscode-ext` | `vscode-extension/install.ps1` | Build offline `.vsix` (0 npm) and install into VS Code (`--build-only`, `--uninstall`) |
| `test` / `test-cdp` | `unittest discover` | Run unit tests (`test`) or real headless Edge CDP E2E tests (`test-cdp`) |

---

## 3. Core CLI Flags (`web_agent_harness.py`)

### Connection, Profiles & Selectors

| Flag | Default | Description |
|---|---|---|
| `--profile NAME` | `deepseek` | Profile key from `profiles.json` (`deepseek`, `gemini`, `openwebui`, `qwen`, `webui`) |
| `--profiles-file PATH` | `profiles.json` | Custom profiles JSON path |
| `--cdp URL` | `http://127.0.0.1:9222` | Local loopback CDP endpoint (`127.0.0.1` / `localhost` only) |
| `--url URL` | *(from profile)* | Override target chat URL |
| `--launch-browser` | `false` | Launch Edge/Chrome automatically if CDP port is offline |
| `--tab-mode MODE` | `auto` | Tab selection strategy: `auto`, `new`, `pick`, `existing` |
| `--tab N` / `--dev-tab N` / `--judge-tab N` | `None` | Pin to specific 1-based tab index from `--list-tabs` |
| `--pick-tabs` | `false` | Interactively select open CDP tabs |
| `--new-thread` | `false` | Ignore stored project thread URL and start a fresh chat tab |
| `--input-sel`, `--msg-sel`, `--send-sel`, `--stop-sel`, `--code-sel`, `--thinking-sel`, `--frame-sel` | *(from profile)* | Override individual CSS selectors from CLI |

### Sandbox, Approval & Execution Policies

| Flag | Default | Description |
|---|---|---|
| `--cmd-policy POLICY` | `default` | Command policy: `default` (blocklist), `strict` (dev allowlist + manual PowerShell), `readonly` |
| `--allow-pwsh` / `--no-pwsh` | `false` (`true` in `--dual`) | Enable/disable controlled PowerShell (`-NoProfile -NonInteractive -File <script.ps1>`) |
| `--approve-writes` | `false` | Prompt `[y/N]` before every file edit |
| `--auto-cmd` / `--turbo` | `false` | Auto-approve safe sandbox commands (PowerShell in `strict` still prompts manually) |
| `--only-file PATH` | `""` | Restrict all file modifications to a single workspace-relative path |
| `--dry-run` | `false` | Simulate writes with diffs and syntax checks without modifying disk |
| `--proposal-out PATH` | `""` | Write simulated edits as JSON proposals for external diff review |
| `--read-only` | `false` | Disallow all file modifications and mutating commands |
| `--python PATH` | *(auto `.venv`)* | Explicit Python interpreter for project test commands |

### Terminal UX, Hooks & Budgets

| Flag | Default | Description |
|---|---|---|
| `--plan` | `false` | Start in read-only Plan Mode (analysis and step-by-step plan without edits) |
| `--lint-cmd CMD` | `""` | Post-edit verification command run after each file edit (supports `{file}` placeholder) |
| `--test-cmd CMD` | *(auto)* | Default project test command for `--auto-verify` and `/verify` |
| `--auto-verify` | `false` | Automatically run `--test-cmd` before accepting `done` |
| `--context-file PATH` | `[]` | Pin up to 5 workspace files to the system prompt (repeatable) |
| `--prompt-style STYLE` | `standard` | `standard` or `compact` (~45% fewer tokens for smaller context windows) |
| `--max-steps N` | `20` | Maximum tool turns per task |
| `--max-output-chars N` | `8000` | Character limit per tool output (preserving head and stack-trace tail) |
| `--max-payload-chars N` | `18000` | Maximum prompt size per turn |
| `--max-tokens N` / `--max-duration-s S` | `0` (unlimited) | Optional token and wall-clock task budgets |
| `--min-delay S` / `--jitter S` | `0.0` / `0.0` | Minimum pacing delay and random jitter between turns |
| `--task TEXT` / `--task-file PATH` | `""` | Run one-shot non-interactive task and exit |
| `--resume [SESSION_ID]` | `None` | Resume a saved session with an automatically generated handoff brief |

### Dual-Chat, Acceptance Criteria & Git Auto-Commit

| Flag | Default | Description |
|---|---|---|
| `--dual` | `false` | Enable Dual-Chat mode (Developer + Judge/Tester) |
| `--dual-preset NAME` | `""` | Preset from `dual_presets.json` (`deepseek-dual`, `qwen-dual`, `deepseek-gemini`, `openwebui-dual`, etc.) |
| `--judge-profile NAME` / `--judge-cdp URL` / `--judge-python PATH` | *(from DEV)* | Independent profile, second browser window, or second Python environment for Judge |
| `--max-rounds N` | `3` | Maximum Developer ↔ Judge rounds (`0` = unlimited) |
| `--until-approved` | `false` | Loop until Judge approves all criteria with zero remaining improvements |
| `--max-stagnation-rounds N` | `3` | Pause when identical Judge issues repeat for `N` consecutive rounds |
| `--criteria TEXT` / `--criteria-file PATH` | `CRITERIA.md` | Explicit acceptance criteria (`AC-1..AC-N`) verified by Judge |
| `--auto-commit` / `--auto-commit-branch NAME` | `false` / `""` | Create local milestone Git commits (`shell=False`, never runs `git push`, skips sensitive files) |
| `--dual-report PATH` | `""` | Save Markdown report with round summaries, criteria matrix, and commit table |

---

## 4. Interactive Slash Commands

Entered directly at the interactive prompt (no `END` line needed):

| Command | Description |
|---|---|
| `/help` | Show available slash commands |
| `/status` | Display active profile, tab URL(s), policy, context usage, criteria count, and modified files |
| `/plan [on\|off]` | Toggle read-only Plan Mode and restore previous command policy on exit |
| `/add <path>` · `/drop <path>` | Pin or remove workspace files from persistent prompt context |
| `/lint [cmd\|off]` | Set, inspect, or disable the post-edit lint hook |
| `/review [path]` | Trigger a structured review of the current `git diff` |
| `/commit [message]` | Create a local Git commit for workspace changes (`shell=False`, skips sensitive files) |
| `/memory` | Show loaded project memory files (`HARNESS.md`, `QWEN.md`, `CLAUDE.md`, `CRITERIA.md`) |
| `/commands` | List custom Markdown commands discovered in `.harness/commands/`, `.qwen/commands/`, `.claude/commands/` |
| `/diff [path]` · `/patch [out.patch]` | Display diff or export a secret-redacted unified diff file |
| `/verify [cmd]` | Run the configured project test command |
| `/checkpoint save [name] \| list \| restore <name>` | Save or restore named workspace checkpoints |
| `/undo` · `/undo-all` · `/backups` | Revert the latest or all edits from the current session |
| `/handoff [out.md]` | Generate a compact state summary for continuing on a fresh chat thread |
| `/rounds <0-20\|until>` | Change Dual-Chat round limit on the fly |
| `/criteria [list\|add <text>\|clear\|save]` | Inspect, modify, or persist acceptance criteria |
| `/autocommit [status\|on [branch]\|off]` | Inspect commit log or toggle Git auto-commit |
| `/delay <sec> [jitter]` · `/payload <n>` · `/output <n>` · `/policy <p>` · `/prompt-style <s>` · `/dry-run <on\|off>` | Adjust runtime parameters live |
| `/tabs` · `/doctor` · `/stats` · `/config` · `/compliance` · `/export [out.md]` | Diagnostics and reporting without leaving the session |
| `/reset-context` · `/exit` | Re-send full system prompt on next turn / disconnect cleanly without closing the browser |

---

## 5. Agent JSON Tool Protocol

Each assistant turn returns a single JSON object (inside a ```` ```json ```` fenced block or Qwen `<tool_call>...</tool_call>` tag):

```json
{"tool": "<tool_name>", "args": { ... }}
```

Native tool-calling aliases `{"name": "<tool_name>", "arguments": { ... }}` are normalized automatically against `KNOWN_TOOL_NAMES`.

| Tool | Required / Key Arguments | Notes |
|---|---|---|
| `list_files` | `path="."`, `max_depth=3`, `file_glob=""` | Skips ignored build/venv dirs and sensitive files |
| `repo_map` | `max_files=40`, `max_symbols_per_file=8` | Compact structural overview in one turn |
| `outline_file` | `path` | Classes, functions, methods, and sections with line numbers |
| `read_file` | `path`, `start_line=1`, `end_line=250`, `around_line=None` | Line-numbered output with secret redaction |
| `read_files` | `paths=[...]`, `max_lines_per_file=150` | Batch read up to 6 files in a single turn |
| `search_text` | `pattern`, `path="."`, `ignore_case=False`, `context_lines=0` | Substring search across workspace text files |
| `replace_in_file` | `path`, `old_str`, `new_str` | Multi-stage fuzzy match (`exact` → line-number strip → `rstrip` → indent flexible) + SHA-256 stale-file guard |
| `multi_replace_in_file` | `path`, `edits=[{"old_str": ..., "new_str": ...}]` | Atomic multi-edit in one turn |
| `replace_lines` | `path`, `start_line`, `end_line`, `new_str`, `expected_first_line=""` | Deterministic 1-based line range replacement |
| `write_file` | `path`, `content` | Create or overwrite file with backup & syntax validation |
| `delete_file` | `path` | Delete file with automatic backup for `/undo` |
| `get_diff` | `path=""` | Unified diff from Git or session backups |
| `run_command` | `command`, `timeout=120` | Always checked by `validate_command()`; returns `exit_code`, `stdout`, `stderr`, `error_locations` |
| `done` | `summary` | Ends Developer loop (gated by `--auto-verify` if enabled) |
| `verdict` | `approved`, `score`, `summary`, `issues`, `remaining_improvements`, `criteria_results`, `tests_written`, `tests_passed` | Ends Judge/Tester round in Dual-Chat |

---

## 6. Python API Overview

All core components can be imported directly from `harness.*` (or via the backwards-compatible facade `web_agent_harness`):

```python
from pathlib import Path
from harness.config import load_profiles, config_from_profile, resolve_effective_settings
from harness.sandbox import WorkspaceSandbox
from harness.ux import expand_at_mentions, discover_custom_commands

profiles = load_profiles(Path("profiles.json"))
cfg = config_from_profile("qwen", profiles, overrides={"url": "https://qwen.local"})

sandbox = WorkspaceSandbox(
    root=Path("."),
    cmd_policy="strict",
    allow_pwsh=True,
)
result = sandbox.dispatch("list_files", {"path": ".", "max_depth": 2})

expanded_prompt, attached_files = expand_at_mentions(
    "Review @src/calc.py and add edge-case tests",
    sandbox,
)
```

---

## 7. Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success (`done`, `approved`, diagnostics/checks passed) |
| `1` | Runtime error, failed check/test, rejected/stagnated task, or invalid arguments |
| `2` | Launcher/environment setup failure (e.g. missing Python interpreter) |
