"""Zabezpieczenia sandboxa: ochrona sekretów, redakcja tokenów, polityki komend i kopie zapasowe."""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

# ==============================================================================
# 1. OCHRONA PLIKÓW WRAŻLIWYCH I REDAKCJA SEKRETÓW
# ==============================================================================

SENSITIVE_EXACT_NAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".netrc",
    "_netrc",
    ".pypirc",
    ".npmrc",
    ".htpasswd",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "appsettings.secrets.json",
    "master.key",
    "private.key",
}

SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk",
}

SAFE_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist", ".schema")

# Pliki konfiguracyjne i instrukcje projektu chronione przed nadpisaniem przez agenta
WRITE_PROTECTED_NAMES = {
    ".harness.json",
    ".harness-instructions.md",
    "harness.md",
    "qwen.md",
    "claude.md",
    ".harness-criteria.md",
    "criteria.md",
}


# Nazwy urządzeń zarezerwowane w Windows (otwarcie CON/NUL/PRN potrafi zawiesić proces)
WINDOWS_RESERVED_DEVICES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def is_windows_reserved_name(rel_path: str | Path) -> str | None:
    """Wykrywa zarezerwowane nazwy urządzeń Windows (CON, NUL, PRN, AUX, COM1..9, LPT1..9)."""
    for part in Path(str(rel_path)).parts:
        clean = part.rstrip(". ").lower()
        stem = clean.split(".", 1)[0]
        if stem in WINDOWS_RESERVED_DEVICES:
            return f"zarezerwowana nazwa urządzenia Windows ({part})"
    return None


def is_write_protected_path(rel_path: str | Path) -> str | None:
    """Zwraca powód blokady zapisu/usunięcia, jeśli plik konfiguruje sam sandbox."""
    name = Path(str(rel_path)).name.lower().rstrip(". ")
    if name in WRITE_PROTECTED_NAMES:
        return f"plik konfiguracji harnessa ({name}) jest chroniony przed modyfikacją przez agenta"
    return None


def is_sensitive_path(rel_path: str | Path) -> str | None:
    """Zwraca opis powodu blokady, jeśli ścieżka wygląda na plik z sekretami/kluczami."""
    p = Path(str(rel_path))
    # Windows NTFS ignoruje końcowe kropki i spacje (np. ".env ") oraz obsługuje strumienie ADS (".env::$DATA")
    raw_name = p.name.split(":", 1)[0]
    name = raw_name.lower().rstrip(". ")
    if not name:
        return None
    if name in SENSITIVE_EXACT_NAMES:
        return f"chroniony plik sekretów ({p.name})"
    if name.startswith(".env.") and not any(name.endswith(s) for s in SAFE_ENV_SUFFIXES):
        return f"chroniony plik środowiskowy ({p.name})"
    suffix = Path(name).suffix.lower()
    if suffix in SENSITIVE_EXTENSIONS:
        return f"chroniony klucz/certyfikat ({p.name})"
    return None


_PLACEHOLDER_RX = re.compile(
    r"(?i)^(?:(?:your|my|test|fake|replace)[_-]|example$|sample$|dummy|placeholder|changeme|todo$|xxx+|\*+|<[^>]+>)"
)

_SECRET_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})\b"), "[REDACTED:GITHUB_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED:GOOGLE_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "[REDACTED:SLACK_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED:JWT]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}"), r"\1[REDACTED:BEARER]"),
    # Connection strings (C# / SQL / PostgreSQL / Redis / Azure Storage)
    (re.compile(r"(?i)((?:Password|Pwd)\s*=\s*)([^;\"'\s\r\n]{4,})"), "conn_pwd"),
    (re.compile(r"(?i)(AccountKey\s*=\s*)[A-Za-z0-9+/=]{20,}"), r"\1[REDACTED:AZURE_KEY]"),
    # PowerShell ConvertTo-SecureString -String "..." -AsPlainText
    (re.compile(r"""(?i)(ConvertTo-SecureString\s+(?:-String\s+)?["'])([^"']{4,})(["'])"""), r"\1[REDACTED:PS_SECRET]\3"),
    # NuGet ClearTextPassword XML
    (re.compile(r"""(?i)(key=["']ClearTextPassword["']\s+value=["'])([^"']{4,})(["'])"""), r"\1[REDACTED:NUGET_PWD]\3"),
    # Generic KEY=value / "api_key": "..."
    (
        re.compile(
            r"""(?i)((?:api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?key|client[_-]?secret|db[_-]?password|auth[_-]?token)["']?\s*[:=]\s*["']?)([^\s"'`,;{}]{8,})(["']?)"""
        ),
        "generic_kv",
    ),
]


