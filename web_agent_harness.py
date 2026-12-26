#!/usr/bin/env python3
"""Web-Chat Agentic Harness (v4.0) — czytelny punkt wejścia i publiczna fasada API.

Cała logika została rozdzielona na przejrzyste moduły tematyczne w pakiecie ``harness/``:
  - ``harness.config``        — stałe, profile (profiles.json), warstwowa konfiguracja globalna i projektowa
  - ``harness.sandbox``       — twardy sandbox katalogu projektu (`WorkspaceSandbox`) i narzędzia plikowe/komend
  - ``harness.edit_engine``   — elastyczne search-replace, `replace_lines` i strażnik `stale_file` (SHA-256)
  - ``harness.driver``        — transport Playwright CDP (`WebChatDriver`), dobór kart i diagnostyka DOM
  - ``harness.protocol``      — parser akcji JSON/`<tool_call>`, prompty, `read_task`, `RunLogger`, `ThreadStore`
  - ``harness.agent_loop``    — główna pętla `run_agent_task` (budżety, kontekst, `StuckDetector`, `--auto-verify`)
  - ``harness.dual``          — tryb Dual-Chat (Developer + niezależny Sędzia/Tester na 2 kartach lub 2 oknach)
  - ``harness.context_guard`` — `ContextWindowMonitor`, `StuckDetector`, `SessionRegistry`, walidacja URL
  - ``harness.security``      — redakcja sekretów, polityki komend, `BackupManager` + checkpointy, `AuditLogger`
  - ``harness.wizard``        — interaktywny kreator konfiguracji (`--wizard`)
  - ``harness.cli``           — parser CLI oraz uruchamianie komend i sesji (`main`)

Ten plik zachowuje w 100% wsteczną zgodność zarówno dla wywołań z terminala
(`python web_agent_harness.py ...`), jak i dla importów (`import web_agent_harness as h`).
"""

from __future__ import annotations

import subprocess
import sys

from harness import __version__
from harness.agent_loop import run_agent_task
from harness.browser_launcher import launch_cdp_browser, list_cdp_tabs, profile_dir_for_cdp
from harness.cli import (
    _apply_project_config,
    _dual_helpers,
    _flag_given,
    _handle_config_commands,
    _handle_management_commands,
    _run_diagnostic,
    _run_dual_session,
    build_arg_parser,
    main,
)
from harness.config import (
    ALLOWED_CONFIG_KEYS,
    CLI_OVERRIDE_FIELDS,
    CONFIG_SCHEMA,
    DEFAULT_CDP_URL,
    DEFAULT_CMD_TIMEOUT,
    DEFAULT_PROBE_FILE,
    DEFAULT_PROFILE,
    DEFAULT_PROFILES,
    DEFAULT_PROFILES_FILE,
    DEFAULT_STATE_DIR,
    HARNESS_DIR,
    IGNORED_DIRS,
    IS_WINDOWS,
    MAX_CMD_TIMEOUT,
    MAX_COMMAND_LENGTH,
    MAX_FILE_BYTES,
    MAX_LIST_ITEMS,
    MAX_OUTPUT_CHARS,
    MAX_PAYLOAD_CHARS,
    MAX_PROTOCOL_ERRORS,
    MAX_SEARCH_HITS,
    MAX_WRITE_BYTES,
    SEEN_ATTR,
    WebChatConfig,
    cli_overrides,
    config_from_profile,
    global_config_store,
    load_profiles,
    project_config_store,
    resolve_effective_settings,
    save_dual_preset,
    set_profile_field,
    validate_all_configs,
)
from harness.compliance import format_compliance_report, run_compliance_audit
from harness.context_guard import ContextWindowMonitor, SessionRegistry, StuckDetector, validate_target_url
from harness.driver import (
    WebChatDriver,
    _norm_url,
    append_not_seen,
    format_dom_check,
    format_probe_summary,
    select_page,
    split_selector_list,
)
from harness.dual import (
    DEFAULT_DUAL_PRESETS_FILE,
    AcceptanceCriterion,
    DualRunResult,
    format_criteria_checklist,
    format_dual_presets,
    load_acceptance_criteria,
    load_dual_presets,
    make_judge_write_guard,
    parse_criteria_text,
    run_dual_task,
    validate_criteria_verdict,
)
from harness.git_auto import CommitRecord, GitAutoCommitter
from harness.management import init_criteria_file, init_project_config
from harness.edit_engine import replace_line_range, sha256_short, smart_replace
from harness.payload import TurnPacer, detect_transient_chat_error, truncate_output
from harness.protocol import (
    COMPACT_SYSTEM_PROMPT,
    KNOWN_TOOL_NAMES,
    PROTOCOL_REMINDER,
    SYSTEM_PROMPT,
    RunLogger,
    ThreadStore,
    _drain_stdin,
    _pause_for_hint,
    _strip_think_tags,
    build_system_prompt,
    extract_action,
    extract_actions,
    format_tool_result,
    normalize_action,
    read_task,
)
from harness.sandbox import (
    WorkspaceSandbox,
    _WinJob,
    _is_within,
    _kill_process_tree,
    _looks_text,
    _read_text_preserve,
    _write_text_preserve,
    build_subprocess_env,
    detect_project_python,
    detect_workspace_tools,
)
from harness.security import AuditLogger, BackupManager
from harness.stats import StatsStore, TaskMetrics
from harness.wizard import run_config_wizard

