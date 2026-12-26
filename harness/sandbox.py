"""Twardy sandbox katalogu projektu (jail do jednego workspace) i narzędzia agenta.

Odpowiedzialność modułu:
- Walidacja ścieżek (`safe_path`: blokada `..`, ścieżek absolutnych, symlinków spoza root,
  strumieni NTFS ADS oraz nazw zastrzeżonych Windows).
- Walidacja komend (`validate_command`: blokada operatorów powłoki, `cd`, zmiennych środowiskowych,
  komend zawieszających terminal, polityki `default`/`strict`/`readonly` + kontrolowany `--allow-pwsh`).
- Izolacja środowiska Python (`build_subprocess_env` + `PYTHONDONTWRITEBYTECODE=1`) oraz
  bezpieczne zabijanie drzewa procesów (Windows Job Object `_WinJob` / POSIX `killpg`).
- Zestaw narzędzi plikowych i diagnostycznych agenta (`list_files`, `repo_map`, `outline_file`,
  `read_file`, `read_files`, `search_text`, `replace_in_file`, `multi_replace_in_file`,
  `replace_lines`, `write_file`, `delete_file`, `get_diff`, `run_command`).
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from harness.config import (
    DEFAULT_CMD_TIMEOUT,
    IGNORED_DIRS,
    IS_WINDOWS,
    MAX_CMD_TIMEOUT,
    MAX_COMMAND_LENGTH,
    MAX_FILE_BYTES,
    MAX_LIST_ITEMS,
    MAX_OUTPUT_CHARS,
    MAX_SEARCH_HITS,
    MAX_WRITE_BYTES,
)
from harness.diagnostics import extract_error_locations
from harness.edit_engine import replace_line_range, sha256_short, smart_replace
from harness.languages import (
    SUPPORTED_LANGS,
    check_file_syntax,
    detect_multilang_tools,
    detect_workspace_languages,
    outline_file_symbols,
    read_text_with_meta,
    write_text_with_meta,
)
from harness.payload import truncate_output
from harness.protocol import _drain_stdin
from harness.security import (
    CMD_TRICK_PATTERNS,
    EXTRA_BLOCKED_PROGRAMS,
    EXTRA_HANGING_PATTERNS,
    AuditLogger,
    BackupManager,
    is_sensitive_path,
    is_windows_reserved_name,
    is_write_protected_path,
    redact_secrets,
    validate_policy_segment,
)

# ==============================================================================
# 1. POMOCNIKI ŚCIEŻEK, ŚRODOWISKA I PROCESÓW
# ==============================================================================


def _is_within(path: Path, root: Path) -> bool:
    try:
        if path.is_relative_to(root):
            return True
    except ValueError:
        return False
    a = os.path.normcase(os.path.normpath(str(path)))
    b = os.path.normcase(os.path.normpath(str(root)))
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _read_text_preserve(path: Path, errors: str = "strict") -> tuple[str, str]:
    """Czyta plik jako tekst z '\\n' (bez BOM) i zwraca też oryginalny styl końca linii."""
    text, newline, _bom = read_text_with_meta(path, errors=errors)
    return text, newline


def _write_text_preserve(path: Path, text: str, newline: str = "\n", has_bom: bool = False) -> None:
    write_text_with_meta(path, text, newline=newline, has_bom=has_bom)


def _looks_text(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" not in chunk
    except OSError:
        return False


def detect_project_python(root: Path) -> Path | None:
    """Szuka interpretera wirtualnego środowiska WEWNĄTRZ projektu (bez rozwiązywania symlinków)."""
    rel_candidates = (
        [(".venv", "Scripts", "python.exe"), ("venv", "Scripts", "python.exe"), ("env", "Scripts", "python.exe")]
        if IS_WINDOWS
        else [(".venv", "bin", "python"), ("venv", "bin", "python"), ("env", "bin", "python")]
    )
    for parts in rel_candidates:
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def _path_key(env: dict[str, str]) -> str:
    for key in env:
        if key.upper() == "PATH":
            return key
    return "PATH"


def build_subprocess_env(
    project_python: Path | None = None,
    base_env: dict[str, str] | None = None,
    harness_prefix: str | None = None,
) -> dict[str, str]:
    """Środowisko dla run_command: bez .venv harnessa, z .venv projektu (lub --python) na początku PATH."""
    env = dict(os.environ if base_env is None else base_env)
    if harness_prefix is None and sys.prefix != sys.base_prefix:
        harness_prefix = sys.prefix

    stale_dirs: set[str] = set()
    for prefix in filter(None, [harness_prefix, env.get("VIRTUAL_ENV")]):
        for sub in ("Scripts", "bin"):
            stale_dirs.add(os.path.normcase(os.path.normpath(os.path.join(prefix, sub))))

    for key in (
        "VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "PYTHONHOME", "PYTHONPATH",
        "__PYVENV_LAUNCHER__", "PYTHONEXECUTABLE", "CONDA_PREFIX",
    ):
        env.pop(key, None)

    pkey = _path_key(env)
    entries = [p for p in env.get(pkey, "").split(os.pathsep) if p]
    entries = [p for p in entries if os.path.normcase(os.path.normpath(p)) not in stale_dirs]

    if project_python is not None:
        bin_dir = Path(project_python).parent
        entries.insert(0, str(bin_dir))
        venv_root = bin_dir.parent
        if bin_dir.name in {"Scripts", "bin"} and (venv_root / "pyvenv.cfg").is_file():
            env["VIRTUAL_ENV"] = str(venv_root)

    env[pkey] = os.pathsep.join(entries)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def detect_workspace_tools(
    root: Path,
    project_python: Path | None = None,
    allow_pwsh: bool = False,
    lang_hint: str = "auto",
) -> list[str]:
    """Krótka lista narzędzi/konwencji wykrytych w katalogu projektu (tylko nazwy, bez treści)."""
    _langs, found = detect_multilang_tools(
        root, IGNORED_DIRS, project_python=project_python, allow_pwsh=allow_pwsh, lang_hint=lang_hint
    )
    return found


class _WinJob:
    """Windows Job Object (ctypes, stdlib): zabija całe drzewo procesów bez taskkill/WMI.

    KILL_ON_JOB_CLOSE sprawia, że po zamknięciu uchwytu giną też procesy pozostawione w tle.
    """

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32 = k32
        self.handle = k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject")

    def assign(self, proc: subprocess.Popen) -> bool:
        handle = getattr(proc, "_handle", None)
        return bool(handle and self.handle and self._k32.AssignProcessToJobObject(self.handle, int(handle)))

    def terminate(self) -> None:
        if self.handle:
            self._k32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self._k32.CloseHandle(self.handle)
            self.handle = None


def _kill_process_tree(proc: subprocess.Popen, job: _WinJob | None = None) -> None:
    try:
        if IS_WINDOWS:
            if job is not None:
                job.terminate()
            else:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


# ==============================================================================
# 2. REGUŁY WALIDACJI KOMEND (BARIERKA SANDBOXA)
# ==============================================================================

_SHELL_OPS: list[tuple[str, str]] = [
    ("\n", "nowa linia"), ("\r", "nowa linia"), ("&", "operator &"), ("|", "operator |"),
    (";", "operator ;"), (">", "przekierowanie >"), ("<", "przekierowanie <"),
    ("`", "backtick `"), ("$(", "podstawienie $()"),
]
_WIN_SHELL_OPS: list[tuple[str, str]] = [("^", "znak ucieczki cmd ^")]

_ENV_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"%[^%\s]+%"), "zmienna środowiskowa %VAR%"),
    (re.compile(r"%~"), "rozwinięcie %~"),
    (re.compile(r"\$\{?[A-Za-z_]"), "zmienna środowiskowa $VAR / $env:"),
    (re.compile(r"![A-Za-z_][A-Za-z0-9_]*!"), "zmienna opóźniona !VAR!"),
]
_CD_RX = re.compile(r"(?i)(?:^|[\s&|;(@])(?:cd|chdir|pushd|popd|set-location)(?=$|[\s.\\/\"';&|:])")
_DOTDOT_RX = re.compile(r"(?<!\.)\.\.(?!\.)")
_DRIVE_RX = re.compile(r"([A-Za-z]):([\\/])")
_WIN_SWITCH_RX = re.compile(r"^/[A-Za-z?][A-Za-z0-9-]{0,3}(?::[^\\/\s]*)?$")
_POSIX_ROOT_DIRS = {
    "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/media", "/mnt", "/opt",
    "/proc", "/root", "/run", "/srv", "/sys", "/tmp", "/usr", "/var",
}
_TOKEN_SPLIT_RX = re.compile(r"[\s\"'=,()<>|&;]+")
_PATH_END_RX = re.compile(r"[\s\"'|&;<>,=()]")
_HANGING_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\brunserver\b"), "runserver (serwer deweloperski zawiesza terminal)"),
    (re.compile(r"(?i)(?<![\w-])(?:--?watch\w*|watch|ptw|pytest-watch|watchmedo|nodemon)(?![\w-])"),
     "tryb watch (komenda nigdy się nie kończy)"),
    (re.compile(r"(?i)-m\s+http\.server\b"), "http.server (serwer zawiesza terminal)"),
    (re.compile(r"(?i)\bflask\s+run\b"), "flask run (serwer zawiesza terminal)"),
    (re.compile(r"(?i)\b(?:uvicorn|gunicorn|hypercorn|daphne|jupyter)\b"), "serwer aplikacyjny / jupyter"),
    (re.compile(r"(?i)\b(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:start|dev|serve|watch)\b"), "serwer deweloperski npm"),
    (re.compile(r"(?i)\btail\s+-f\b"), "tail -f"),
    (re.compile(r"(?i)\bping\b.*\s-t\b"), "ping -t"),
] + EXTRA_HANGING_PATTERNS
_BLOCKED_PROGRAMS = {
    "cmd", "wsl", "bash", "sh", "zsh", "start", "runas", "sudo", "su", "mklink", "subst",
} | EXTRA_BLOCKED_PROGRAMS


# ==============================================================================
# 3. WORKSPACE SANDBOX
# ==============================================================================


class WorkspaceSandbox:
    """Bezpieczne środowisko robocze agenta ograniczone do jednego katalogu projektu."""

    def __init__(
        self,
        root: Path,
        auto_approve_cmd: bool = False,
        approve_writes: bool = False,
        allow_shell_ops: bool = False,
        cmd_policy: str = "default",
        allow_pwsh: bool = False,
        read_only: bool = False,
        dry_run: bool = False,
        redact_outbound_secrets: bool = True,
        allow_sensitive_files: bool = False,
        lang: str = "auto",
        python: str | Path | None = None,
        max_output_chars: int = MAX_OUTPUT_CHARS,
        max_cmd_timeout: int = MAX_CMD_TIMEOUT,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_write_bytes: int = MAX_WRITE_BYTES,
        max_list_items: int = MAX_LIST_ITEMS,
        max_search_hits: int = MAX_SEARCH_HITS,
        backup_dir: Path | None = None,
        audit_logger: AuditLogger | None = None,
        extra_ignored_dirs: Iterable[str] | None = None,
        test_command: str = "",
        build_command: str = "",
        lint_command: str = "",
        plan_mode: bool = False,
        context_files: Iterable[str] | None = None,
        write_guard: Callable[[str], str | None] | None = None,
        only_file: str = "",
        proposal_file: Path | None = None,
        allow_fuzzy_edit: bool = True,
        input_func: Callable[[str], str] | None = None,
        echo: Callable[..., None] = print,
    ) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError(f"Katalog projektu nie istnieje: {self.root}")
        if cmd_policy not in {"default", "strict", "readonly"}:
            raise ValueError(f"Niepoprawna polityka --cmd-policy: {cmd_policy} (dozwolone: default, strict, readonly)")
        if lang not in SUPPORTED_LANGS:
            raise ValueError(f"Niepoprawny język --lang: {lang} (dozwolone: {', '.join(SUPPORTED_LANGS)})")

        self.auto_approve_cmd = auto_approve_cmd
        self.approve_writes = approve_writes
        self.allow_shell_ops = allow_shell_ops
        self.cmd_policy = cmd_policy
        self.allow_pwsh = allow_pwsh
        self.read_only = read_only
        self.dry_run = dry_run
        self.redact_outbound_secrets = redact_outbound_secrets
        self.allow_sensitive_files = allow_sensitive_files
        self.lang = lang
        self.max_output_chars = int(max_output_chars)
        self.max_cmd_timeout = int(max_cmd_timeout)
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self.max_write_bytes = max(1024, int(max_write_bytes))
        self.max_list_items = max(10, int(max_list_items))
        self.max_search_hits = max(10, int(max_search_hits))
        self.backup_manager: BackupManager | None = (
            BackupManager(Path(backup_dir), self.root) if backup_dir is not None else None
        )
        self.audit_logger = audit_logger
        self.ignored_dirs: set[str] = set(IGNORED_DIRS) | {str(d) for d in (extra_ignored_dirs or ()) if str(d).strip()}
        self.test_command: str = " ".join(str(test_command or "").split())[:200]
        self.build_command: str = " ".join(str(build_command or "").split())[:200]
        self.lint_command: str = " ".join(str(lint_command or "").split())[:200]
        self.plan_mode: bool = False
        self._pre_plan_state: tuple[bool, str] | None = None
        self.context_files: list[str] = []
        self.write_guard = write_guard
        self.only_file_rel: str = ""
        self.proposal_file: Path | None = Path(proposal_file) if proposal_file is not None else None
        self._proposals: dict[str, dict[str, Any]] = {}
        self._proposed_contents: dict[Path, str] = {}
        self.allow_fuzzy_edit: bool = bool(allow_fuzzy_edit)
        self._read_hashes: dict[Path, str] = {}
        self.secrets_redacted_count: int = 0
        self.input_func = input_func
        self.echo = echo

        if str(only_file or "").strip():
            resolved_only = self.safe_path(str(only_file).strip())
            self.only_file_rel = self.display_path(resolved_only)

        for cf in (context_files or ()):
            try:
                self.pin_context_file(str(cf))
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                self.echo(f"[WARN] Pominięto --context-file '{cf}': {exc}")

        if plan_mode:
            self.set_plan_mode(True)

        if python:
            py = Path(python).expanduser()
            if not py.is_file():
                raise ValueError(f"--python: nie znaleziono interpretera: {py}")
            self.project_python: Path | None = py.resolve()
            self.python_source = "cli"
        else:
            self.project_python = detect_project_python(self.root)
            self.python_source = "workspace" if self.project_python else "system"

    # --- ścieżki i strażnicy -------------------------------------------------

    def safe_path(self, rel_path: str) -> Path:
        """Blokuje path traversal (../), ścieżki absolutne i symlinki uciekające poza ROOT."""
        if rel_path is None or str(rel_path).strip() == "":
            return self.root
        rel_path = str(rel_path)
        if "\x00" in rel_path:
            raise PermissionError("Zabroniony znak NUL w ścieżce")
        if IS_WINDOWS:
            reserved = is_windows_reserved_name(rel_path)
            if reserved:
                raise PermissionError(f"Zabroniona ścieżka — {reserved}: {rel_path}")
        candidate = Path(rel_path)
        if candidate.is_absolute() or candidate.drive or candidate.root:
            raise PermissionError(f"Zabroniona ścieżka absolutna: {rel_path}")
        if IS_WINDOWS and ":" in rel_path:
            raise PermissionError(f"Zabroniony strumień NTFS (ADS) lub dwukropek w ścieżce: {rel_path}")
        resolved = (self.root / candidate).resolve()
        if not _is_within(resolved, self.root):
            raise PermissionError(f"Odmowa dostępu poza workspace: {rel_path}")
        return resolved

    def display_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix() or "."
        except ValueError:
            return str(path)

    def _audit(self, event: str, **fields: Any) -> None:
        if self.audit_logger is not None:
            self.audit_logger.record(event, workspace=self.root.name, **fields)

    def _check_sensitive(self, target: Path) -> None:
        if self.allow_sensitive_files:
            return
        rel = self.display_path(target)
        reason = is_sensitive_path(rel)
        if reason:
            self._audit("sensitive_file_blocked", path=rel, reason=reason, rejected=True)
            raise PermissionError(f"Odmowa dostępu — {reason} (użyj --allow-sensitive-files tylko świadomie)")

    def _check_write_protected(self, target: Path) -> None:
        rel = self.display_path(target)
        reason = is_write_protected_path(rel)
        if reason:
            self._audit("config_write_blocked", path=rel, reason=reason, rejected=True)
            raise PermissionError(f"Odmowa zapisu — {reason}")
        if self.only_file_rel and rel.lower() != self.only_file_rel.lower():
            reason = f"agent jest ograniczony wyłącznie do jednego pliku (--only-file {self.only_file_rel}), nie może modyfikować '{rel}'"
            self._audit("only_file_blocked", path=rel, allowed=self.only_file_rel, rejected=True)
            raise PermissionError(f"Odmowa zapisu — {reason}")
        if self.write_guard is not None:
            guard_reason = self.write_guard(rel)
            if guard_reason:
                self._audit("write_guard_blocked", path=rel, reason=guard_reason, rejected=True)
                raise PermissionError(f"Odmowa zapisu — {guard_reason}")

    def _maybe_redact(self, text: str) -> tuple[str, int]:
        if not self.redact_outbound_secrets or not text:
            return text, 0
        masked, count = redact_secrets(text)
        self.secrets_redacted_count += count
        return masked, count

    def file_hash_for(self, path: str) -> str:
        """Zwraca ostatni znany skrót SHA-256 pliku odczytanego w tej sesji (do deduplikacji odczytów)."""
        try:
            target = self.safe_path(path)
        except PermissionError:
            return ""
        return self._read_hashes.get(target, "")

    def _check_stale_file(self, target: Path, current_text: str) -> str | None:
        """Wykrywa zewnętrzną modyfikację pliku od czasu ostatniego read_file (ochrona przed nadpisaniem)."""
        prev_hash = self._read_hashes.get(target)
        if prev_hash is None:
            return None
        if sha256_short(current_text) != prev_hash:
            return (
                f"Plik '{self.display_path(target)}' zmienił się na dysku od ostatniego odczytu (stale file). "
                "Odczytaj aktualną treść przez read_file przed kolejną edycją."
            )
        return None

    def _ask(self, prompt: str) -> str:
        _drain_stdin()
        inp = self.input_func or input
        try:
            return inp(prompt).strip().lower()
        except EOFError:
            return ""

    def _confirm_write(self, rel_path: str, diff_text: str) -> bool:
        self.echo(f"\n--- DIFF: {rel_path} ---")
        self.echo(diff_text if diff_text.strip() else "(brak zmian)")
        self.echo("----------------------")
        if not self.approve_writes:
            return True
        ans = self._ask("Zastosować zmianę? [y/N/a(lways)]: ")
        if ans == "a":
            self.approve_writes = False
            return True
        return ans == "y"

    # --- narzędzia odczytu i wyszukiwania ------------------------------------

    def list_files(self, path: str = ".", max_depth: int = 3, file_glob: str = "") -> dict[str, Any]:
        base = self.safe_path(path)
        if not base.is_dir():
            return {"ok": False, "error": f"To nie jest katalog: {path}"}
        max_depth = max(1, int(max_depth))
        items: list[str] = []
        base_depth = len(base.parts)
        for current, dirs, files in os.walk(base, followlinks=False):
            curr_path = Path(current)
            depth = len(curr_path.parts) - base_depth
            dirs[:] = sorted(
                d for d in dirs
                if d not in self.ignored_dirs and _is_within((curr_path / d).resolve(), self.root)
            )
            if depth + 1 >= max_depth:
                if not file_glob:
                    for d in dirs:
                        items.append((curr_path / d).relative_to(self.root).as_posix() + "/")
                dirs[:] = []
            for f in sorted(files):
                if file_glob and not fnmatch.fnmatch(f, file_glob):
                    continue
                fp = curr_path / f
                if _is_within(fp.resolve(), self.root):
                    items.append(fp.relative_to(self.root).as_posix())
            if len(items) >= self.max_list_items:
                items = items[:self.max_list_items]
                items.append(f"... [limit {self.max_list_items} pozycji — zawęź parametr path]")
                break
        return {"ok": True, "path": self.display_path(base), "files": items}

    def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int = 250,
        around_line: int | None = None,
        context: int = 30,
    ) -> dict[str, Any]:
        target = self.safe_path(path)
        self._check_sensitive(target)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        if not _looks_text(target):
            return {"ok": False, "error": f"Plik binarny — nie można odczytać jako tekst: {path}"}
        text, _ = _read_text_preserve(target, errors="replace")
        self._read_hashes[target] = sha256_short(text)
        lines = text.splitlines()
        total = len(lines)
        if around_line is not None:
            center = max(1, int(around_line))
            ctx = max(1, int(context))
            start = max(1, center - ctx)
            end = min(total, center + ctx)
        else:
            start = max(1, int(start_line))
            end = min(total, max(start, int(end_line)))
        if total and start > total:
            return {"ok": False, "error": f"start_line={start} > liczba linii ({total})"}
        numbered = [f"{i:>4} | {lines[i - 1]}" for i in range(start, end + 1)] if total else []
        content, redacted = self._maybe_redact(truncate_output("\n".join(numbered), self.max_output_chars))
        res: dict[str, Any] = {
            "ok": True,
            "path": self.display_path(target),
            "total_lines": total,
            "shown": f"{start}-{end}" if total else "0-0",
            "content": content,
        }
        if redacted:
            res["secrets_redacted"] = redacted
        return res

    def read_files(self, paths: list[str], max_lines_per_file: int = 120) -> dict[str, Any]:
        """Odczytuje do 6 małych plików w 1 turze (oszczędza rundy na lokalnym Qwenie/web-chacie)."""
        if not isinstance(paths, list) or not paths:
            return {"ok": False, "error": "Parametr 'paths' musi być niepustą listą ścieżek (np. ['a.py', 'b.py'])."}
        max_batch = 6
        truncated_list = len(paths) > max_batch
        selected = [str(p) for p in paths[:max_batch]]
        max_lines = max(10, min(int(max_lines_per_file), 300))
        per_file_budget = max(400, self.max_output_chars // max(1, len(selected)))

        results: list[dict[str, Any]] = []
        redacted_total = 0
        for raw_p in selected:
            try:
                target = self.safe_path(raw_p)
                self._check_sensitive(target)
            except PermissionError as exc:
                self._audit("read_files_blocked", path=raw_p[:200], reason=str(exc), rejected=True)
                results.append({"path": raw_p, "ok": False, "error": str(exc)})
                continue
            if not target.is_file():
                results.append({"path": raw_p, "ok": False, "error": f"Plik nie istnieje: {raw_p}"})
                continue
            if not _looks_text(target):
                results.append({"path": raw_p, "ok": False, "error": f"Plik binarny: {raw_p}"})
                continue
            text, _ = _read_text_preserve(target, errors="replace")
            self._read_hashes[target] = sha256_short(text)
            lines = text.splitlines()
            total = len(lines)
            end = min(total, max_lines)
            numbered = [f"{i:>4} | {lines[i - 1]}" for i in range(1, end + 1)] if total else []
            content, nred = self._maybe_redact(truncate_output("\n".join(numbered), per_file_budget))
            redacted_total += nred
            results.append({
                "path": self.display_path(target),
                "ok": True,
                "total_lines": total,
                "shown": f"1-{end}" if total else "0-0",
                "content": content,
            })

        out: dict[str, Any] = {"ok": True, "files": results}
        if truncated_list:
            out["warning"] = f"Odczytano pierwsze {max_batch} plików (maks. rozmiar partii)."
        if redacted_total:
            out["secrets_redacted"] = redacted_total
        return out

    def search_text(
        self,
        pattern: str,
        path: str = ".",
        file_glob: str = "",
        ignore_case: bool = False,
        context_lines: int = 0,
    ) -> dict[str, Any]:
        base = self.safe_path(path)
        if base.is_file():
            self._check_sensitive(base)
        flags = re.IGNORECASE if ignore_case else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error:
            rx = re.compile(re.escape(pattern), flags)

        ctx = max(0, min(int(context_lines), 3))
        hits: list[str] = []
        redacted_total = 0
        walker: Iterable[tuple[str, list[str], list[str]]] = (
            [(str(base.parent), [], [base.name])] if base.is_file() else os.walk(base, followlinks=False)
        )
        for current, dirs, files in walker:
            dirs[:] = sorted(d for d in dirs if d not in self.ignored_dirs)
            for fname in sorted(files):
                if file_glob and not fnmatch.fnmatch(fname, file_glob):
                    continue
                fp = Path(current) / fname
                try:
                    if not _is_within(fp.resolve(), self.root) or fp.stat().st_size > self.max_file_bytes:
                        continue
                    rel = fp.relative_to(self.root).as_posix()
                    if not self.allow_sensitive_files and is_sensitive_path(rel):
                        continue
                    text = fp.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                all_lines = text.splitlines()
                for idx, line in enumerate(all_lines):
                    if rx.search(line):
                        lineno = idx + 1
                        if ctx == 0:
                            snippet, nred = self._maybe_redact(line.strip()[:160])
                            redacted_total += nred
                            hits.append(f"{rel}:{lineno}: {snippet}")
                        else:
                            lo = max(0, idx - ctx)
                            hi = min(len(all_lines), idx + ctx + 1)
                            block_lines: list[str] = []
                            for j in range(lo, hi):
                                mark = ">" if j == idx else "|"
                                seg, nred = self._maybe_redact(all_lines[j][:160])
                                redacted_total += nred
                                block_lines.append(f"{rel}:{j + 1}{mark} {seg}")
                            hits.append("\n".join(block_lines))
                        if len(hits) >= self.max_search_hits:
                            hits.append(f"... [limit {self.max_search_hits} trafień]")
                            out: dict[str, Any] = {"ok": True, "matches": hits}
                            if redacted_total:
                                out["secrets_redacted"] = redacted_total
                            return out
        out = {"ok": True, "matches": hits}
        if redacted_total:
            out["secrets_redacted"] = redacted_total
        return out

    def outline_file(self, path: str) -> dict[str, Any]:
        """Zwraca listę klas/funkcji/metod/sekcji w pliku z numerami linii (oszczędza kontekst)."""
        target = self.safe_path(path)
        self._check_sensitive(target)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        if not _looks_text(target):
            return {"ok": False, "error": f"Plik binarny — brak podglądu symboli: {path}"}
        text, _, _ = read_text_with_meta(target, errors="replace")
        symbols = outline_file_symbols(target, text)
        return {
            "ok": True,
            "path": self.display_path(target),
            "total_lines": len(text.splitlines()),
            "symbols": symbols,
        }

    def repo_map(self, path: str = ".", max_files: int = 40, max_symbols_per_file: int = 10) -> dict[str, Any]:
        """Zwraca zwartą mapę architektury projektu (pliki kodu + główne symbole w 1 turze)."""
        base = self.safe_path(path)
        if not base.is_dir():
            return {"ok": False, "error": f"To nie jest katalog: {path}"}
        code_exts = {".py", ".cs", ".ps1", ".psm1", ".psd1", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".html", ".htm"}
        max_f = max(1, min(int(max_files), 150))
        max_s = max(1, min(int(max_symbols_per_file), 30))
        entries: list[str] = []
        scanned = 0
        for current, dirs, files in os.walk(base, followlinks=False):
            curr = Path(current)
            dirs[:] = sorted(
                d for d in dirs
                if d not in self.ignored_dirs and _is_within((curr / d).resolve(), self.root)
            )
            for fname in sorted(files):
                fp = curr / fname
                if fp.suffix.lower() not in code_exts:
                    continue
                try:
                    if not _is_within(fp.resolve(), self.root) or fp.stat().st_size > self.max_file_bytes:
                        continue
                    rel = fp.relative_to(self.root).as_posix()
                    if not self.allow_sensitive_files and is_sensitive_path(rel):
                        continue
                    text, _, _ = read_text_with_meta(fp, errors="replace")
                except OSError:
                    continue
                scanned += 1
                total_l = len(text.splitlines())
                syms = outline_file_symbols(fp, text, max_items=max_s)
                sym_str = " | ".join(syms) if syms else "(brak wykrytych symboli)"
                entries.append(f"{rel} ({total_l}L): {sym_str}")
                if scanned >= max_f:
                    entries.append(f"... [limit {max_f} plików — zawęź parametr path]")
                    return {
                        "ok": True,
                        "path": self.display_path(base),
                        "files_mapped": scanned,
                        "map": truncate_output("\n".join(entries), self.max_output_chars),
                    }
        return {
            "ok": True,
            "path": self.display_path(base),
            "files_mapped": scanned,
            "map": truncate_output("\n".join(entries), self.max_output_chars),
        }

    # --- narzędzia edycji plików ---------------------------------------------

    def set_plan_mode(self, enabled: bool) -> bool:
        """Tryb planowania (jak /plan w Claude Code): wymusza read_only + cmd_policy='readonly' aż do wyłączenia."""
        want = bool(enabled)
        if want and not self.plan_mode:
            self._pre_plan_state = (self.read_only, self.cmd_policy)
            self.plan_mode = True
            self.read_only = True
            self.cmd_policy = "readonly"
        elif not want and self.plan_mode:
            self.plan_mode = False
            if self._pre_plan_state is not None:
                self.read_only, self.cmd_policy = self._pre_plan_state
                self._pre_plan_state = None
            else:
                self.read_only = False
                if self.cmd_policy == "readonly":
                    self.cmd_policy = "default"
        return self.plan_mode

    def _run_post_edit_lint(self, rel_path: str) -> dict[str, Any] | None:
        """Deterministyczny hook post-edit (jak --lint-cmd w Aider / PostToolUse w Claude Code)."""
        cmd_tpl = (self.lint_command or "").strip()
        if not cmd_tpl:
            return None
        cmd = cmd_tpl.replace("{file}", rel_path)
        try:
            valid = self.validate_command(cmd)
        except PermissionError as exc:
            return {"ok": False, "skipped": True, "error": f"Hook lint zablokowany przez sandbox: {exc}"}
        try:
            proc = subprocess.run(
                valid,
                cwd=str(self.root),
                shell=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(45, self.max_cmd_timeout),
                env=self.subprocess_env(),
            )
            combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            combined, _ = self._maybe_redact(truncate_output(combined, min(2000, self.max_output_chars // 2)))
            ok = proc.returncode == 0
            if not ok:
                self.echo(f"[LINT WARN] `{valid}` -> exit {proc.returncode}")
            return {"ok": ok, "command": valid, "exit_code": proc.returncode, "output": combined}
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "command": valid, "error": str(exc)}

    def _commit_text_write(
        self,
        target: Path,
        rel_input: str,
        original: str,
        updated: str,
        newline: str,
        has_bom: bool,
        tool_name: str,
        extra_ok: dict[str, Any] | None = None,
        extra_dry: dict[str, Any] | None = None,
        audit_extra: dict[str, Any] | None = None,
        reject_msg: str = "Użytkownik odrzucił zmianę w pliku.",
    ) -> dict[str, Any]:
        """Wspólna bezpieczna ścieżka zapisu: limit rozmiaru -> diff -> potwierdzenie -> składnia -> dry-run/backup/zapis."""
        byte_len = len(updated.encode("utf-8"))
        if byte_len > self.max_write_bytes:
            return {"ok": False, "error": f"Wynikowy plik ({byte_len} B) przekracza limit --max-write-bytes ({self.max_write_bytes} B)."}
        diff = "".join(difflib.unified_diff(
            original.splitlines(keepends=True), updated.splitlines(keepends=True),
            fromfile=f"a/{rel_input}", tofile=f"b/{rel_input}",
        ))
        if not self._confirm_write(rel_input, diff):
            return {"ok": False, "error": reject_msg}
        syntax = check_file_syntax(target, updated)
        disp = self.display_path(target)
        if self.dry_run:
            self.echo(f"[DRY-RUN] Pominięto zapis {disp}.")
            if self.proposal_file is not None:
                self._proposed_contents[target] = updated
                self._proposals[disp] = {
                    "path": disp,
                    "abs_path": str(target),
                    "original": original,
                    "updated": updated,
                    "diff": diff,
                    "tool": tool_name,
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                self._flush_proposals()
            out_dry: dict[str, Any] = {
                "ok": True,
                "dry_run": True,
                "path": disp,
                "message": "Tryb --dry-run: podgląd diffa (plik NIE został zmieniony).",
                **(extra_dry or {}),
            }
            if syntax is not None:
                out_dry["syntax"] = syntax
            return out_dry
        if self.backup_manager is not None:
            self.backup_manager.snapshot_before_write(target, disp, tool_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        write_text_with_meta(target, updated, newline=newline, has_bom=has_bom)
        self._read_hashes[target] = sha256_short(updated)
        out: dict[str, Any] = {"ok": True, "path": disp, **(extra_ok or {})}
        if syntax is not None:
            out["syntax"] = syntax
            if not syntax["ok"]:
                self.echo(f"[SYNTAX WARN] {disp}: {syntax.get('error')}")
        lint_res = self._run_post_edit_lint(disp)
        if lint_res is not None:
            out["lint"] = lint_res
        self._audit(tool_name, path=disp, syntax_ok=syntax["ok"] if syntax else None, **(audit_extra or {}))
        return out

    def replace_in_file(self, path: str, old_str: str, new_str: str) -> dict[str, Any]:
        if self.read_only:
            return {"ok": False, "error": "Sandbox działa w trybie tylko do odczytu (--read-only)."}
        target = self.safe_path(path)
        self._check_sensitive(target)
        self._check_write_protected(target)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        if not isinstance(old_str, str) or not isinstance(new_str, str):
            return {"ok": False, "error": "old_str i new_str muszą być tekstem"}
        if old_str == "":
            return {"ok": False, "error": "old_str nie może być pusty (do nowych plików użyj write_file)"}
        original, newline, has_bom = read_text_with_meta(target)
        stale_err = self._check_stale_file(target, original)
        if stale_err:
            return {"ok": False, "stale_file": True, "error": stale_err}

        match = smart_replace(original, old_str, new_str, allow_fuzzy=self.allow_fuzzy_edit)
        if not match.ok:
            err_res: dict[str, Any] = {"ok": False, "error": match.error}
            if match.closest_lines:
                err_res["closest_lines"] = f"{match.closest_lines[0]}-{match.closest_lines[1]}"
            if match.closest_snippet:
                snip, _ = self._maybe_redact(match.closest_snippet)
                err_res["closest_snippet"] = snip
            return err_res

        strat_extra = {"match_strategy": match.strategy} if match.strategy != "exact" else {}
        return self._commit_text_write(
            target=target,
            rel_input=path,
            original=original,
            updated=match.updated,
            newline=newline,
            has_bom=has_bom,
            tool_name="replace_in_file",
            extra_ok={"message": "Zaktualizowano fragment pliku.", **strat_extra},
            extra_dry=strat_extra,
            audit_extra={"strategy": match.strategy if match.strategy != "exact" else None},
        )

    def multi_replace_in_file(self, path: str, edits: list[dict[str, str]]) -> dict[str, Any]:
        """Atomowo wykonuje kilka zamian w jednym pliku (oszczędza tury przy refaktoryzacji)."""
        if self.read_only:
            return {"ok": False, "error": "Sandbox działa w trybie tylko do odczytu (--read-only)."}
        target = self.safe_path(path)
        self._check_sensitive(target)
        self._check_write_protected(target)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        if not isinstance(edits, list) or not edits:
            return {"ok": False, "error": "Pole 'edits' musi być niepustą listą obiektów {old_str, new_str}."}

        original, newline, has_bom = read_text_with_meta(target)
        stale_err = self._check_stale_file(target, original)
        if stale_err:
            return {"ok": False, "stale_file": True, "error": stale_err}
        updated = original
        strategies: list[str] = []
        for idx, item in enumerate(edits, 1):
            if not isinstance(item, dict):
                return {"ok": False, "error": f"Edycja #{idx} musi być obiektem JSON {{old_str, new_str}}."}
            old_s, new_s = item.get("old_str"), item.get("new_str")
            if not isinstance(old_s, str) or not isinstance(new_s, str) or old_s == "":
                return {"ok": False, "error": f"Edycja #{idx}: old_str (niepusty) i new_str muszą być tekstem."}
            match = smart_replace(updated, old_s, new_s, allow_fuzzy=self.allow_fuzzy_edit)
            if not match.ok:
                err_res: dict[str, Any] = {"ok": False, "error": f"Edycja #{idx}: {match.error} (nie zapisano żadnych zmian)."}
                if match.closest_lines:
                    err_res["closest_lines"] = f"{match.closest_lines[0]}-{match.closest_lines[1]}"
                if match.closest_snippet:
                    snip, _ = self._maybe_redact(match.closest_snippet)
                    err_res["closest_snippet"] = snip
                return err_res
            updated = match.updated
            if match.strategy != "exact":
                strategies.append(match.strategy)

        strat_extra = {"match_strategies": strategies} if strategies else {}
        return self._commit_text_write(
            target=target,
            rel_input=path,
            original=original,
            updated=updated,
            newline=newline,
            has_bom=has_bom,
            tool_name="multi_replace_in_file",
            extra_ok={"applied": len(edits), "message": f"Zastosowano {len(edits)} zmian w pliku.", **strat_extra},
            extra_dry={"applied": len(edits), "message": f"Tryb --dry-run: podgląd {len(edits)} zmian (plik NIE został zmieniony).", **strat_extra},
            audit_extra={"applied": len(edits)},
            reject_msg="Użytkownik odrzucił zmiany w pliku.",
        )

    def replace_lines(
        self,
        path: str,
        start_line: int,
        end_line: int,
        new_str: str,
        expected_first_line: str = "",
    ) -> dict[str, Any]:
        """Deterministycznie podmienia zakres linii 1-based [start_line, end_line]."""
        if self.read_only:
            return {"ok": False, "error": "Sandbox działa w trybie tylko do odczytu (--read-only)."}
        target = self.safe_path(path)
        self._check_sensitive(target)
        self._check_write_protected(target)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        original, newline, has_bom = read_text_with_meta(target)
        stale_err = self._check_stale_file(target, original)
        if stale_err:
            return {"ok": False, "stale_file": True, "error": stale_err}

        match = replace_line_range(original, start_line, end_line, new_str, expected_first_line=expected_first_line)
        if not match.ok:
            return {"ok": False, "error": match.error}
        span_lbl = f"{start_line}-{end_line}"
        return self._commit_text_write(
            target=target,
            rel_input=path,
            original=original,
            updated=match.updated,
            newline=newline,
            has_bom=has_bom,
            tool_name="replace_lines",
            extra_ok={"lines": span_lbl, "message": f"Zaktualizowano linie {span_lbl}."},
            extra_dry={"lines": span_lbl},
            audit_extra={"lines": span_lbl},
            reject_msg="Użytkownik odrzucił zmianę linii w pliku.",
        )

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        if self.read_only:
            return {"ok": False, "error": "Sandbox działa w trybie tylko do odczytu (--read-only)."}
        target = self.safe_path(path)
        self._check_sensitive(target)
        self._check_write_protected(target)
        if not isinstance(content, str):
            return {"ok": False, "error": "content musi być tekstem"}
        if target.is_dir():
            return {"ok": False, "error": f"To jest katalog: {path}"}
        newline, has_bom, old_text = "\n", False, ""
        if target.is_file():
            old_text, newline, has_bom = read_text_with_meta(target)
            stale_err = self._check_stale_file(target, old_text)
            if stale_err:
                return {"ok": False, "stale_file": True, "error": stale_err}
        new_text = content.replace("\r\n", "\n")
        byte_len = len(new_text.encode("utf-8"))
        return self._commit_text_write(
            target=target,
            rel_input=path,
            original=old_text,
            updated=new_text,
            newline=newline,
            has_bom=has_bom,
            tool_name="write_file",
            extra_ok={"bytes": byte_len},
            extra_dry={"bytes": byte_len, "message": "Tryb --dry-run: podgląd diffa (plik NIE został utworzony/zmieniony)."},
            audit_extra={"bytes": byte_len},
            reject_msg="Użytkownik odrzucił zapis pliku.",
        )

    def delete_file(self, path: str) -> dict[str, Any]:
        if self.read_only:
            return {"ok": False, "error": "Sandbox działa w trybie tylko do odczytu (--read-only)."}
        target = self.safe_path(path)
        self._check_sensitive(target)
        self._check_write_protected(target)
        if not target.exists():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        if target.is_dir():
            return {"ok": False, "error": f"delete_file usuwa tylko pojedynczy plik, nie katalog: {path}"}
        old_lines: list[str] = []
        if _looks_text(target):
            old_text, _, _ = read_text_with_meta(target, errors="replace")
            old_lines = old_text.splitlines(keepends=True)
        diff = "".join(difflib.unified_diff(old_lines, [], fromfile=f"a/{path}", tofile="/dev/null"))
        if not self._confirm_write(path, diff or f"(usunięcie pliku {path})"):
            return {"ok": False, "error": "Użytkownik odrzucił usunięcie pliku."}
        if self.dry_run:
            self.echo(f"[DRY-RUN] Pominięto usunięcie {self.display_path(target)}.")
            return {"ok": True, "dry_run": True, "path": self.display_path(target), "message": "Tryb --dry-run: plik NIE został usunięty."}
        if self.backup_manager is not None:
            self.backup_manager.snapshot_before_write(target, self.display_path(target), "delete_file")
        target.unlink()
        self._read_hashes.pop(target, None)
        self._audit("delete_file", path=self.display_path(target))
        return {"ok": True, "path": self.display_path(target), "message": "Usunięto plik."}

    def get_diff(self, path: str = ".") -> dict[str, Any]:
        """Zwraca bezpieczny podgląd zmian (git status + git diff z shell=False albo lista kopii sesji)."""
        target = self.safe_path(path)
        rel = self.display_path(target)
        if (self.root / ".git").exists():
            try:
                st = subprocess.run(
                    ["git", "status", "--short", "--", rel],
                    cwd=str(self.root), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=15,
                )
                df = subprocess.run(
                    ["git", "diff", "--", rel],
                    cwd=str(self.root), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=20,
                )
                status_txt, r1 = self._maybe_redact(truncate_output(st.stdout, self.max_output_chars // 4))
                diff_txt, r2 = self._maybe_redact(truncate_output(df.stdout, self.max_output_chars))
                out: dict[str, Any] = {"ok": True, "source": "git", "status": status_txt, "diff": diff_txt}
                if r1 + r2:
                    out["secrets_redacted"] = r1 + r2
                return out
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"ok": False, "error": f"git diff nie powiódł się: {exc}"}
        if self.backup_manager is not None:
            entries = [e for e in self.backup_manager.entries() if not e.get("rolled_back")]
            return {
                "ok": True,
                "source": "session_backups",
                "modified": [f"{e['tool']}: {e['rel_path']}" for e in entries],
            }
        return {"ok": True, "source": "none", "diff": "(brak repozytorium git i kopii sesji)"}

    # --- walidacja i uruchamianie komend -------------------------------------

    def _reject(self, reason: str) -> None:
        raise PermissionError(reason)

    def _check_absolute(self, path_str: str) -> None:
        if not IS_WINDOWS and _DRIVE_RX.match(path_str):
            self._reject(f"ścieżka Windows poza sandboxem: {path_str}")
        try:
            resolved = Path(path_str).resolve()
        except (OSError, ValueError):
            self._reject(f"niepoprawna ścieżka absolutna: {path_str}")
        if not _is_within(resolved, self.root):
            self._reject(f"ścieżka absolutna spoza workspace: {path_str}")

    def validate_command(self, command: str) -> str:
        """Barierka dla run_command. Rzuca PermissionError z powodem; zwraca oczyszczoną komendę."""
        if not isinstance(command, str) or not command.strip():
            self._reject("pusta komenda")
        command = command.strip()
        if len(command) > MAX_COMMAND_LENGTH:
            self._reject(f"komenda dłuższa niż {MAX_COMMAND_LENGTH} znaków")
        if "\x00" in command:
            self._reject("znak NUL w komendzie")

        if not self.allow_shell_ops:
            ops = _SHELL_OPS + (_WIN_SHELL_OPS if IS_WINDOWS else [])
            for token, label in ops:
                if token in command:
                    self._reject(
                        f"{label} jest zablokowany (łańcuchowanie/przekierowania wyłączone; uruchamiaj jedną komendę naraz)"
                    )

        if _CD_RX.search(command):
            self._reject("zmiana katalogu (cd/pushd/chdir) jest zablokowana — komendy działają zawsze w katalogu projektu")

        for rx, label in _ENV_PATTERNS:
            if rx.search(command):
                self._reject(f"{label} jest zablokowana (może wskazywać poza sandbox)")

        if _DOTDOT_RX.search(command):
            self._reject("'..' jest zablokowane (wyjście poza katalog projektu)")

        for m in _DRIVE_RX.finditer(command):
            start = m.start()
            prev = command[start - 1] if start > 0 else ""
            if prev.isalpha() and command[m.end(): m.end() + 1] in {"/", "\\"} and m.group(2) == "/":
                continue  # np. https://
            end_m = _PATH_END_RX.search(command, start)
            self._check_absolute(command[start: end_m.start() if end_m else len(command)])

        for tok in _TOKEN_SPLIT_RX.split(command):
            if not tok:
                continue
            if tok.startswith("\\\\") or tok.startswith("//"):
                self._reject(f"ścieżki UNC / sieciowe są zablokowane: {tok}")
            if tok.startswith("~"):
                self._reject(f"katalog domowy '~' jest zablokowany: {tok}")
            if re.match(r"^[A-Za-z]:", tok):
                if IS_WINDOWS and tok[2:3] not in {"\\", "/"}:
                    self._reject(f"ścieżka względna dysku jest zablokowana: {tok}")
                continue
            if tok[0] in "/\\":
                if IS_WINDOWS and tok[0] == "/" and _WIN_SWITCH_RX.match(tok) and tok.lower() not in _POSIX_ROOT_DIRS:
                    continue
                self._check_absolute(tok)

        for rx, label in _HANGING_PATTERNS:
            if rx.search(command):
                self._reject(f"{label} — zablokowane, bo zawiesiłoby pętlę agenta")

        for rx, label in CMD_TRICK_PATTERNS:
            if rx.search(command):
                self._reject(f"{label} jest zablokowane w sandboxie")

        for segment in re.split(r"[&|;\n\r]+", command):
            seg = segment.strip().lstrip("@(").strip()
            if not seg:
                continue
            m = re.match(r'"([^"]+)"|(\S+)', seg)
            prog = (m.group(1) or m.group(2)) if m else ""
            name = re.sub(r"\.(exe|com|bat|cmd)$", "", re.split(r"[\\/]", prog)[-1].lower())
            if name in _BLOCKED_PROGRAMS:
                self._reject(f"uruchamianie '{name}' (inna powłoka / eskalacja / dowiązania / narzędzie systemowe) jest zablokowane")
            validate_policy_segment(
                seg=seg,
                prog_raw=prog,
                prog_name=name,
                cmd_policy=self.cmd_policy,
                allow_pwsh=self.allow_pwsh,
                safe_path_fn=self.safe_path,
            )
        return command

    def subprocess_env(self) -> dict[str, str]:
        return build_subprocess_env(self.project_python)

    def _flush_proposals(self) -> None:
        if self.proposal_file is None:
            return
        payload = {
            "workspace": str(self.root),
            "only_file": self.only_file_rel,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "proposals": list(self._proposals.values()),
        }
        try:
            self.proposal_file.parent.mkdir(parents=True, exist_ok=True)
            self.proposal_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self.echo(f"[WARN] Nie udało się zapisać propozycji zmian ({self.proposal_file}): {exc}")

    def _is_pwsh_command(self, command: str) -> bool:
        for segment in re.split(r"[&|;\n\r]+", command):
            seg = segment.strip().lstrip("@(").strip()
            if not seg:
                continue
            m = re.match(r'"([^"]+)"|(\S+)', seg)
            prog = (m.group(1) or m.group(2)) if m else ""
            name = re.sub(r"\.(exe|com|bat|cmd)$", "", re.split(r"[\\/]", prog)[-1].lower())
            if name in {"powershell", "pwsh"}:
                return True
        return False

    def run_command(self, command: str, timeout: int = DEFAULT_CMD_TIMEOUT) -> dict[str, Any]:
        # Walidacja ZAWSZE — także przy --auto-cmd i po odpowiedzi 'a'.
        try:
            command = self.validate_command(command)
        except PermissionError as exc:
            self.echo(f"\n[CMD ODRZUCONA] {command!r}: {exc}")
            self._audit("run_command_blocked", command=str(command)[:300], reason=str(exc), rejected=True, policy=self.cmd_policy)
            return {"ok": False, "rejected": True, "error": f"Komenda odrzucona przez sandbox: {exc}"}

        try:
            timeout_s = int(timeout)
        except (TypeError, ValueError):
            timeout_s = DEFAULT_CMD_TIMEOUT
        timeout_s = max(1, min(timeout_s, self.max_cmd_timeout))

        self.echo(f"\n[CMD w {self.root}] $ {command}")
        is_strict_pwsh = self.cmd_policy == "strict" and self._is_pwsh_command(command)
        if is_strict_pwsh:
            # W polityce strict KAŻDE polecenie PowerShell wymaga ręcznej zgody (bez opcji 'a' i mimo --auto-cmd / TURBO)
            ans = self._ask("[STRICT — PowerShell wymaga ręcznej zgody] Uruchomić komendę PowerShell? [y/N]: ")
            if ans not in {"y", "yes", "tak"}:
                self._audit("pwsh_manual_rejected", command=command[:300], rejected=True, policy=self.cmd_policy)
                return {"ok": False, "rejected": True, "error": "Użytkownik odrzucił uruchomienie polecenia PowerShell (polityka strict)."}
        elif not self.auto_approve_cmd:
            ans = self._ask("Uruchomić komendę? [y/N/a(lways w tej sesji)]: ")
            if ans in {"a", "t", "turbo"}:
                self.auto_approve_cmd = True
            elif ans not in {"y", "yes", "tak"}:
                return {"ok": False, "error": "Użytkownik odrzucił uruchomienie komendy."}

        popen_kwargs: dict[str, Any] = dict(
            shell=True, cwd=str(self.root), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=self.subprocess_env(),
        )
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        job: _WinJob | None = None
        if IS_WINDOWS:
            try:
                job = _WinJob()
            except Exception:
                job = None
        started = time.monotonic()
        proc = subprocess.Popen(command, **popen_kwargs)
        if job is not None and not job.assign(proc):
            job.close()
            job = None
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc, job)
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except Exception:
                stdout, stderr = "", ""
            self.echo(f"[TIMEOUT po {timeout_s}s — zabito proces]")
            return {
                "ok": False,
                "exit_code": None,
                "error": f"Timeout po {timeout_s}s (proces zabity). Komenda nie może czekać na wejście ani działać w tle.",
                "stdout": truncate_output(stdout, self.max_output_chars),
                "stderr": truncate_output(stderr, self.max_output_chars),
            }
        except KeyboardInterrupt:
            _kill_process_tree(proc, job)
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            raise
        finally:
            if job is not None:
                job.close()

        elapsed = time.monotonic() - started
        stdout, red_out = self._maybe_redact(truncate_output(stdout, self.max_output_chars))
        stderr, red_err = self._maybe_redact(truncate_output(stderr, self.max_output_chars))
        self.echo(f"[EXIT {proc.returncode}] ({elapsed:.1f}s)")
        if stdout.strip():
            self.echo(stdout[:1500])
        if stderr.strip():
            self.echo(f"[STDERR]\n{stderr[:1500]}")
        res: dict[str, Any] = {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "duration_s": round(elapsed, 2),
        }
        if proc.returncode != 0:
            err_locs = extract_error_locations(f"{stdout}\n{stderr}", self.root)
            if err_locs:
                res["error_locations"] = err_locs
        if red_out + red_err:
            res["secrets_redacted"] = red_out + red_err
        self._audit(
            "run_command",
            command=command[:300],
            exit_code=proc.returncode,
            duration_s=round(elapsed, 2),
            secrets_redacted=(red_out + red_err) or None,
        )
        return res

    # --- dyspozytor narzędzi i opis środowiska -------------------------------

    def dispatch(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        tools: dict[str, Callable[..., dict[str, Any]]] = {
            "list_files": self.list_files,
            "repo_map": self.repo_map,
            "outline_file": self.outline_file,
            "read_file": self.read_file,
            "read_files": self.read_files,
            "search_text": self.search_text,
            "replace_in_file": self.replace_in_file,
            "multi_replace_in_file": self.multi_replace_in_file,
            "replace_lines": self.replace_lines,
            "write_file": self.write_file,
            "delete_file": self.delete_file,
            "get_diff": self.get_diff,
            "run_command": self.run_command,
        }
        if tool_name not in tools:
            return {"ok": False, "error": f"Nieznane narzędzie: {tool_name}. Dostępne: {', '.join(tools)}, done"}
        try:
            return tools[tool_name](**args)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def describe_environment(self) -> list[str]:
        lines: list[str] = []
        if IS_WINDOWS:
            lines.append("- System: Windows. run_command wykonuje JEDNĄ komendę przez cmd.exe w katalogu głównym "
                         "projektu (separator ścieżek: \\ lub /).")
        else:
            lines.append(f"- System: {sys.platform}. run_command wykonuje JEDNĄ komendę przez /bin/sh w katalogu "
                         "głównym projektu.")
        lines.append("- stdin komend jest zamknięty — programy nie mogą czekać na wejście z klawiatury.")
        if self.project_python is not None and self.python_source == "workspace":
            rel = self.display_path(self.project_python).replace("/", "\\" if IS_WINDOWS else "/")
            lines.append(f"- Python: `python` = {rel} (wirtualne środowisko projektu, już aktywne w PATH).")
        elif self.project_python is not None:
            lines.append("- Python: `python` = interpreter wskazany przez użytkownika (już aktywny w PATH).")
        else:
            lines.append("- Python: brak .venv w projekcie — `python` to interpreter systemowy z PATH"
                         + (" (lub launcher `py`)." if IS_WINDOWS else "."))
        langs, tools = detect_multilang_tools(
            self.root,
            self.ignored_dirs,
            project_python=self.project_python,
            allow_pwsh=self.allow_pwsh,
            lang_hint=self.lang,
        )
        if langs:
            lines.append("- Wykryte języki/stosy: " + ", ".join(langs) + ".")
        if tools:
            lines.append("- Wykryte w projekcie: " + "; ".join(tools) + ".")
        if self.build_command:
            lines.append(f"- Preferowana komenda budowania projektu: `{self.build_command}`.")
        if self.test_command:
            lines.append(f"- Preferowana komenda testów/weryfikacji projektu: `{self.test_command}`.")
        if self.lint_command:
            lines.append(f"- Aktywny automatyczny hook lint po każdej edycji: `{self.lint_command}` (wynik dostaniesz od razu w polu `lint`).")
        if self.plan_mode:
            lines.append("- TRYB PLANOWANIA (--plan / /plan): działasz WYŁĄCZNIE w trybie odczytu! Przeanalizuj kod i przedstaw krok po kroku konkretny plan wdrożenia w `done.summary` bez modyfikowania plików.")
        elif self.read_only:
            lines.append("- TRYB TYLKO DO ODCZYTU (--read-only): narzędzia write_file i replace_in_file są wyłączone.")
        if self.dry_run:
            lines.append("- TRYB --dry-run: zapisy/edycje pokazują tylko diff, nie modyfikują plików na dysku.")
        if self.only_file_rel:
            lines.append(f"- TRYB JEDNEGO PLIKU (--only-file): wolno modyfikować WYŁĄCZNIE plik `{self.only_file_rel}` (inne pliki możesz tylko czytać).")
        ops = (
            "dozwolone"
            if self.allow_shell_ops
            else "ZABLOKOWANE operatory & | ; > < ` $( ) ^ oraz nowe linie (jedna komenda naraz)"
        )
        pwsh_note = (
            "pwsh/powershell dozwolone wyłącznie z -NoProfile -NonInteractive (-File <skrypt.ps1> lub Invoke-Pester / Invoke-ScriptAnalyzer)"
            if self.allow_pwsh
            else "bez uruchamiania innych powłok (cmd, powershell, bash)"
        )
        lines.append(
            f"- Ograniczenia run_command (polityka: {self.cmd_policy}; łamiące je komendy są odrzucane): bez `cd`/`pushd`, bez '..', "
            "bez ścieżek absolutnych spoza projektu, bez '~' i zmiennych środowiskowych (%VAR%, $VAR), "
            f"{ops}; bez serwerów i trybów watch (runserver, dotnet watch, --watch, vitest bez run, npm start, flask run); "
            f"{pwsh_note}. Maks. timeout: {self.max_cmd_timeout} s."
        )
        return lines

    def detected_languages(self) -> list[str]:
        langs = detect_workspace_languages(self.root, self.ignored_dirs)
        if self.lang != "auto" and self.lang not in langs:
            langs.insert(0, self.lang)
        return langs

    def pin_context_file(self, rel_path: str) -> str:
        """Przypina plik z workspace do promptu systemowego (max 5 plików, z pełną kontrolą sandboxa)."""
        target = self.safe_path(rel_path)
        self._check_sensitive(target)
        if not target.is_file():
            raise FileNotFoundError(f"Plik kontekstowy nie istnieje: {rel_path}")
        if not _looks_text(target):
            raise ValueError(f"Plik kontekstowy jest binarny: {rel_path}")
        rel = self.display_path(target)
        if rel not in self.context_files:
            if len(self.context_files) >= 5:
                raise ValueError("Limit 5 przypiętych plików kontekstowych (użyj /context clear).")
            self.context_files.append(rel)
        return rel

    def unpin_context_file(self, rel_path: str) -> bool:
        """Odpina plik z przypiętego kontekstu (/drop)."""
        norm = str(rel_path or "").replace("\\", "/").lstrip("./")
        for idx, item in enumerate(self.context_files):
            if item.lower() == norm.lower():
                self.context_files.pop(idx)
                return True
        return False

    def clear_context_files(self) -> None:
        self.context_files.clear()

    def render_project_context(self) -> str:
        """Buduje opcjonalną sekcję instrukcji projektu (HARNESS.md / QWEN.md / CLAUDE.md) i przypiętych plików."""
        sections: list[str] = []
        for instr_name in (".harness-instructions.md", "HARNESS.md", "QWEN.md", "CLAUDE.md"):
            cand = self.root / instr_name
            if cand.is_file() and _is_within(cand.resolve(), self.root) and _looks_text(cand):
                try:
                    raw, _, _ = read_text_with_meta(cand, errors="replace")
                    body, _ = self._maybe_redact(truncate_output(raw.strip(), 2500))
                    if body:
                        sections.append(f"INSTRUKCJE PROJEKTU ({instr_name}):\n{body}")
                        break
                except OSError:
                    pass

        if self.context_files:
            per_budget = max(500, (self.max_output_chars // 2) // max(1, len(self.context_files)))
            for rel in self.context_files:
                try:
                    target = self.safe_path(rel)
                    self._check_sensitive(target)
                    if not target.is_file() or not _looks_text(target):
                        continue
                    raw, _, _ = read_text_with_meta(target, errors="replace")
                    body, _ = self._maybe_redact(truncate_output(raw, per_budget))
                    sections.append(f"PRZYPIĘTY PLIK ({rel}):\n{body}")
                except (PermissionError, OSError):
                    continue
        return "\n\n".join(sections)