def redact_secrets(text: str | None) -> tuple[str, int]:
    """Maskuje typowe klucze API, tokeny, hasła w connection stringach i klucze prywatne."""
    if not text:
        return text or "", 0
    total = 0
    current = text
    for rx, repl in _SECRET_PATTERNS:
        if repl == "conn_pwd":
            def _sub_pwd(m: re.Match[str]) -> str:
                nonlocal total
                val = m.group(2)
                if _PLACEHOLDER_RX.match(val) or val.startswith("[REDACTED"):
                    return m.group(0)
                total += 1
                return f"{m.group(1)}[REDACTED:PASSWORD]"

            current = rx.sub(_sub_pwd, current)
        elif repl == "generic_kv":
            def _sub_kv(m: re.Match[str]) -> str:
                nonlocal total
                val = m.group(2)
                if _PLACEHOLDER_RX.match(val) or val.startswith("[REDACTED"):
                    return m.group(0)
                total += 1
                return f"{m.group(1)}[REDACTED:SECRET]{m.group(3)}"

            current = rx.sub(_sub_kv, current)
        else:
            current, n = rx.subn(repl, current)
            total += n
    return current, total


# ==============================================================================
# 2. ROZSZERZONA WALIDACJA KOMEND I POLITYKI (default | strict | readonly)
# ==============================================================================

EXTRA_BLOCKED_PROGRAMS = {
    "reg", "regedit", "schtasks", "sc", "net", "netsh", "icacls", "takeown",
    "diskpart", "format", "shutdown", "wmic", "certutil", "bitsadmin",
    "vssadmin", "bcdedit", "cipher", "setx", "attrib", "powershell_ise",
    "cscript", "wscript", "mshta", "rundll32", "regsvr32",
}

EXTRA_HANGING_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bdotnet\s+watch\b"), "dotnet watch (tryb obserwacji zawiesza terminal)"),
    (re.compile(r"(?i)\b(?:live-server|http-server|webpack-dev-server)\b"), "serwer deweloperski web"),
    (re.compile(r"(?i)\b(?:npx\s+)?vite(?:\s+dev|\s+preview)?(?:\s|$)(?!.*\bbuild\b)"), "vite dev/preview (serwer)"),
    (re.compile(r"(?i)\b(?:npx\s+)?vitest\b(?!.*\b(?:run|--run)\b)"),
     "vitest bez 'run' uruchamia tryb watch — użyj `npx vitest run`"),
]

CMD_TRICK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(?:^|\s)for\s+/f\b"), "for /f (podwykonanie komend w cmd.exe)"),
    (re.compile(r"(?i)^\s*call\s+"), "call (łańcuchowanie skryptów wsadowych)"),
    (re.compile(r"(?i)^\s*set\s+[A-Za-z_][A-Za-z0-9_]*="), "modyfikacja zmiennych środowiskowych (set)"),
]

# Niebezpieczne wzorce w PowerShell (blokowane ZAWSZE, nawet przy --allow-pwsh)
PWSH_FORBIDDEN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(?:^|\s)-(?:enc|encodedcommand|ec)\b"), "PowerShell -EncodedCommand jest zablokowany"),
    (re.compile(r"(?i)\b(?:iex|invoke-expression)\b"), "Invoke-Expression (iex) jest zablokowane"),
    (re.compile(r"(?i)\b(?:invoke-webrequest|iwr|invoke-restmethod|irm|downloadstring|downloadfile)\b"),
     "pobieranie z sieci w PowerShell jest zablokowane"),
    (re.compile(r"(?i)\b(?:start-process|saps)\b"), "Start-Process jest zablokowany"),
    (re.compile(r"(?i)\bset-executionpolicy\b"), "Set-ExecutionPolicy jest zablokowane"),
    (re.compile(r"(?i)\badd-type\b"), "Add-Type (kompilacja dowolnego C# inline) jest zablokowane"),
    (re.compile(r"(?i)\bnet\.webclient\b"), "Net.WebClient jest zablokowany"),
]

