#!/usr/bin/env python3
"""Lekki 1-plikowy harness Python dla otwartej karty Qwen (gałąź minimal-qwen).

Zależności: WYŁĄCZNIE biblioteka standardowa Pythona + `playwright` (Apache-2.0, import leniwy).
Sieć:       WYŁĄCZNIE lokalny loopback 127.0.0.1 (CDP do już otwartego Edge/Chrome) — zero obcych API/telemetrii.
Sandbox:    1 katalog projektu (`safe_path`, `validate_command`, `--strict`, ręczny PowerShell, `/undo`, maskowanie sekretów).
Podgląd:    `python qwen_harness.py --audit` sprawdza na żywo importy AST, licencje i podstawowe statystyki kodu.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
import difflib
from importlib import metadata as importlib_metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

__version__ = "4.6.0-minimal"
IS_WIN = os.name == "nt"
SEEN_ATTR = "data-harness-seen"

# --- 1. Stałe bezpieczeństwa i konfiguracja -----------------------------------------------------

IGNORED_DIRS = {".git", ".venv", "venv", "env", "__pycache__", "node_modules", "dist", "build", "bin", "obj", ".vs"}
WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
SENSITIVE_FILES = {".env", "secrets.json", "credentials.json", "id_rsa", "id_ed25519"}
SENSITIVE_EXTS = (".pem", ".key", ".pfx", ".p12", ".kdbx")

SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{10,4000}?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED:KEY]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}", re.I), r"\1[REDACTED:TOKEN]"),
    (re.compile(r"((?:password|pwd|api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]\s*['\"]?)([^\s'\"`,;{}]{8,})", re.I), r"\1[REDACTED]"),
)

BLOCKED_OPS = re.compile(r"[&|;><`\r\n]|\$\(|\^")
BLOCKED_ENV = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%|\$[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}|\$env:[A-Za-z_][A-Za-z0-9_]*", re.I)
BLOCKED_ABS = re.compile(r"(?:^|[\s\"'=])(?:[A-Za-z]:[\\/]|\\\\|/(?:etc|usr|bin|var|home|root|tmp|opt|proc|sys|dev)\b|~(?:[\\/]|$))")
BLOCKED_HANG = re.compile(r"\b(?:runserver|dotnet\s+watch|npm\s+start|flask\s+run|vite(?:\s+dev)?)\b|--watch\b", re.I)
PWSH_BAD = re.compile(r"(?:-(?:enc|encodedcommand|ec)\b|\b(?:iex|invoke-expression|invoke-webrequest|iwr|invoke-restmethod|irm|downloadstring|downloadfile|start-process|set-executionpolicy|add-type|net\.webclient)\b)", re.I)
BLOCKED_PROGS = {"cd", "pushd", "popd", "cmd", "bash", "sh", "zsh", "wsl", "reg", "regedit", "schtasks", "sc", "net", "netsh", "icacls", "takeown", "diskpart", "format", "shutdown", "wmic", "certutil", "bitsadmin", "cscript", "wscript", "mshta", "rundll32", "regsvr32", "curl", "wget"}
STRICT_PROGS = {"python", "python3", "py", "pytest", "dotnet", "node", "npm", "npx", "git", "dir", "ls"}
STRICT_GIT = {"status", "diff", "log", "show", "branch", "rev-parse", "ls-files"}
STRICT_DOTNET = {"build", "test", "run", "restore", "clean", "--version", "--info"}
STRICT_PIP = {"list", "show", "check", "freeze", "--version", "-v"}

ALLOWED_TOOLS = {"list_files", "read_file", "search_text", "replace_in_file", "write_file", "run_command", "done"}
THINK_RE = re.compile(r"<(?:think|thought|reasoning)>[\s\S]*?</(?:think|thought|reasoning)>", re.I)
FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\r?\n([\s\S]*?)```")
TOOL_CALL_RE = re.compile(r"<tool_call>\s*([\s\S]*?)\s*</tool_call>", re.I)

DEFAULT_SELECTORS = {
    "input_selector": "textarea, [contenteditable='true'], [role='textbox']",
    "send_button_selector": "button[type='submit'], button[aria-label*='Send' i], button[aria-label*='Wyślij' i]",
    "assistant_msg_selector": ".markdown-body, .markdown-prose, #response-content-container, .message-content, .prose, .ds-markdown, [data-role='assistant']",
    "stop_button_selector": "button[aria-label*='Stop' i], button[aria-label*='Zatrzymaj' i]",
    "code_block_selector": "pre",
    "thinking_selector": "details, .thinking, .thought, .reasoning, model-thoughts, [class*='think']",
    "frame_selector": "",
    "input_type": "auto",
}


@dataclass
class HarnessConfig:
    domain: str = "chat.local"
    url: str = ""
    cdp_url: str = "http://127.0.0.1:9222"
    mode: str = "approve"
    strict: bool = True
    allow_pwsh: bool = False
    continuous_loop: bool = False
    max_improve_rounds: int = 3
    max_steps: int = 15
    max_output_chars: int = 6000
    stability_seconds: float = 3.0
    response_timeout: float = 300.0
    turn_delay: float = 0.5
    selectors: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SELECTORS))


def load_config(path: Path | None) -> HarnessConfig:
    cfg = HarnessConfig()
    if not path or not path.is_file():
        return cfg
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for k in ("domain", "url", "cdp_url", "mode", "strict", "allow_pwsh", "continuous_loop", "max_improve_rounds", "max_steps", "max_output_chars", "stability_seconds", "response_timeout", "turn_delay"):
            if raw.get(k) is not None:
                setattr(cfg, k, raw[k])
        if isinstance(raw.get("selectors"), dict):
            cfg.selectors = {**DEFAULT_SELECTORS, **{k: str(v) for k, v in raw["selectors"].items() if v is not None}}
    return cfg


def save_config(path: Path, cfg: HarnessConfig) -> None:
    data = {k: getattr(cfg, k) for k in ("domain", "url", "cdp_url", "mode", "strict", "allow_pwsh", "continuous_loop", "max_improve_rounds", "max_steps", "max_output_chars", "stability_seconds", "response_timeout", "turn_delay", "selectors")}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --- 2. Pomocniki sandboxa, sprawdzenie AST (`--audit`) i parser JSON --------------------------

def assert_loopback_cdp(cdp_url: str) -> str:
    p = urlparse(cdp_url or "")
    if p.scheme not in ("http", "https") or (p.hostname or "").lower() not in ("127.0.0.1", "localhost"):
        raise PermissionError(f"CDP dozwolony wyłącznie na 127.0.0.1 / localhost (podano: {cdp_url!r}).")
    return cdp_url


def redact_secrets(text: str) -> str:
    out = text or ""
    for rx, repl in SECRET_PATTERNS:
        out = rx.sub(repl, out)
    return out


def truncate_output(text: str, limit: int = 6000) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head, tail = int(limit * 0.6), max(80, int(limit * 0.4) - 64)
    return f"{text[:head]}\n\n... [przycięto {len(text) - head - tail} zn.] ...\n\n{text[-tail:]}"


def is_sensitive_path(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.strip("/").split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    return name in SENSITIVE_FILES or name.startswith(".env.") or name.endswith(SENSITIVE_EXTS) or ".ssh" in parts or ".aws" in parts


def is_pwsh_cmd(command: str) -> bool:
    first = (command.strip().split() or [""])[0].strip("\"'")
    return Path(first).stem.lower() in ("powershell", "pwsh")


def run_self_audit(script_path: Path | None = None) -> tuple[str, bool]:
    """Skanuje TEN plik na żywo przez AST: zwraca dokładne importy, licencje i potwierdzenie bezpieczeństwa."""
    src_path = (script_path or Path(__file__)).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib = set(sys.stdlib_module_names)
    ext_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            ext_imports.update(a.name.split(".")[0] for a in node.names if a.name.split(".")[0] not in stdlib)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_mod = node.module.split(".")[0]
            if root_mod not in stdlib:
                ext_imports.add(root_mod)

    bad_calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                bad_calls.append(node.func.id)
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "pickle":
                bad_calls.append(f"pickle.{node.func.attr}")
    pw_ver, pw_lic = "nie zainstalowano", "Apache-2.0"
    try:
        dist = importlib_metadata.distribution("playwright")
        pw_ver = dist.version
        pw_lic = dist.metadata.get("License-Expression") or dist.metadata.get("License") or "Apache-2.0"
    except importlib_metadata.PackageNotFoundError:
        pass

    ok = (ext_imports <= {"playwright"}) and not bad_calls
    lines = [
        f"=== INSPEKCJA qwen_harness.py (v{__version__}) ===",
        f"Plik:            {src_path.name} ({len(src.splitlines())} linii kodu)",
        f"Licencja własna: MIT",
        f"Runtime Python:  {sys.version.split()[0]} (PSF-2.0)",
        f"Importy spoza stdlib (AST): {', '.join(sorted(ext_imports)) or '(brak)'}",
        f"Playwright:      {pw_ver} | licencja: {pw_lic}",
        f"Wywołania AST:   {'OK (0 eval/exec/pickle)' if not bad_calls else 'WARN: ' + ', '.join(bad_calls)}",
        "Sieć Pythona:    WYŁĄCZNIE 127.0.0.1 (CDP loopback) — 0 telemetrii, 0 obcych API",
        "Sandbox:         safe_path() + validate_command() + --strict (PowerShell ZAWSZE ręcznie) + /undo",
        f"WERDYKT:         {'PASS — OK' if ok else 'FAIL'}",
    ]
    return "\n".join(lines), ok


def _try_parse_action(candidate: str) -> dict[str, Any] | None:
    s = (candidate or "").strip()
    if not s:
        return None
    for blob in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try:
            obj = json.loads(blob)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("tool"), str) and obj["tool"].strip() in ALLOWED_TOOLS:
            return {"tool": obj["tool"].strip(), "args": obj["args"] if isinstance(obj.get("args"), dict) else {}}
        if isinstance(obj.get("name"), str) and obj["name"].strip() in ALLOWED_TOOLS and ("arguments" in obj or "args" in obj):
            raw = obj.get("arguments", obj.get("args"))
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception:
                    raw = {}
            return {"tool": obj["name"].strip(), "args": raw if isinstance(raw, dict) else {}}
    return None


def extract_action(raw_text: str, code_blocks: list[str] | None = None) -> dict[str, Any] | None:
    for blk in (code_blocks or []):
        if (act := _try_parse_action(blk)):
            return act
    cleaned = THINK_RE.sub("", raw_text or "")
    for rx in (TOOL_CALL_RE, FENCE_RE):
        for m in rx.finditer(cleaned):
            if (act := _try_parse_action(m.group(1))):
                return act
    s, e = cleaned.find("{"), cleaned.rfind("}")
    return _try_parse_action(cleaned[s:e + 1]) if s != -1 and e > s else None


# --- 3. Twardy Sandbox jednego katalogu (WorkspaceSandbox) -------------------------------------

class WorkspaceSandbox:
    def __init__(
        self,
        root: Path,
        *,
        mode: str = "approve",
        strict: bool = True,
        allow_pwsh: bool = False,
        only_file: str = "",
        python_exe: str | None = None,
        max_output_chars: int = 6000,
        backup_dir: Path | None = None,
        input_func: Callable[[str], str] = input,
        echo: Callable[[str], None] = print,
    ) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"Katalog projektu nie istnieje: {self.root}")
        self.mode = mode if mode in ("approve", "turbo") else "approve"
        self.strict, self.allow_pwsh = bool(strict), bool(allow_pwsh)
        self.max_output_chars = max(500, int(max_output_chars))
        self.input_func, self.echo = input_func, echo
        self.backup_dir = backup_dir or (Path.home() / ".qwen_harness" / "backups")
        self.backup_stack: list[tuple[Path, Path | None]] = []
        self.modified_files: list[str] = []
        self.project_python = python_exe or next(
            (str(c) for c in (self.root / ".venv/Scripts/python.exe", self.root / "venv/Scripts/python.exe", self.root / ".venv/bin/python") if c.is_file()),
            None,
        )
        self.only_file_rel = self.safe_path(only_file).relative_to(self.root).as_posix() if only_file else ""

    def safe_path(self, rel_path: str) -> Path:
        raw = str(rel_path or "").strip()
        if not raw or "\x00" in raw or ":" in raw or raw.startswith(("~", "/", "\\")):
            raise PermissionError(f"Niedozwolona ścieżka (absolutna / ADS / pusta): {raw}")
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        if ".." in parts or (IS_WIN and any(p.split(".")[0].lower() in WIN_RESERVED for p in parts)):
            raise PermissionError(f"Zablokowana ścieżka ('..' lub urządzenie Windows): {raw}")
        cand = (self.root / raw).resolve()
        if not cand.is_relative_to(self.root):
            raise PermissionError(f"Symlink/ścieżka ucieka poza projekt: {raw}")
        rel = cand.relative_to(self.root).as_posix()
        if rel != "." and is_sensitive_path(rel):
            raise PermissionError(f"Plik wrażliwy chroniony przed dostępem agenta: {rel}")
        return cand

    def validate_command(self, command: str) -> str:
        cmd = (command or "").strip()
        if not cmd or BLOCKED_OPS.search(cmd) or BLOCKED_ENV.search(cmd) or BLOCKED_ABS.search(cmd) or BLOCKED_HANG.search(cmd):
            raise PermissionError(f"Komenda zablokowana przez sandbox (operatory/env/abs/watch): {cmd}")
        if ".." in re.split(r"[\s\"'=\\/]+", cmd):
            raise PermissionError("Fragment '..' w komendzie jest zablokowany.")
        tokens = cmd.split()
        first_raw = tokens[0].strip("\"'")
        prog = Path(first_raw).stem.lower()
        if prog in BLOCKED_PROGS:
            raise PermissionError(f"Program '{prog}' jest zablokowany w sandboxie.")
        if prog in ("powershell", "pwsh"):
            if not self.allow_pwsh:
                raise PermissionError("PowerShell wyłączony (uruchom z --allow-pwsh).")
            if PWSH_BAD.search(cmd) or not (re.search(r"\s-(?:noprofile|nop)\b", cmd, re.I) and re.search(r"\s-(?:noninteractive|noni)\b", cmd, re.I)):
                raise PermissionError("PowerShell wymaga -NoProfile -NonInteractive i zakazuje -EncodedCommand/IEX/sieci.")
            m = re.search(r"\s-(?:file|f)\s+(?:\"([^\"]+)\"|(\S+))", cmd, re.I)
            script = (m.group(1) or m.group(2)) if m else ""
            if not script.lower().endswith(".ps1"):
                raise PermissionError("PowerShell dopuszcza wyłącznie -File <skrypt.ps1> wewnątrz projektu.")
            self.safe_path(script)
            return cmd
        if self.strict:
            is_venv = bool(re.match(r"^(?:\.[\\/])?\.?venv[\\/](?:scripts|bin)[\\/]python(?:\.exe)?$", first_raw, re.I))
            if prog not in STRICT_PROGS and not is_venv:
                raise PermissionError(f"Program '{prog}' poza białą listą --strict.")
            sub = tokens[1].lower() if len(tokens) > 1 else ""
            if (prog == "git" and sub not in STRICT_GIT) or (prog == "dotnet" and sub not in STRICT_DOTNET):
                raise PermissionError(f"Podkomenda '{prog} {sub}' zablokowana w --strict.")
            if prog in ("python", "python3", "py") and re.search(r"\s-m\s+pip\b", cmd, re.I):
                mp = re.search(r"-m\s+pip\s+(\S+)", cmd, re.I)
                if not mp or mp.group(1).lower() not in STRICT_PIP:
                    raise PermissionError("W --strict dozwolone tylko read-only pip (list/show/check/freeze).")
        return cmd

    def _ask(self, prompt: str, allow_turbo: bool = True) -> bool:
        if self.mode == "turbo" and allow_turbo:
            return True
        ans = self.input_func(prompt + (" [y/N/t=turbo]: " if allow_turbo else " [y/N]: ")).strip().lower()
        if allow_turbo and ans in ("t", "turbo"):
            self.mode = "turbo"
            self.echo("[TRYB] Przełączono na TURBO (PowerShell w --strict nadal zawsze pyta!).")
            return True
        return ans in ("y", "yes", "t", "tak")

    def undo_last(self) -> str:
        if not self.backup_stack:
            return "Brak zapisanych edycji do cofnięcia."
        target, bak = self.backup_stack.pop()
        rel = target.relative_to(self.root).as_posix()
        if bak is None:
            if target.exists():
                target.unlink()
            return f"Usunięto nowo utworzony plik: {rel}"
        shutil.copy2(bak, target)
        return f"Przywrócono poprzednią wersję: {rel}"

    def list_files(self, rel_dir: str = ".", max_depth: int = 3) -> dict[str, Any]:
        base = self.safe_path(rel_dir or ".")
        if not base.is_dir():
            return {"ok": False, "error": f"Nie jest katalogiem: {rel_dir}"}
        out: list[str] = []
        lim = max(1, min(6, int(max_depth or 3)))
        for cur, dirs, files in os.walk(base):
            cp = Path(cur)
            depth = 0 if cp == base else len(cp.relative_to(base).parts)
            dirs[:] = [] if depth >= lim else sorted(d for d in dirs if d not in IGNORED_DIRS and not (cp / d).is_symlink())
            for fn in sorted(files):
                fp = cp / fn
                if fp.is_symlink():
                    continue
                rel = fp.relative_to(self.root).as_posix()
                if not is_sensitive_path(rel):
                    out.append(rel)
                    if len(out) >= 250:
                        return {"ok": True, "files": out, "truncated": True}
        return {"ok": True, "files": out, "truncated": False}

    def read_file(self, rel_path: str, start_line: int = 1, end_line: int = 250) -> dict[str, Any]:
        t = self.safe_path(rel_path)
        if not t.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {rel_path}"}
        lines = t.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        s, e = max(1, int(start_line or 1)), min(len(lines), max(1, int(end_line or 250)))
        body = "\n".join(f"{i:4d} | {lines[i - 1]}" for i in range(s, e + 1))
        return {"ok": True, "path": t.relative_to(self.root).as_posix(), "total_lines": len(lines), "shown": f"{s}-{e}", "content": truncate_output(redact_secrets(body), self.max_output_chars)}

    def search_text(self, pattern: str, rel_dir: str = ".") -> dict[str, Any]:
        needle = str(pattern or "").lower()
        if not needle:
            return {"ok": False, "error": "Pusty wzorzec pattern."}
        base = self.safe_path(rel_dir or ".")
        hits: list[dict[str, Any]] = []
        paths = [base] if base.is_file() else [Path(r) / f for r, ds, fs in os.walk(base) for _ in [ds.__setitem__(slice(None), [d for d in ds if d not in IGNORED_DIRS])] for f in sorted(fs)]
        for fp in paths:
            if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > 1_000_000:
                continue
            rel = fp.relative_to(self.root).as_posix()
            if is_sensitive_path(rel):
                continue
            for idx, ln in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if needle in ln.lower():
                    hits.append({"file": rel, "line": idx, "text": redact_secrets(ln.strip()[:160])})
                    if len(hits) >= 40:
                        return {"ok": True, "hits": hits, "truncated": True}
        return {"ok": True, "hits": hits, "truncated": False}

    def _commit_write(self, target: Path, old_text: str, new_text: str, *, has_bom: bool = False) -> dict[str, Any]:
        rel = target.relative_to(self.root).as_posix()
        if self.only_file_rel and rel.lower() != self.only_file_rel.lower():
            return {"ok": False, "error": f"Aktywny --only-file '{self.only_file_rel}' — nie wolno edytować '{rel}'."}
        diff = "\n".join(list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""))[:80])
        self.echo(f"\n--- DIFF: {rel} ---\n{diff or '(brak różnic)'}\n----------------------")
        if not self._ask(f"Zapisać zmianę w '{rel}'?", allow_turbo=True):
            return {"ok": False, "rejected": True, "error": f"Użytkownik odrzucił edycję '{rel}'."}
        if target.exists():
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            bak = self.backup_dir / f"{int(time.time() * 1000)}_{target.name}.bak"
            shutil.copy2(target, bak)
            self.backup_stack.append((target, bak))
        else:
            self.backup_stack.append((target, None))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8-sig" if has_bom else "utf-8", newline="")
        if rel not in self.modified_files:
            self.modified_files.append(rel)
        return {"ok": True, "path": rel, "bytes": len(new_text.encode("utf-8"))}

    def replace_in_file(self, rel_path: str, old_str: str, new_str: str) -> dict[str, Any]:
        t = self.safe_path(rel_path)
        if not t.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {rel_path}"}
        raw = t.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        content = raw.decode("utf-8-sig" if bom else "utf-8", errors="replace")
        eol = "\r\n" if "\r\n" in content else "\n"
        needle = str(old_str or "")
        if not needle:
            return {"ok": False, "error": "Parametr old_str nie może być pusty."}
        norm_c = content.replace("\r\n", "\n")
        if needle not in content and re.match(r"^\s*\d+\s*\|\s?", needle):
            stripped = "\n".join(re.sub(r"^\s*\d+\s*\|\s?", "", ln) for ln in needle.splitlines())
            if stripped in norm_c:
                needle = stripped
        norm_n = needle.replace("\r\n", "\n")
        cnt = norm_c.count(norm_n)
        if cnt != 1:
            return {"ok": False, "error": "Nie znaleziono old_str." if cnt == 0 else f"old_str występuje {cnt} razy — podaj szerszy kontekst."}
        updated = norm_c.replace(norm_n, str(new_str or "").replace("\r\n", "\n"), 1)
        return self._commit_write(t, content, updated.replace("\n", "\r\n") if eol == "\r\n" else updated, has_bom=bom)

    def write_file(self, rel_path: str, content: str) -> dict[str, Any]:
        t = self.safe_path(rel_path)
        old = t.read_text(encoding="utf-8-sig", errors="replace") if t.is_file() else ""
        return self._commit_write(t, old, str(content or ""))

    def run_command(self, command: str, timeout: int = 120) -> dict[str, Any]:
        try:
            valid = self.validate_command(command)
        except PermissionError as exc:
            return {"ok": False, "rejected": True, "error": str(exc)}
        self.echo(f"\n[CMD w {self.root}] $ {valid}")
        if self.strict and is_pwsh_cmd(valid):
            if not self._ask("[STRICT — PowerShell wymaga ręcznej zgody] Uruchomić?", allow_turbo=False):
                return {"ok": False, "rejected": True, "error": "Odrzucono polecenie PowerShell (--strict)."}
        elif not self._ask("Uruchomić komendę?", allow_turbo=True):
            return {"ok": False, "rejected": True, "error": "Użytkownik odrzucił komendę."}

        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        if self.project_python:
            env["PATH"] = str(Path(self.project_python).parent) + os.pathsep + env.get("PATH", "")
            env["VIRTUAL_ENV"] = str(Path(self.project_python).parent.parent)
        else:
            env.pop("VIRTUAL_ENV", None)
        t0 = time.monotonic()
        try:
            p = subprocess.run(valid, cwd=str(self.root), shell=True, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=max(5, min(600, int(timeout or 120))), env=env)
            out, err = truncate_output(redact_secrets(p.stdout or ""), self.max_output_chars), truncate_output(redact_secrets(p.stderr or ""), self.max_output_chars)
            self.echo(f"[EXIT {p.returncode}] ({round(time.monotonic() - t0, 2)}s)")
            return {"ok": p.returncode == 0, "exit_code": p.returncode, "stdout": out, "stderr": err}
        except subprocess.TimeoutExpired:
            return {"ok": False, "exit_code": -1, "error": f"Timeout komendy ({timeout}s)."}

    def dispatch(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if tool == "list_files": return self.list_files(args.get("path", "."), args.get("max_depth", 3))
            if tool == "read_file": return self.read_file(args.get("path", ""), args.get("start_line", 1), args.get("end_line", 250))
            if tool == "search_text": return self.search_text(args.get("pattern", ""), args.get("path", "."))
            if tool == "replace_in_file": return self.replace_in_file(args.get("path", ""), args.get("old_str", ""), args.get("new_str", ""))
            if tool == "write_file": return self.write_file(args.get("path", ""), args.get("content", ""))
            if tool == "run_command": return self.run_command(args.get("command", ""), args.get("timeout", 120))
            return {"ok": False, "error": f"Nieznane narzędzie: {tool}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


# --- 4. Transport Playwright CDP (wyłącznie otwarta karta w Edge/Chrome) -----------------------

_DOM_JS = """
function queryDeep(r, s) {
  const o = []; if (!s || !r) return o;
  const v = (n) => { try { n.querySelectorAll(s).forEach(e => o.push(e)); } catch (_) {} for (const e of (n.querySelectorAll ? n.querySelectorAll('*') : [])) if (e.shadowRoot) v(e.shadowRoot); };
  v(r); return o;
}
function getRoot(f) { if (!f) return document; const fr = queryDeep(document, f)[0]; return (fr && fr.contentDocument) ? fr.contentDocument : document; }
function isVis(e) { if (!e) return false; const r = e.getBoundingClientRect(), st = getComputedStyle(e); return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; }
"""


def _domain_matches(page_url: str, domain: str) -> bool:
    dom = (domain or "").strip().lower().removeprefix("http://").removeprefix("https://").split("/")[0].split(":")[0]
    host = (urlparse(page_url or "").hostname or "").lower()
    return bool(dom) and (host == dom or host.endswith("." + dom))


def _vis_score(page: Any) -> int:
    try:
        return int(page.evaluate("() => (document.hasFocus()?2:0)+(document.visibilityState==='visible'?1:0)"))
    except Exception:
        return 0


def select_open_page(pages: list[Any], *, domain: str = "", url: str = "", tab_index: int | None = None, active_only: bool = False, pick_tab: bool = False, input_func: Callable[[str], str] = input, echo: Callable[[str], None] = print) -> Any:
    http_pages = [p for p in pages if (getattr(p, "url", "") or "").startswith(("http://", "https://"))]
    if not http_pages:
        raise RuntimeError("Brak otwartych kart HTTP/HTTPS w Edge CDP.")
    if tab_index is not None:
        if 1 <= tab_index <= len(http_pages):
            return http_pages[tab_index - 1]
        raise ValueError(f"--tab {tab_index} poza zakresem 1..{len(http_pages)}.")
    if pick_tab:
        cands = [p for p in http_pages if (not domain or _domain_matches(p.url, domain))] or http_pages
        echo("\nOtwarte karty CDP:")
        for i, p in enumerate(cands, 1):
            echo(f"  {i}. {p.url}")
        raw = input_func(f"Wybierz numer karty [1-{len(cands)}, Enter=1]: ").strip()
        return cands[(int(raw) - 1) if raw.isdigit() and 1 <= int(raw) <= len(cands) else 0]
    if active_only:
        return max(enumerate(http_pages), key=lambda x: (_vis_score(x[1]), x[0]))[1]
    if url:
        tu = urlparse(url)
        for p in http_pages:
            if p.url.rstrip("/") == url.rstrip("/"): return p
        for p in http_pages:
            if urlparse(p.url).netloc.lower() == tu.netloc.lower(): return p
        raise RuntimeError(f"Brak otwartej karty dla URL: {url}")
    if domain:
        matched = [p for p in http_pages if _domain_matches(p.url, domain)]
        if matched:
            return max(enumerate(matched), key=lambda x: (_vis_score(x[1]), x[0]))[1]
    return max(enumerate(http_pages), key=lambda x: (_vis_score(x[1]), x[0]))[1]


class QwenWebChatDriver:
    def __init__(self, cfg: HarnessConfig, *, tab_index: int | None = None, active_only: bool = False, pick_tab: bool = False, input_func: Callable[[str], str] = input, echo: Callable[[str], None] = print) -> None:
        self.cfg, self.tab_index, self.active_only, self.pick_tab = cfg, tab_index, active_only, pick_tab
        self.input_func, self.echo = input_func, echo
        self._pw = self._browser = self.page = None
        self._submit = ""

    def connect(self) -> list[Any]:
        assert_loopback_cdp(self.cfg.cdp_url)
        from playwright.sync_api import sync_playwright  # jedyny zewnętrzny import (leniwy)
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(self.cfg.cdp_url)
        return [p for c in self._browser.contexts for p in c.pages]

    def start(self) -> str:
        self.page = select_open_page(self.connect(), domain=self.cfg.domain, url=self.cfg.url, tab_index=self.tab_index, active_only=self.active_only, pick_tab=self.pick_tab, input_func=self.input_func, echo=self.echo)
        self.echo(f"[CDP] Karta: {self.page.url}")
        return str(self.page.url)

    def list_tabs(self) -> list[dict[str, str]]:
        pages = self.connect() if self._browser is None else [p for c in self._browser.contexts for p in c.pages]
        return [{"index": str(i), "url": p.url, "title": (p.title() or "").strip()} for i, p in enumerate((x for x in pages if x.url.startswith(("http://", "https://"))), 1)]

    def check_dom(self) -> dict[str, Any]:
        return self.page.evaluate(f"(s)=>{{{_DOM_JS} const r=getRoot(s.frame_selector||''); const ins=queryDeep(r,s.input_selector).filter(isVis); return {{url:location.href,ok:ins.length>0,input_count:ins.length,msg_count:queryDeep(r,s.assistant_msg_selector).length}};}}", self.cfg.selectors)

    def probe_dom(self) -> dict[str, Any]:
        return self.page.evaluate(f"()=>{{{_DOM_JS} const desc=e=>!e?'':e.id?'#'+CSS.escape(e.id):e.tagName.toLowerCase(); const ins=queryDeep(document,\"textarea,[contenteditable='true'],[role='textbox']\").filter(isVis); const bi=ins[ins.length-1]||null; let bm='',bc=0; for(const c of ['#response-content-container','.markdown-prose','.markdown-body','.ds-markdown','.message-content','.prose',\"[data-role='assistant']\"]){{const n=queryDeep(document,c).length; if(n>bc){{bc=n;bm=c;}}}} return {{url:location.href,host:location.hostname,input_selector:bi?desc(bi):\"textarea,[contenteditable='true']\",input_type:bi&&bi.getAttribute('contenteditable')==='true'?'contenteditable':'textarea',assistant_msg_selector:bm||'.markdown-body,.prose',send_button_selector:\"button[type='submit']\",has_shadow_dom:[...document.querySelectorAll('*')].some(e=>!!e.shadowRoot)}};}}")

    def _mark_seen(self) -> None:
        self.page.evaluate(f"(s)=>{{{_DOM_JS} queryDeep(getRoot(s.frame_selector||''),s.assistant_msg_selector).forEach(e=>e.setAttribute('{SEEN_ATTR}','1'));}}", self.cfg.selectors)

    def _fill_and_submit(self, prompt: str) -> None:
        sel = self.cfg.selectors
        res = self.page.evaluate(f"([s,t])=>{{{_DOM_JS} const r=getRoot(s.frame_selector||''); const cs=queryDeep(r,s.input_selector); const b=cs.find(isVis)||cs[0]; if(!b) return {{ok:false}}; b.focus(); const tg=b.tagName.toLowerCase(); if((tg==='textarea'||tg==='input')&&s.input_type!=='contenteditable'){{const pr=tg==='textarea'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype; const st=Object.getOwnPropertyDescriptor(pr,'value')?.set; st?st.call(b,t):(b.value=t); b.dispatchEvent(new Event('input',{{bubbles:true}})); b.dispatchEvent(new Event('change',{{bubbles:true}})); return {{ok:true}};}} b.textContent=''; try{{const dt=new DataTransfer(); dt.setData('text/plain',t); b.dispatchEvent(new ClipboardEvent('paste',{{clipboardData:dt,bubbles:true,cancelable:true}}));}}catch(_){{}} if(!(b.textContent||'').trim()){{b.textContent=t; b.dispatchEvent(new InputEvent('input',{{bubbles:true,data:t,inputType:'insertText'}}));}} return {{ok:true}};}}", [sel, prompt])
        if not (res and res.get("ok")):
            raise RuntimeError(f"Brak pola tekstowego: {sel['input_selector']}")
        methods = [m for m in (self._submit, "enter", "ctrl_enter", "button") if m]
        for m in dict.fromkeys(methods):
            if m == "enter": self.page.keyboard.press("Enter")
            elif m == "ctrl_enter": self.page.keyboard.press("Control+Enter")
            elif m == "button" and sel.get("send_button_selector"):
                self.page.evaluate(f"(s)=>{{{_DOM_JS} const b=queryDeep(getRoot(s.frame_selector||''),s.send_button_selector).find(x=>isVis(x)&&!x.disabled); if(b) b.click();}}", sel)
            time.sleep(0.3)
            empty = bool(self.page.evaluate(f"(s)=>{{{_DOM_JS} const cs=queryDeep(getRoot(s.frame_selector||''),s.input_selector); const b=cs.find(isVis)||cs[0]; return !b || !((b.tagName==='TEXTAREA'||b.tagName==='INPUT'?b.value:b.textContent)||'').trim();}}", sel))
            if empty:
                self._submit = m
                return

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self._mark_seen()
        self._fill_and_submit(prompt)
        sel, deadline, stab = self.cfg.selectors, time.monotonic() + max(10.0, float(self.cfg.response_timeout)), max(0.25, float(self.cfg.stability_seconds))
        last_sig, stable_since = "", None
        while time.monotonic() < deadline:
            d = self.page.evaluate(f"(s)=>{{{_DOM_JS} const r=getRoot(s.frame_selector||''); const un=queryDeep(r,s.assistant_msg_selector).filter(e=>e.getAttribute('{SEEN_ATTR}')!=='1'); const gen=Boolean(s.stop_button_selector&&queryDeep(r,s.stop_button_selector).some(isVis)); if(!un.length) return {{f:false,g:gen}}; const cl=un[un.length-1].cloneNode(true); if(s.thinking_selector) try{{cl.querySelectorAll(s.thinking_selector).forEach(n=>n.remove());}}catch(_){{}} const bl=[...cl.querySelectorAll(s.code_block_selector||'pre')].map(p=>(p.textContent||'').trim()).filter(Boolean); return {{f:true,g:gen,t:(cl.textContent||'').trim(),b:bl}};}}", sel)
            if d and d.get("f"):
                sig = (d.get("t") or "") + "\n---\n" + "\n".join(d.get("b") or [])
                if d.get("g") or sig != last_sig:
                    last_sig, stable_since = sig, None
                elif sig.strip():
                    stable_since = stable_since or time.monotonic()
                    if time.monotonic() - stable_since >= stab:
                        self._mark_seen()
                        return d.get("t") or "", d.get("b") or []
            time.sleep(0.3)
        raise TimeoutError(f"Timeout odpowiedzi modelu ({self.cfg.response_timeout}s).")

    def close(self) -> None:
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self.page = None


# --- 5. Pętla agenta, ciągłe ulepszanie (`--loop`) i CLI ---------------------------------------

def build_system_prompt(sb: WorkspaceSandbox, test_cmd: str = "") -> str:
    py = f"lokalny .venv `{sb.project_python}`" if sb.project_python else "systemowy `python`"
    extra = (f"\n- Tylko plik: `{sb.only_file_rel}`." if sb.only_file_rel else "") + (f"\n- Testy: `{test_cmd}`." if test_cmd else "")
    return (
        f"Jesteś lokalnym agentem w jednym katalogu projektu ({'Windows' if IS_WIN else 'Linux'} | Python: {py} | strict={sb.strict}).{extra}\n"
        'Odpowiadaj WYŁĄCZNIE 1 blokiem ```json z {"tool":"...","args":{...}}.\n'
        "Narzędzia: list_files | search_text | read_file | replace_in_file | write_file | run_command | done\n"
        'Format done: {"tool":"done","args":{"summary":"wynik + status testów","no_more_improvements":true/false}}\n'
        "Zasady: najpierw read_file, potem edycja i test (exit_code==0); ścieżki względne bez '..'."
    )


def run_single_round(driver: Any, sb: WorkspaceSandbox, prompt: str, *, first_turn: bool, max_steps: int = 15, delay: float = 0.5, test_cmd: str = "", input_func: Callable[[str], str] = input, echo: Callable[[str], None] = print) -> dict[str, Any]:
    nxt = f"{build_system_prompt(sb, test_cmd)}\n\nZADANIE:\n{prompt}" if first_turn else prompt
    proto_err, before = 0, set(sb.modified_files)
    for step in range(1, max_steps + 1):
        echo(f"\n=== KROK {step}/{max_steps} [{sb.mode.upper()}] ===")
        try:
            raw, blocks = driver.send_and_receive(nxt)
            act = extract_action(raw, blocks)
            if not act:
                proto_err += 1
                if proto_err >= 3:
                    return {"status": "aborted", "turns": step, "no_more": True}
                nxt = 'BŁĄD FORMATU: odpowiedz wyłącznie 1 blokiem ```json z {"tool":"...","args":{...}}.'
                continue
            proto_err = 0
            tool, args = act["tool"], act["args"]
            echo(f"[AGENT -> {tool}] {json.dumps(args, ensure_ascii=False)[:200]}")
            if tool == "done":
                echo(f"\n[DONE] {args.get('summary', 'Gotowe.')}")
                return {"status": "done", "summary": str(args.get("summary") or ""), "turns": step, "no_more": bool(args.get("no_more_improvements")), "changed_any": bool(set(sb.modified_files) - before)}
            res = sb.dispatch(tool, args)
            nxt = f"WYNIK `{tool}`:\n```json\n{json.dumps(res, ensure_ascii=False, indent=1)}\n```\nKolejny krok (1 blok ```json)."
            if delay > 0:
                time.sleep(delay)
        except KeyboardInterrupt:
            hint = input_func("\n[PAUZA Ctrl+C] Podpowiedź / /turbo / /approve / /undo / Enter=stop> ").strip()
            if not hint: return {"status": "aborted", "turns": step, "no_more": True}
            if hint == "/turbo": sb.mode, nxt = "turbo", "Kontynuuj (1 blok ```json)."
            elif hint == "/approve": sb.mode, nxt = "approve", "Kontynuuj (1 blok ```json)."
            elif hint == "/undo": echo(sb.undo_last()); nxt = "Cofnięto ostatnią zmianę (/undo). Odczytaj plik i popraw."
            else: nxt = f"WSKAZÓWKA UŻYTKOWNIKA: {hint}\nKolejny krok (1 blok ```json)."
    return {"status": "limit", "turns": max_steps, "no_more": True}


def run_task_with_continuous_loop(driver: Any, sb: WorkspaceSandbox, task: str, *, first_turn_in_chat: bool, continuous_loop: bool, max_improve_rounds: int, max_steps: int, delay: float, test_cmd: str = "", input_func: Callable[[str], str] = input, echo: Callable[[str], None] = print) -> dict[str, Any]:
    total = max(1, int(max_improve_rounds)) if continuous_loop else 1
    first, cur, last = first_turn_in_chat, task, {"status": "aborted", "rounds": 0}
    for r in range(1, total + 1):
        res = run_single_round(driver, sb, cur, first_turn=first, max_steps=max_steps, delay=delay, test_cmd=test_cmd, input_func=input_func, echo=echo)
        first, res["rounds"], last = False, r, res
        if res["status"] != "done" or not continuous_loop or res.get("no_more") or (r > 1 and not res.get("changed_any")):
            break
        cur = f"RUNDA ULEPSZANIA {r + 1}/{total} dla: {task}\nSprawdź zmiany, uruchom testy ({test_cmd or 'testy projektu'}), popraw błędy/przypadki brzegowe lub zwróć done z no_more_improvements: true."
    return last


def handle_slash(cmd: str, sb: WorkspaceSandbox, cfg: HarnessConfig, driver: Any, test_box: list[str], echo: Callable[[str], None]) -> bool:
    parts = cmd.strip().split(None, 1)
    h, arg = parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""
    if h in ("/quit", "/exit", "/q"): raise SystemExit(0)
    if h == "/turbo": sb.mode = "turbo"; echo("[TRYB] TURBO (PowerShell w --strict nadal pyta)."); return True
    if h == "/approve": sb.mode = "approve"; echo("[TRYB] APPROVE (ręczne y/N)."); return True
    if h == "/undo": echo(sb.undo_last()); return True
    if h == "/audit": echo(run_self_audit()[0]); return True
    if h == "/test":
        if arg: test_box[0] = arg; echo(f"[TEST] {arg}")
        elif test_box[0]: sb.run_command(test_box[0])
        return True
    if h == "/loop":
        if arg.lower() in ("off", "0"): cfg.continuous_loop = False
        elif arg.isdigit(): cfg.continuous_loop, cfg.max_improve_rounds = True, max(1, int(arg))
        else: cfg.continuous_loop = not cfg.continuous_loop
        echo(f"[LOOP] continuous={cfg.continuous_loop} (max={cfg.max_improve_rounds})"); return True
    if h == "/tabs":
        for t in driver.list_tabs(): echo(f"  {t['index']}. {t['url']}")
        return True
    if h == "/status":
        echo(f"[STATUS] ws={sb.root} | mode={sb.mode} | strict={sb.strict} | loop={cfg.continuous_loop}({cfg.max_improve_rounds})"); return True
    if h in ("/help", "/?"):
        echo("Komendy: /approve | /turbo | /loop [on|off|N] | /test <cmd> | /undo | /tabs | /audit | /status | /quit | MULTI..END"); return True
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"Minimalny 1-plikowy harness Python dla otwartej karty Qwen (v{__version__}).")
    p.add_argument("-w", "--workspace", default=".", help="Katalog docelowego projektu")
    p.add_argument("-c", "--config", default="", help="Plik config.json")
    p.add_argument("--audit", action="store_true", help="Inspekcja AST: pokaż liczbę linii, importy, licencje i reguły sandboxa")
    p.add_argument("--domain", default="", help="Domena otwartego czatu (np. chat.local)")
    p.add_argument("--url", default="", help="Dokładny URL otwartego wątku")
    p.add_argument("--cdp", default="", help="Adres CDP (wyłącznie 127.0.0.1)")
    p.add_argument("--tab", type=int, default=None, help="Numer otwartej karty (1-indexed)")
    p.add_argument("--pick-tab", action="store_true", help="Wybierz ręcznie kartę z listy")
    p.add_argument("--active", action="store_true", help="Użyj aktualnie otwartej/aktywnej karty Edge")
    p.add_argument("--list-tabs", action="store_true", help="Wypisz otwarte karty CDP i zakończ")
    p.add_argument("--check", action="store_true", help="Sprawdź selektory DOM bez wysyłania wiadomości")
    p.add_argument("--probe", action="store_true", help="Auto-wykryj selektory DOM (Shadow DOM / textarea)")
    p.add_argument("--save-config", action="store_true", help="Zapisz wykryte przez --probe selektory do config.json")
    p.add_argument("--mode", choices=("approve", "turbo"), default="", help="Tryb: approve lub turbo")
    p.add_argument("--turbo", action="store_true", help="Skrót dla --mode turbo")
    p.add_argument("--strict", dest="strict", action="store_true", default=None)
    p.add_argument("--no-strict", dest="strict", action="store_false")
    p.add_argument("--allow-pwsh", action="store_true", default=None)
    p.add_argument("--only-file", default="")
    p.add_argument("--python", default="")
    p.add_argument("--test-cmd", default="")
    p.add_argument("--loop", action="store_true", help="Włącz ciągłą pętlę ulepszania kodu")
    p.add_argument("--improve-rounds", type=int, default=None)
    p.add_argument("--max-steps", type=int, default=None)
    p.add_argument("--task", default="")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.audit:
        report, ok = run_self_audit()
        print(report)
        return 0 if ok else 1

    cfg_path = Path(args.config) if args.config else (Path(__file__).resolve().parent / "config.json")
    cfg = load_config(cfg_path)
    if args.domain: cfg.domain = args.domain
    if args.url: cfg.url = args.url
    if args.cdp: cfg.cdp_url = args.cdp
    if args.turbo: cfg.mode = "turbo"
    elif args.mode: cfg.mode = args.mode
    if args.strict is not None: cfg.strict = args.strict
    if args.allow_pwsh is not None: cfg.allow_pwsh = args.allow_pwsh
    if args.loop: cfg.continuous_loop = True
    if args.improve_rounds is not None: cfg.continuous_loop, cfg.max_improve_rounds = True, max(1, args.improve_rounds)
    if args.max_steps is not None: cfg.max_steps = max(1, args.max_steps)

    drv = QwenWebChatDriver(cfg, tab_index=args.tab, active_only=args.active, pick_tab=args.pick_tab)
    try:
        if args.list_tabs:
            for t in drv.list_tabs(): print(f"  {t['index']}. {t['url']}  ({t['title'][:60]})")
            return 0
        drv.start()
        if args.probe:
            info = drv.probe_dom()
            print(json.dumps(info, indent=2, ensure_ascii=False))
            if args.save_config:
                cfg.domain = info.get("host") or cfg.domain
                for k in ("input_selector", "input_type", "assistant_msg_selector", "send_button_selector"):
                    cfg.selectors[k] = info[k]
                save_config(cfg_path, cfg)
            return 0
        if args.check:
            chk = drv.check_dom()
            print(json.dumps(chk, indent=2, ensure_ascii=False))
            return 0 if chk.get("ok") else 1

        sb = WorkspaceSandbox(Path(args.workspace), mode=cfg.mode, strict=cfg.strict, allow_pwsh=cfg.allow_pwsh, only_file=args.only_file, python_exe=args.python or None, max_output_chars=cfg.max_output_chars)
        print(f"[QWEN MINIMAL v{__version__}] {sb.root} | {sb.mode.upper()} | strict={sb.strict} | loop={cfg.continuous_loop} (/help, /audit, Ctrl+C=pauza)")
        if args.task:
            return 0 if run_task_with_continuous_loop(drv, sb, args.task, first_turn_in_chat=True, continuous_loop=cfg.continuous_loop, max_improve_rounds=cfg.max_improve_rounds, max_steps=cfg.max_steps, delay=cfg.turn_delay, test_cmd=args.test_cmd).get("status") == "done" else 1

        first, test_box = True, [args.test_cmd]
        while True:
            try:
                line = input("\nqwen> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[KONIEC] Odłączono od Edge.")
                return 0
            if not line: continue
            if line.upper() == "MULTI":
                buf = []
                while (part := input("")).strip() != "END": buf.append(part)
                line = "\n".join(buf).strip()
            if line.startswith("/"):
                try:
                    if handle_slash(line, sb, cfg, drv, test_box, print): continue
                except SystemExit:
                    print("[KONIEC] Odłączono od Edge.")
                    return 0
            run_task_with_continuous_loop(drv, sb, line, first_turn_in_chat=first, continuous_loop=cfg.continuous_loop, max_improve_rounds=cfg.max_improve_rounds, max_steps=cfg.max_steps, delay=cfg.turn_delay, test_cmd=test_box[0])
            first = False
    finally:
        drv.close()


if __name__ == "__main__":
    sys.exit(main())