__all__ = [
    "__version__",
    "subprocess",
    "WebChatConfig",
    "WebChatDriver",
    "WorkspaceSandbox",
    "RunLogger",
    "ThreadStore",
    "TurnPacer",
    "AuditLogger",
    "BackupManager",
    "StatsStore",
    "TaskMetrics",
    "ContextWindowMonitor",
    "StuckDetector",
    "SessionRegistry",
    "DualRunResult",
    "AcceptanceCriterion",
    "CommitRecord",
    "GitAutoCommitter",
    "DEFAULT_PROFILES",
    "DEFAULT_PROFILES_FILE",
    "DEFAULT_PROBE_FILE",
    "DEFAULT_STATE_DIR",
    "DEFAULT_CDP_URL",
    "DEFAULT_PROFILE",
    "DEFAULT_DUAL_PRESETS_FILE",
    "CONFIG_SCHEMA",
    "ALLOWED_CONFIG_KEYS",
    "IGNORED_DIRS",
    "IS_WINDOWS",
    "SEEN_ATTR",
    "KNOWN_TOOL_NAMES",
    "SYSTEM_PROMPT",
    "COMPACT_SYSTEM_PROMPT",
    "PROTOCOL_REMINDER",
    "load_profiles",
    "config_from_profile",
    "cli_overrides",
    "load_dual_presets",
    "format_dual_presets",
    "parse_criteria_text",
    "load_acceptance_criteria",
    "format_criteria_checklist",
    "validate_criteria_verdict",
    "run_compliance_audit",
    "format_compliance_report",
    "init_project_config",
    "init_criteria_file",
    "global_config_store",
    "project_config_store",
    "resolve_effective_settings",
    "set_profile_field",
    "save_dual_preset",
    "validate_all_configs",
    "validate_target_url",
    "smart_replace",
    "replace_line_range",
    "sha256_short",
    "detect_project_python",
    "build_subprocess_env",
    "detect_workspace_tools",
    "select_page",
    "append_not_seen",
    "split_selector_list",
    "format_dom_check",
    "format_probe_summary",
    "extract_action",
    "extract_actions",
    "normalize_action",
    "build_system_prompt",
    "format_tool_result",
    "truncate_output",
    "read_task",
    "run_agent_task",
    "run_dual_task",
    "run_config_wizard",
    "launch_cdp_browser",
    "list_cdp_tabs",
    "profile_dir_for_cdp",
    "build_arg_parser",
    "main",
]

if __name__ == "__main__":
    sys.exit(main())