PWSH_SAFE_CMD_RX = re.compile(
    r"(?i)^\s*(?:invoke-pester|invoke-scriptanalyzer|test-modulemanifest|"
    r"\[system\.management\.automation\.language\.parser\]::parsefile)\b"
)

STRICT_ALLOWED_PROGRAMS = {
    "python", "python3", "py", "pytest", "mypy", "ruff", "flake8", "black", "isort", "pip",
    "dotnet", "msbuild",
    "node", "npm", "npx", "pnpm", "yarn", "tsc", "eslint", "prettier", "jest", "vitest", "mocha",
    "go", "cargo", "rustc",
    "git", "dir", "ls", "findstr", "rg",
}

STRICT_SAFE_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "branch", "rev-parse", "ls-files", "grep",
}

STRICT_SAFE_DOTNET_SUBCOMMANDS = {
    "build", "test", "run", "restore", "clean", "format", "list", "sln", "vstest",
    "--info", "--version", "--list-sdks", "--list-runtimes",
}

STRICT_BLOCKED_NODE_PM_SUBCOMMANDS = {
    "publish", "login", "adduser", "token", "logout", "owner", "access", "deprecate", "unpublish",
}

STRICT_SAFE_PIP_SUBCOMMANDS = {
    "list", "show", "check", "freeze", "--version", "-v",
}

READONLY_CMD_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)^(?:python3?|py|\.?[\\/]?\.?venv[\\/](?:scripts|bin)[\\/]python(?:\.exe)?)\s+-m\s+(?:unittest|pytest|py_compile|mypy|flake8|ruff\s+check)\b"),
    re.compile(r"(?i)^(?:pytest|mypy|flake8)\b"),
    re.compile(r"(?i)^ruff\s+check\b"),
    re.compile(r"(?i)^dotnet\s+(?:build|test|list|--info|--version)\b"),
    re.compile(r"(?i)^node\s+--check\b"),
    re.compile(r"(?i)^(?:npx\s+)?tsc\s+.*--noemit\b"),
    re.compile(r"(?i)^(?:npx\s+)?eslint\b"),
    re.compile(r"(?i)^(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|lint|typecheck|check)\b"),
    re.compile(r"(?i)^(?:npx\s+)?(?:vitest\s+run|jest)\b"),
    re.compile(r"(?i)^git\s+(?:status|diff|log|show|branch|rev-parse|ls-files|grep)\b"),
    re.compile(r"(?i)^(?:go\s+test|cargo\s+(?:test|check))\b"),
    re.compile(r"(?i)^(?:dir|ls|findstr)\b"),
]


def validate_pwsh_invocation(
    seg: str,
    safe_path_fn: Callable[[str], Path],
) -> None:
    """Weryfikuje kontrolowane uruchomienie pwsh/powershell dla projektów PowerShell (--allow-pwsh)."""
    for rx, label in PWSH_FORBIDDEN_PATTERNS:
        if rx.search(seg):
            raise PermissionError(label)

    if not re.search(r"(?i)\s-(?:noprofile|nop)\b", seg):
        raise PermissionError("PowerShell w sandboxie wymaga flagi -NoProfile")
    if not re.search(r"(?i)\s-(?:noninteractive|noni)\b", seg):
        raise PermissionError("PowerShell w sandboxie wymaga flagi -NonInteractive")

    file_m = re.search(r'(?i)\s-(?:file|f)\s+(?:"([^"]+)"|(\S+))', seg)
    cmd_m = re.search(r'(?i)\s-(?:command|c)\s+(?:"([^"]+)"|\'([^\']+)\'|(.+))$', seg)
    if file_m:
        script = file_m.group(1) or file_m.group(2)
        if not script.lower().endswith(".ps1"):
            raise PermissionError(f"PowerShell -File może uruchamiać tylko pliki .ps1 wewnątrz projektu: {script}")
        safe_path_fn(script)
        return
    if cmd_m:
        body = (cmd_m.group(1) or cmd_m.group(2) or cmd_m.group(3) or "").strip()
        if not PWSH_SAFE_CMD_RX.match(body):
            raise PermissionError(
                "PowerShell -Command w sandboxie dopuszcza tylko Invoke-Pester, Invoke-ScriptAnalyzer, "
                "Test-ModuleManifest lub Parser::ParseFile."
            )
        return

    raise PermissionError(
        "PowerShell w sandboxie wymaga -File <skrypt.ps1> albo -Command z Invoke-Pester / Invoke-ScriptAnalyzer."
    )


def validate_policy_segment(
    seg: str,
    prog_raw: str,
    prog_name: str,
    cmd_policy: str,
    allow_pwsh: bool,
    safe_path_fn: Callable[[str], Path],
) -> None:
    """Dodatkowe sprawdzenia polityki (strict / readonly / kontrolowany PowerShell)."""
    if prog_name in {"pwsh", "powershell"}:
        if not allow_pwsh:
            raise PermissionError(
                f"uruchamianie '{prog_name}' jest zablokowane (dla projektów PowerShell użyj flagi --allow-pwsh)"
            )
        validate_pwsh_invocation(seg, safe_path_fn)
        if cmd_policy == "readonly" and re.search(r"(?i)\s-(?:file|f)\s+", seg):
            raise PermissionError("tryb --cmd-policy readonly blokuje uruchamianie -File w PowerShell (dozwolone: Pester/ScriptAnalyzer)")
        return

    if cmd_policy == "readonly":
        if not any(rx.match(seg) for rx in READONLY_CMD_PATTERNS):
            raise PermissionError(
                f"komenda nie jest dozwolona w polityce --cmd-policy readonly: {seg[:80]}"
            )
        return

    if cmd_policy == "strict":
        # Dopuszcza też bezpośrednią ścieżkę względną do pythona w .venv projektu
        norm_raw = prog_raw.strip('"').replace("\\", "/").lower()
        is_project_venv_bin = bool(re.match(r"^(?:\./)?\.?venv/(?:scripts|bin)/(?:python|pytest|pip|ruff|mypy)(?:\.exe)?$", norm_raw))
        if prog_name not in STRICT_ALLOWED_PROGRAMS and not is_project_venv_bin:
            raise PermissionError(
                f"program '{prog_name}' nie znajduje się na liście dozwolonych w --cmd-policy strict"
            )
        if prog_name == "git":
            parts = seg.split()
            sub = parts[1].lower() if len(parts) > 1 else ""
            if sub not in STRICT_SAFE_GIT_SUBCOMMANDS:
                raise PermissionError(
                    f"podkomenda 'git {sub}' jest zablokowana w --cmd-policy strict "
                    f"(dozwolone: {', '.join(sorted(STRICT_SAFE_GIT_SUBCOMMANDS))})"
                )
        elif prog_name == "dotnet":
            parts = seg.split()
            sub = parts[1].lower() if len(parts) > 1 else ""
            if sub not in STRICT_SAFE_DOTNET_SUBCOMMANDS:
                raise PermissionError(
                    f"podkomenda 'dotnet {sub}' jest zablokowana w --cmd-policy strict "
                    f"(dozwolone: {', '.join(sorted(STRICT_SAFE_DOTNET_SUBCOMMANDS))})"
                )
        elif prog_name in {"npm", "pnpm", "yarn"}:
            parts = [p.lower() for p in seg.split()]
            sub = parts[1] if len(parts) > 1 else ""
            if sub in STRICT_BLOCKED_NODE_PM_SUBCOMMANDS:
                raise PermissionError(f"podkomenda '{prog_name} {sub}' jest zablokowana w --cmd-policy strict")
            if any(p in {"-g", "--global"} for p in parts[1:]):
                raise PermissionError(f"flaga globalna (-g/--global) dla '{prog_name}' jest zablokowana w --cmd-policy strict")
        elif prog_name == "pip" or (prog_name in {"python", "python3", "py"} and re.search(r"(?i)\s-m\s+pip\b", seg)):
            m_pip = re.search(r"(?i)(?:^|\s)(?:pip|-m\s+pip)\s+(\S+)", seg)
            sub = m_pip.group(1).lower() if m_pip else ""
            if sub not in STRICT_SAFE_PIP_SUBCOMMANDS:
                raise PermissionError(
                    f"podkomenda 'pip {sub}' jest zablokowana w --cmd-policy strict "
                    f"(dozwolone: {', '.join(sorted(STRICT_SAFE_PIP_SUBCOMMANDS))})"
                )


# ==============================================================================
# 3. AUTOMATYCZNE KOPIE ZAPASOWE I ROLLBACK EDYCJI AGENTA
# ==============================================================================


class BackupManager:
    """Zapisuje stan pliku przed każdą edycją agenta i umożliwia wycofanie zmian (undo / rollback)."""

    def __init__(self, session_dir: Path, workspace_root: Path) -> None:
        self.session_dir = Path(session_dir)
        self.workspace_root = Path(workspace_root).resolve()
        self.manifest_path = self.session_dir / "manifest.json"

    def _load_manifest(self) -> dict[str, Any]:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {
            "session_id": self.session_dir.name,
            "workspace": str(self.workspace_root),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "entries": [],
            "checkpoints": [],
        }

    def _save_manifest(self, data: dict[str, Any]) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def snapshot_before_write(self, target: Path, rel_path: str, tool: str) -> dict[str, Any]:
        """Zapisuje migawkę pliku przed jego modyfikacją/utworzeniem."""
        manifest = self._load_manifest()
        idx = len(manifest["entries"]) + 1
        existed = target.is_file()
        blob_name = ""
        if existed:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            blob_name = f"{idx:04d}.bak"
            (self.session_dir / blob_name).write_bytes(target.read_bytes())

        entry = {
            "index": idx,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool": tool,
            "rel_path": rel_path,
            "existed": existed,
            "blob": blob_name,
            "rolled_back": False,
        }
        manifest["entries"].append(entry)
        self._save_manifest(manifest)
        return entry

    def entries(self) -> list[dict[str, Any]]:
        return list(self._load_manifest().get("entries") or [])

    def _restore_entry(self, entry: dict[str, Any]) -> str:
        rel = entry["rel_path"]
        target = (self.workspace_root / rel).resolve()
        if not target.is_relative_to(self.workspace_root):
            raise PermissionError(f"Odmowa rollbacku poza workspace: {rel}")
        if entry["existed"]:
            blob = self.session_dir / entry["blob"]
            if not blob.is_file():
                raise FileNotFoundError(f"Brak pliku kopii zapasowej: {blob}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob.read_bytes())
            return f"Przywrócono {rel}"
        if target.is_file():
            target.unlink()
            return f"Usunięto nowo utworzony plik {rel}"
        return f"Plik {rel} już nie istnieje"

    def rollback_last(self) -> str | None:
        """Cofa ostatnią niewycofaną edycję z bieżącej sesji."""
        manifest = self._load_manifest()
        for entry in reversed(manifest["entries"]):
            if not entry.get("rolled_back"):
                msg = self._restore_entry(entry)
                entry["rolled_back"] = True
                self._save_manifest(manifest)
                return msg
        return None

    def rollback_all(self) -> list[str]:
        """Cofa wszystkie niewycofane edycje w odwrotnej kolejności."""
        manifest = self._load_manifest()
        actions: list[str] = []
        for entry in reversed(manifest["entries"]):
            if not entry.get("rolled_back"):
                actions.append(self._restore_entry(entry))
                entry["rolled_back"] = True
        if actions:
            self._save_manifest(manifest)
        return actions

    def create_checkpoint(self, name: str = "") -> dict[str, Any]:
        """Zapisuje lekki punkt kontrolny (indeks w manifeście — zero duplikacji plików)."""
        manifest = self._load_manifest()
        checkpoints = manifest.setdefault("checkpoints", [])
        cp_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (name or "").strip()).strip("_")
        if not cp_name:
            cp_name = f"cp_{len(checkpoints) + 1}_{time.strftime('%H%M%S')}"
        # Zastąp punkt o tej samej nazwie albo dopisz nowy
        checkpoints[:] = [c for c in checkpoints if c.get("name") != cp_name]
        cp = {
            "name": cp_name,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_index": len(manifest["entries"]),
        }
        checkpoints.append(cp)
        self._save_manifest(manifest)
        return cp

    def list_checkpoints(self) -> list[dict[str, Any]]:
        manifest = self._load_manifest()
        entries = manifest.get("entries") or []
        out: list[dict[str, Any]] = []
        for cp in manifest.get("checkpoints") or []:
            idx = int(cp.get("entry_index", 0))
            edits_after = sum(1 for e in entries if int(e.get("index", 0)) > idx and not e.get("rolled_back"))
            out.append({**cp, "edits_after": edits_after})
        return out

    def rollback_to_checkpoint(self, name: str) -> list[str]:
        """Cofa wszystkie edycje wykonane PO wskazanym punkcie kontrolnym (w odwrotnej kolejności)."""
        manifest = self._load_manifest()
        checkpoints = manifest.get("checkpoints") or []
        target_cp = next((c for c in checkpoints if c.get("name") == name), None)
        if target_cp is None:
            avail = ", ".join(str(c.get("name")) for c in checkpoints) or "brak"
            raise ValueError(f"Nie znaleziono punktu kontrolnego '{name}' (dostępne: {avail}).")
        cutoff = int(target_cp.get("entry_index", 0))
        actions: list[str] = []
        for entry in reversed(manifest["entries"]):
            if int(entry.get("index", 0)) > cutoff and not entry.get("rolled_back"):
                actions.append(self._restore_entry(entry))
                entry["rolled_back"] = True
        if actions:
            self._save_manifest(manifest)
        return actions

    def export_unified_diff(self) -> str:
        """Buduje zbiorczy unified diff (format .patch) względem stanu sprzed pierwszej edycji w sesji."""
        entries = [e for e in self.entries() if not e.get("rolled_back")]
        if not entries:
            return ""
        first_by_rel: dict[str, dict[str, Any]] = {}
        for e in entries:
            first_by_rel.setdefault(e["rel_path"], e)
        chunks: list[str] = []
        for rel, entry in first_by_rel.items():
            target = (self.workspace_root / rel).resolve()
            if not target.is_relative_to(self.workspace_root):
                continue
            old_lines: list[str] = []
            if entry.get("existed") and entry.get("blob"):
                blob = self.session_dir / entry["blob"]
                if blob.is_file():
                    old_lines = blob.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            new_lines: list[str] = []
            if target.is_file():
                new_lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            from_lbl = f"a/{rel}" if entry.get("existed") else "/dev/null"
            to_lbl = f"b/{rel}" if target.is_file() else "/dev/null"
            diff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=from_lbl, tofile=to_lbl))
            if diff:
                chunks.append(diff)
        return "\n".join(chunks)

    @staticmethod
    def list_sessions(backups_root: Path) -> list[dict[str, Any]]:
        """Zwraca listę sesji kopii zapasowych z katalogu <state-dir>/backups."""
        root = Path(backups_root)
        if not root.is_dir():
            return []
        sessions: list[dict[str, Any]] = []
        for child in sorted(root.iterdir(), reverse=True):
            manifest = child / "manifest.json"
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                entries = data.get("entries") or []
                active = sum(1 for e in entries if not e.get("rolled_back"))
                sessions.append({
                    "session_id": data.get("session_id") or child.name,
                    "workspace": data.get("workspace") or "",
                    "created": data.get("created") or "",
                    "total_edits": len(entries),
                    "active_edits": active,
                    "dir": child,
                })
            except (OSError, json.JSONDecodeError):
                continue
        return sessions


# ==============================================================================
# 4. DZIENNIK AUDYTU BEZPIECZEŃSTWA (audit.jsonl)
# ==============================================================================


class AuditLogger:
    """Zwięzły, lokalny dziennik zdarzeń bezpieczeństwa i mutacji (JSONL)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def record(self, event: str, **fields: Any) -> None:
        entry = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            **fields,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def load(self, limit: int = 50, only_rejected: bool = False) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if only_rejected and not rec.get("rejected") and not str(rec.get("event", "")).endswith("_blocked"):
                continue
            out.append(rec)
        return out[-max(1, int(limit)):] if limit > 0 else out

    @staticmethod
    def format_entries(entries: list[dict[str, Any]]) -> str:
        if not entries:
            return "[AUDIT] Brak wpisów w dzienniku audytu."
        lines = [f"=== DZIENNIK AUDYTU ({len(entries)} ostatnich zdarzeń) ==="]
        for e in entries:
            ts = e.get("timestamp", "?")
            ev = str(e.get("event", "?"))
            detail_parts: list[str] = []
            for k in ("path", "command", "exit_code", "rejected", "reason", "secrets_redacted", "policy"):
                if k in e and e[k] not in (None, "", False):
                    detail_parts.append(f"{k}={e[k]}")
            lines.append(f"  {ts} | {ev:22} | {', '.join(detail_parts)}")
        return "\n".join(lines)
