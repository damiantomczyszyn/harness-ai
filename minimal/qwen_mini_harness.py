#!/usr/bin/env python3
"""qwen_mini_harness.py — Minimalna, samodzielna (1 plik, 1 czat) wersja harness-ai dla Qwena / web-chatów.

Dwa jawne tryby pracy:
  * --mode approve (DOMYŚLNY) — pokazuje diff / komendę i pyta [y/N/t=turbo] przed KAŻDĄ akcją.
  * --mode turbo   (--turbo)  — automatycznie zatwierdza edycje i bezpieczne komendy w sandboxie.

Zależności: WYŁĄCZNIE biblioteka standardowa Pythona + playwright (Apache-2.0). Zero telemetrii.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

MINI_VERSION = "4.4.0-mini"
IS_WINDOWS = os.name == "nt"
SEEN_ATTR = "data-mini-seen"

IGNORED_DIRS = {".git", ".venv", "venv", "env", "__pycache__", "node_modules", "dist", "build", "bin", "obj", ".vs"}
WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
SENSITIVE_FILES = {".env", "secrets.json", "credentials.json", "id_rsa", "id_ed25519"}
SENSITIVE_EXTS = {".pem", ".key", ".pfx", ".p12", ".kdbx"}

BUILTIN_PROFILES: dict[str, dict[str, Any]] = {
    "qwen": {
        "url": "", "input_selector": "textarea, [contenteditable='true'], [role='textbox']",
        "send_button_selector": "button[type='submit'], button[aria-label*='Send' i], button[aria-label*='Wyślij' i]",
        "assistant_msg_selector": ".markdown-body, .message-content, .prose, [data-role='assistant']",
        "stop_button_selector": "button[aria-label*='Stop' i], button[aria-label*='Zatrzymaj' i]",
        "thinking_selector": "details, .thinking, .thought, .reasoning, [class*='think']",
        "input_type": "auto", "stability_seconds": 3.5, "max_output_chars": 6000,
    },
    "deepseek": {
        "url": "https://chat.deepseek.com", "input_selector": "textarea",
        "assistant_msg_selector": ".ds-markdown", "thinking_selector": ".ds-think-content, [class*='think']",
        "input_type": "textarea", "stability_seconds": 3.0, "max_output_chars": 8000,
    },
    "gemini": {
        "url": "https://gemini.google.com/app",
        "input_selector": "div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], [role='textbox']",
        "send_button_selector": "button[aria-label*='Send' i], button[aria-label*='Wyślij' i]",
        "assistant_msg_selector": "message-content .markdown, .model-response-text",
        "stop_button_selector": "button[aria-label*='Stop' i], button[aria-label*='Zatrzymaj' i]",
        "thinking_selector": "model-thoughts, .thoughts-container, details",
        "input_type": "contenteditable", "stability_seconds": 3.0, "max_output_chars": 8000,
    },
    "openwebui": {
        "url": "http://127.0.0.1:3000", "input_selector": "#chat-input, div[contenteditable='true'], textarea",
        "send_button_selector": "#send-message-button, button[type='submit']",
        "assistant_msg_selector": "#response-content-container, .markdown-prose, .prose",
        "stop_button_selector": "button[aria-label*='Stop' i]",
        "thinking_selector": "details, .thinking, [class*='thought']",
        "input_type": "auto", "stability_seconds": 3.0, "max_output_chars": 6000,
    },
}

# ==============================================================================
# 1. BEZPIECZEŃSTWO: SANDBOX ŚCIEŻEK, KOMEND I REDAKCJA SEKRETÓW
# ==============================================================================

_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{10,4000}?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED:PRIVATE_KEY]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}"), r"\1[REDACTED:TOKEN]"),
    (re.compile(r"(?i)((?:password|pwd|api[_-]?key|secret[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*['\"]?)([^\s'\"`,;{}]{8,})"), r"\1[REDACTED]"),
)
_BLOCKED_SHELL_OPS = re.compile(r"(&|\||;|>|<|`|\$\(|\^|\r|\n)")
_BLOCKED_ENV_VARS = re.compile(r"(%[A-Za-z_][A-Za-z0-9_]*%|\$[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}|\$env:[A-Za-z_][A-Za-z0-9_]*)", re.I)
_BLOCKED_EXTERNAL_ABS = re.compile(r"(?:^|[\s\"'=])(?:[A-Za-z]:[\\/]|\\\\|/(?:etc|usr|bin|var|home|root|tmp|opt|proc|sys|dev)\b|~(?:[\\/]|$))")
_BLOCKED_PROGS = {
    "cd", "pushd", "popd", "cmd", "bash", "sh", "zsh", "wsl", "powershell_ise", "reg", "regedit",
    "schtasks", "sc", "net", "netsh", "icacls", "takeown", "diskpart", "format", "shutdown", "wmic",
    "certutil", "bitsadmin", "cscript", "wscript", "mshta", "rundll32", "regsvr32", "curl", "wget",
}
_BLOCKED_HANGING = re.compile(r"(?i)\b(?:runserver|dotnet\s+watch|npm\s+start|flask\s+run|vite(?:\s+dev)?|live-server|http-server)\b|--watch\b")
_PWSH_FORBIDDEN = re.compile(r"(?i)(?:-(?:enc|encodedcommand|ec)\b|\b(?:iex|invoke-expression|invoke-webrequest|iwr|invoke-restmethod|irm|downloadstring|downloadfile|start-process|set-executionpolicy|add-type|net\.webclient)\b)")
_STRICT_PROGS = {"python", "python3", "py", "pytest", "dotnet", "node", "npm", "npx", "git", "dir", "ls"}
_STRICT_GIT_SUBS = {"status", "diff", "log", "show", "branch", "rev-parse", "ls-files"}
_STRICT_DOTNET_SUBS = {"build", "test", "run", "restore", "clean", "--version", "--info"}


def redact_secrets(text: str) -> str:
    cur = text or ""
    for rx, repl in _SECRET_PATTERNS:
        cur = rx.sub(repl, cur)
    return cur


def truncate_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = max(80, limit - head - 60)
    return f"{text[:head]}\n\n... [przycięto {len(text) - head - tail} zn.] ...\n\n{text[-tail:]}"


def is_sensitive_path(rel_path: str) -> bool:
    parts = [p.lower() for p in rel_path.replace("\\", "/").strip("/").split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    return name in SENSITIVE_FILES or name.startswith(".env.") or any(name.endswith(e) for e in SENSITIVE_EXTS) or ".ssh" in parts or ".aws" in parts


def detect_project_python(root: Path, explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"Podany --python nie istnieje: {p}")
        return p
    for rel in (".venv/Scripts/python.exe", "venv/Scripts/python.exe", ".venv/bin/python", "venv/bin/python"):
        if (root / rel).is_file():
            return (root / rel).resolve()
    return None


def build_subprocess_env(project_python: Path | None) -> dict[str, str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    harness_dir = str(Path(sys.executable).resolve().parent).lower()
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p and p.rstrip("\\/").lower() != harness_dir]
    if project_python is not None:
        parts.insert(0, str(project_python.parent))
        env["VIRTUAL_ENV"] = str(project_python.parent.parent)
    else:
        env.pop("VIRTUAL_ENV", None)
    env["PATH"] = os.pathsep.join(parts)
    return env


class MiniSandbox:
    """Minimalny, twardy sandbox jednego katalogu projektu z trybem `approve` lub `turbo`."""

    def __init__(
        self, root: Path, mode: str = "approve", strict: bool = False, allow_pwsh: bool = False,
        python: str | None = None, max_output_chars: int = 6000,
        only_file: str = "", proposal_file: Path | None = None,
        input_func: Callable[[str], str] = input, echo: Callable[..., None] = print,
    ) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError(f"Katalog projektu nie istnieje: {self.root}")
        if mode not in {"approve", "turbo"}:
            raise ValueError(f"Nieznany tryb '{mode}' — użyj 'approve' lub 'turbo'.")
        self.mode, self.strict, self.allow_pwsh = mode, bool(strict), bool(allow_pwsh)
        self.project_python = detect_project_python(self.root, python)
        self.max_output_chars = max(500, int(max_output_chars))
        self.only_file_rel = self.safe_path(only_file).relative_to(self.root).as_posix() if str(only_file or "").strip() else ""
        self.proposal_file = Path(proposal_file) if proposal_file is not None else None
        self._proposals: dict[str, dict[str, Any]] = {}
        self.input_func, self.echo = input_func, echo
        self.modified_files: list[str] = []

    def safe_path(self, rel_path: str) -> Path:
        raw = str(rel_path or "").strip()
        if not raw or "\x00" in raw or ":" in raw:
            raise PermissionError(f"Niepoprawna ścieżka (pusta, NUL lub NTFS ADS): {raw}")
        p_raw = Path(raw)
        if p_raw.is_absolute() or raw.startswith(("~", "\\", "/")) or ".." in p_raw.parts:
            raise PermissionError(f"Ścieżka wykracza poza projekt: {raw}")
        if any(part.split(".", 1)[0].lower() in WINDOWS_RESERVED for part in p_raw.parts):
            raise PermissionError(f"Zastrzeżona nazwa urządzenia Windows: {raw}")
        resolved = (self.root / p_raw).resolve()
        if not resolved.is_relative_to(self.root):
            raise PermissionError(f"Ścieżka ucieka poza projekt (symlink?): {raw}")
        rel_norm = resolved.relative_to(self.root).as_posix()
        if rel_norm != "." and is_sensitive_path(rel_norm):
            raise PermissionError(f"Plik wrażliwy jest chroniony przed dostępem agenta: {rel_norm}")
        return resolved

    def validate_command(self, command: str) -> None:
        cmd = (command or "").strip()
        if not cmd:
            raise PermissionError("Pusta komenda.")
        for rx, msg in (
            (_BLOCKED_SHELL_OPS, "Operatory powłoki (& | ; > < ` $() ^ nowa linia) są zablokowane."),
            (_BLOCKED_ENV_VARS, "Zmienne środowiskowe (%VAR%, $VAR, $env:) są zablokowane."),
            (_BLOCKED_EXTERNAL_ABS, "Ścieżki absolutne w komendzie są zablokowane."),
            (_BLOCKED_HANGING, "Komendy serwerowe / tryby watch są zablokowane."),
        ):
            if rx.search(cmd):
                raise PermissionError(msg)
        if ".." in re.split(r"[\s\"'=\\/]+", cmd):
            raise PermissionError("Fragment '..' w komendzie jest zablokowany.")

        first = cmd.split()[0].strip("\"'")
        prog = Path(first).stem.lower()
        if prog in _BLOCKED_PROGS:
            raise PermissionError(f"Program '{prog}' jest zablokowany w sandboxie.")
        if prog in {"powershell", "pwsh"}:
            if not self.allow_pwsh:
                raise PermissionError("PowerShell jest zablokowany (dodaj --allow-pwsh dla projektów .ps1).")
            if _PWSH_FORBIDDEN.search(cmd):
                raise PermissionError("Niedozwolona flaga/komenda PowerShell (-EncodedCommand/IEX/sieć/Bypass).")
            if not (re.search(r"(?i)\s-(?:noprofile|nop)\b", cmd) and re.search(r"(?i)\s-(?:noninteractive|noni)\b", cmd)):
                raise PermissionError("PowerShell wymaga flag -NoProfile -NonInteractive.")
            m_file = re.search(r'(?i)\s-(?:file|f)\s+(?:"([^"]+)"|(\S+))', cmd)
            if not m_file or not (m_file.group(1) or m_file.group(2)).lower().endswith(".ps1"):
                raise PermissionError("PowerShell dopuszcza wyłącznie -File <skrypt.ps1> wewnątrz projektu.")
            self.safe_path(m_file.group(1) or m_file.group(2))
            return
        if self.strict:
            is_venv_py = bool(re.match(r"(?i)^(?:\.[\\/])?\.?venv[\\/](?:scripts|bin)[\\/]python(?:\.exe)?$", first))
            if prog not in _STRICT_PROGS and not is_venv_py:
                raise PermissionError(f"Program '{prog}' nie znajduje się na liście --strict.")
            sub = cmd.split()[1].lower() if len(cmd.split()) > 1 else ""
            if prog == "git" and sub not in _STRICT_GIT_SUBS:
                raise PermissionError(f"Podkomenda 'git {sub}' jest zablokowana w --strict.")
            if prog == "dotnet" and sub not in _STRICT_DOTNET_SUBS:
                raise PermissionError(f"Podkomenda 'dotnet {sub}' jest zablokowana w --strict.")

    def _ask_approval(self, kind: str, description: str) -> bool:
        if self.mode == "turbo":
            return True
        ans = self.input_func(f"[ZATWIERDŹ {kind}] {description} [y/N/t=turbo]: ").strip().lower()
        if ans in {"t", "turbo"}:
            self.mode = "turbo"
            self.echo("[TRYB] Przełączono na TURBO (kolejne bezpieczne edycje i komendy będą automatyczne).")
            return True
        return ans in {"y", "yes", "tak"}

    def list_files(self, path: str = ".", max_depth: int = 3) -> dict[str, Any]:
        base = self.safe_path(path)
        if not base.is_dir():
            return {"ok": False, "error": f"Nie jest katalogiem: {path}"}
        out: list[str] = []
        depth_lim = max(1, min(6, int(max_depth or 3)))
        for cur, dirs, files in os.walk(base):
            depth = len(Path(cur).relative_to(base).parts)
            dirs[:] = [] if depth >= depth_lim else sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".git"))
            for fname in sorted(files):
                rel = (Path(cur) / fname).relative_to(self.root).as_posix()
                if not is_sensitive_path(rel):
                    out.append(rel)
                if len(out) >= 200:
                    return {"ok": True, "files": out, "truncated": True}
        return {"ok": True, "files": out, "truncated": False}

    def read_file(self, path: str, start_line: int = 1, end_line: int = 250) -> dict[str, Any]:
        target = self.safe_path(path)
        if not target.is_file():
            return {"ok": False, "error": f"Plik nie istnieje: {path}"}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s, e = max(1, int(start_line or 1)), min(len(lines), max(1, int(end_line or 250)))
        body = truncate_text(redact_secrets("\n".join(f"{i:4d} | {lines[i - 1]}" for i in range(s, e + 1))), self.max_output_chars)
        return {"ok": True, "path": target.relative_to(self.root).as_posix(), "total_lines": len(lines), "content": body}

    def _apply_edit(self, target: Path, old_text: str, new_text: str) -> dict[str, Any]:
        rel = target.relative_to(self.root).as_posix()
        if self.only_file_rel and rel.lower() != self.only_file_rel.lower():
            return {"ok": False, "error": f"Odmowa zapisu: aktywny --only-file '{self.only_file_rel}', nie wolno zmieniać '{rel}'."}
        diff_txt = "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True), f"a/{rel}", f"b/{rel}")) or "(brak różnic)"
        self.echo(f"\n--- DIFF: {rel} ---\n{truncate_text(diff_txt, 2500)}-------------------")
        if self.proposal_file is not None:
            self._proposals[rel] = {"path": rel, "abs_path": str(target), "original": old_text, "updated": new_text, "diff": diff_txt, "tool": "mini_edit", "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
            self.proposal_file.parent.mkdir(parents=True, exist_ok=True)
            self.proposal_file.write_text(json.dumps({"workspace": str(self.root), "only_file": self.only_file_rel, "proposals": list(self._proposals.values())}, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"ok": True, "dry_run": True, "path": rel, "message": "Zapisano propozycję zmiany do podglądu w VS Code (plik na dysku nietknięty)."}
        if not self._ask_approval("EDYCJĘ", f"Zapisać zmiany w '{rel}'?"):
            return {"ok": False, "rejected": True, "error": f"Użytkownik odrzucił edycję pliku '{rel}'."}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8")
        if rel not in self.modified_files:
            self.modified_files.append(rel)
        return {"ok": True, "path": rel, "bytes": len(new_text.encode("utf-8"))}

    def replace_in_file(self, path: str, old_str: str, new_str: str) -> dict[str, Any]:
        target = self.safe_path(path)
        if not target.is_file() or not str(old_str or ""):
            return {"ok": False, "error": f"Brak pliku lub pusty old_str: {path}"}
        old_s, content = str(old_str), target.read_text(encoding="utf-8", errors="replace")
        if old_s not in content and re.match(r"^\s*\d+\s*\|\s?", old_s):
            stripped = "\n".join(re.sub(r"^\s*\d+\s*\|\s?", "", ln) for ln in old_s.splitlines())
            if stripped in content:
                old_s = stripped
        if content.count(old_s) != 1:
            return {"ok": False, "error": f"Fragment old_str występuje {content.count(old_s)} razy (wymagane dokładnie 1)."}
        return self._apply_edit(target, content, content.replace(old_s, str(new_str), 1))

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        target = self.safe_path(path)
        return self._apply_edit(target, target.read_text(encoding="utf-8", errors="replace") if target.is_file() else "", str(content))

    def run_command(self, command: str, timeout: int = 120) -> dict[str, Any]:
        self.validate_command(command)
        t_lim = max(5, min(300, int(timeout or 120)))
        self.echo(f"\n[CMD w {self.root}] $ {command}")
        prog = Path(command.strip().split()[0].strip("\"'")).stem.lower()
        if self.strict and prog in {"powershell", "pwsh"}:
            ans = self.input_func(f"[STRICT — PowerShell wymaga ręcznej zgody] Uruchomić `{command}`? [y/N]: ").strip().lower()
            if ans not in {"y", "yes", "tak"}:
                return {"ok": False, "rejected": True, "error": "Użytkownik odrzucił polecenie PowerShell (polityka strict)."}
        elif not self._ask_approval("KOMENDĘ", f"Uruchomić `{command}`?"):
            return {"ok": False, "rejected": True, "error": "Użytkownik odrzucił wykonanie komendy."}
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                command, cwd=str(self.root), shell=True, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=t_lim, env=build_subprocess_env(self.project_python),
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "exit_code": -1, "error": f"Przekroczono timeout {t_lim}s."}
        dur = round(time.monotonic() - t0, 2)
        stdout, stderr = truncate_text(redact_secrets(proc.stdout or ""), self.max_output_chars), truncate_text(redact_secrets(proc.stderr or ""), self.max_output_chars)
        self.echo(f"[EXIT {proc.returncode}] ({dur}s)")
        if stdout.strip():
            self.echo(stdout.rstrip())
        if stderr.strip():
            self.echo(f"[STDERR]\n{stderr.rstrip()}")
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "duration_s": dur, "stdout": stdout, "stderr": stderr}

    def dispatch(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if tool == "list_files":
                return self.list_files(args.get("path", "."), args.get("max_depth", 3))
            if tool == "read_file":
                return self.read_file(args.get("path", ""), args.get("start_line", 1), args.get("end_line", 250))
            if tool == "replace_in_file":
                return self.replace_in_file(args.get("path", ""), args.get("old_str", ""), args.get("new_str", ""))
            if tool == "write_file":
                return self.write_file(args.get("path", ""), args.get("content", ""))
            if tool == "run_command":
                return self.run_command(args.get("command", ""), args.get("timeout", 120))
            return {"ok": False, "error": f"Nieznane narzędzie: {tool}"}
        except (PermissionError, ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}


# ==============================================================================
# 2. PROTOKÓŁ JSON / <tool_call> I PROMPT SYSTEMOWY (KOMPAKTOWY POD QWENA)
# ==============================================================================

MINI_SYSTEM_PROMPT = """Jesteś lokalnym agentem programistycznym wewnątrz jednego katalogu projektu.
Środowisko: {os_info} | Tryb: {mode_info}
NARZĘDZIA (wyłącznie 1 blok ```json z {{"tool":"...","args":{{...}}}} na odpowiedź):
1. list_files      {{"path": ".", "max_depth": 3}}
2. read_file       {{"path": "plik", "start_line": 1, "end_line": 250}}
3. replace_in_file {{"path": "plik", "old_str": "unikalny fragment", "new_str": "nowy fragment"}}
4. write_file      {{"path": "plik", "content": "pełna treść"}}
5. run_command     {{"command": "python -m unittest discover -v", "timeout": 120}}
6. done            {{"summary": "co zrobiono i wynik końcowych testów"}}
ZASADY: ścieżki względne bez '..'; przed edycją odczytaj plik; po zmianie uruchom testy i sprawdź exit_code == 0; zero tekstu poza blokiem ```json.
"""

_THINK_RX = re.compile(r"(?is)<(?:think|thought|reasoning)>[\s\S]*?</(?:think|thought|reasoning)>")
_FENCE_RX = re.compile(r"```(?:json|JSON)?\s*\r?\n([\s\S]*?)```")
_TOOL_CALL_RX = re.compile(r"(?is)<tool_call>\s*([\s\S]*?)\s*</tool_call>")


def _try_parse_action(candidate: str) -> dict[str, Any] | None:
    s = (candidate or "").strip()
    if not s:
        return None
    for blob in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try:
            obj = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("tool"), str):
            return {"tool": obj["tool"].strip(), "args": obj.get("args") if isinstance(obj.get("args"), dict) else {}}
        if isinstance(obj.get("name"), str) and ("arguments" in obj or "args" in obj):
            raw_a = obj.get("arguments", obj.get("args"))
            if isinstance(raw_a, str):
                try:
                    raw_a = json.loads(raw_a)
                except json.JSONDecodeError:
                    raw_a = {}
            return {"tool": obj["name"].strip(), "args": raw_a if isinstance(raw_a, dict) else {}}
    return None


def extract_action(raw_text: str, code_blocks: list[str] | None = None) -> dict[str, Any] | None:
    for block in (code_blocks or []):
        act = _try_parse_action(block)
        if act:
            return act
    cleaned = _THINK_RX.sub("", raw_text or "")
    for rx in (_TOOL_CALL_RX, _FENCE_RX):
        for m in rx.finditer(cleaned):
            act = _try_parse_action(m.group(1))
            if act:
                return act
    start, end = cleaned.find("{"), cleaned.rfind("}")
    return _try_parse_action(cleaned[start:end + 1]) if (start != -1 and end > start) else None


# ==============================================================================
# 3. MINIMALNY TRANSPORT CDP (PLAYWRIGHT, SHADOW DOM, THINKING, <pre>)
# ==============================================================================

_EXTRACT_DOM_JS = r"""({ msgSel, codeSel, thinkSel, seenAttr }) => {
  const out = [];
  const visit = (n) => {
    try { n.querySelectorAll(msgSel).forEach((el) => out.push(el)); } catch (_) {}
    for (const el of (n.querySelectorAll ? n.querySelectorAll('*') : [])) if (el.shadowRoot) visit(el.shadowRoot);
  };
  if (msgSel) visit(document);
  const unseen = out.filter((el) => el.getAttribute(seenAttr) !== '1');
  if (!unseen.length) return { found: false, text: '', blocks: [] };
  const clone = unseen[unseen.length - 1].cloneNode(true);
  if (thinkSel) { try { clone.querySelectorAll(thinkSel).forEach((n) => n.remove()); } catch (_) {} }
  const blocks = [];
  if (codeSel) { try { clone.querySelectorAll(codeSel).forEach((p) => { const t = (p.textContent || '').trim(); if (t) blocks.push(t); }); } catch (_) {} }
  return { found: true, text: (clone.textContent || '').trim(), blocks };
}"""

_MARK_SEEN_JS = r"""({ msgSel, seenAttr }) => {
  const visit = (n) => {
    try { n.querySelectorAll(msgSel).forEach((el) => el.setAttribute(seenAttr, '1')); } catch (_) {}
    for (const el of (n.querySelectorAll ? n.querySelectorAll('*') : [])) if (el.shadowRoot) visit(el.shadowRoot);
  };
  if (msgSel) visit(document);
}"""


@dataclass
class MiniChatConfig:
    name: str
    url: str = ""
    input_selector: str = "textarea, [contenteditable='true'], [role='textbox']"
    assistant_msg_selector: str = ""
    send_button_selector: str = ""
    stop_button_selector: str = ""
    code_block_selector: str = "pre"
    thinking_selector: str = "details, .thinking, .thought"
    frame_selector: str = ""
    input_type: str = "auto"
    stability_seconds: float = 3.0
    response_timeout: float = 300.0
    max_output_chars: int = 6000


def load_mini_config(args: argparse.Namespace) -> MiniChatConfig:
    data: dict[str, Any] = dict(BUILTIN_PROFILES.get(args.profile, BUILTIN_PROFILES["qwen"]))
    if args.profiles_file and Path(args.profiles_file).is_file():
        raw = json.loads(Path(args.profiles_file).read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and isinstance(raw.get(args.profile), dict):
            data.update({k: v for k, v in raw[args.profile].items() if not k.startswith("_")})
    cli_map = {
        "url": "url", "input_sel": "input_selector", "msg_sel": "assistant_msg_selector",
        "send_sel": "send_button_selector", "stop_sel": "stop_button_selector", "code_sel": "code_block_selector",
        "thinking_sel": "thinking_selector", "frame_sel": "frame_selector", "input_type": "input_type",
        "stability": "stability_seconds", "timeout": "response_timeout", "max_output_chars": "max_output_chars",
    }
    for cli_k, cfg_k in cli_map.items():
        val = getattr(args, cli_k, None)
        if val is not None:
            data[cfg_k] = val
    valid = {f.name: f.default for f in fields(MiniChatConfig) if f.name != "name"}
    return MiniChatConfig(name=args.profile, **{k: data.get(k, d) for k, d in valid.items()})


class MiniWebChatDriver:
    """Minimalny sterownik Playwright CDP (nie zamyka przeglądarki, obsługuje Shadow DOM i iframe)."""

    def __init__(self, cfg: MiniChatConfig, cdp_url: str = "http://127.0.0.1:9222", echo: Callable[..., None] = print) -> None:
        self.cfg, self.cdp_url, self.echo = cfg, cdp_url, echo
        self._pw: Any = None
        self.page: Any = None

    def _root(self) -> Any:
        if self.cfg.frame_selector:
            el = self.page.locator(self.cfg.frame_selector).first.element_handle(timeout=5000)
            frame = el.content_frame() if el else None
            if frame is not None:
                return frame
        return self.page

    def start(self, wait_for_user: bool = True) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
        except Exception as exc:
            self._pw.stop()
            self._pw = None
            raise RuntimeError(f"Brak połączenia CDP ({self.cdp_url}): {exc}\nUruchom Edge z --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --user-data-dir=...") from exc

        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        tp = urlsplit(self.cfg.url) if self.cfg.url else None
        t_host, t_path = (tp.netloc.lower(), (tp.path or "").rstrip("/")) if tp else ("", "")
        chosen = None
        for p in ctx.pages:
            pp = urlsplit(p.url)
            if t_host and pp.netloc.lower() == t_host:
                p_path = (pp.path or "").rstrip("/")
                if not t_path or p_path == t_path or p_path.startswith(t_path + "/"):
                    chosen = p
                    break
        if chosen is None:
            if self.cfg.url:
                chosen = ctx.new_page()
                chosen.goto(self.cfg.url, wait_until="domcontentloaded")
            elif ctx.pages:
                chosen = ctx.pages[-1]
            else:
                raise RuntimeError("Brak otwartych kart oraz brak --url.")
        self.page = chosen
        self.page.bring_to_front()
        self.echo(f"[CDP] Połączono z kartą: {self.page.url}")
        if wait_for_user:
            input("\n>>> Upewnij się, że czat (np. Qwen) jest zalogowany i gotowy, potem naciśnij ENTER...")

    def check_dom(self) -> dict[str, Any]:
        root = self._root()
        ic = root.locator(self.cfg.input_selector).count()
        mc = root.locator(self.cfg.assistant_msg_selector).count() if self.cfg.assistant_msg_selector else 0
        return {"url": self.page.url, "input_count": ic, "msg_count": mc, "ok": ic > 0}

    def _is_generating(self) -> bool:
        if not self.cfg.stop_button_selector:
            return False
        try:
            loc = self._root().locator(self.cfg.stop_button_selector)
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:
            return False

    def _submit(self, box: Any, text: str) -> None:
        tag = (box.evaluate("el => el.tagName.toLowerCase()") or "").lower()
        is_ce = self.cfg.input_type == "contenteditable" or (self.cfg.input_type == "auto" and tag not in {"textarea", "input"})
        box.click()
        if not is_ce:
            box.fill(text)
        else:
            self.page.keyboard.press("Control+A")
            self.page.keyboard.press("Backspace")
            self.page.keyboard.insert_text(text)
            try:
                if not (box.inner_text() or "").strip():
                    box.evaluate("(el,t)=>{const d=new DataTransfer();d.setData('text/plain',t);el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:d,bubbles:true,cancelable:true}));}", text)
            except Exception:
                pass

        def _empty() -> bool:
            try:
                return not ((box.input_value() if not is_ce else (box.inner_text() or "")).strip())
            except Exception:
                return False

        self.page.keyboard.press("Enter")
        time.sleep(0.35)
        if not _empty():
            self.page.keyboard.press("Control+Enter")
            time.sleep(0.35)
        if not _empty() and self.cfg.send_button_selector:
            btn = self._root().locator(self.cfg.send_button_selector).first
            if btn.count() > 0:
                btn.click()

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        root = self._root()
        root.evaluate(_MARK_SEEN_JS, {"msgSel": self.cfg.assistant_msg_selector, "seenAttr": SEEN_ATTR})
        box = root.locator(self.cfg.input_selector).first
        box.wait_for(state="visible", timeout=15000)
        self._submit(box, prompt)
        self.echo(f"[CHAT] Wysłano ({len(prompt)} zn.), czekam na odpowiedź...")

        deadline = time.monotonic() + self.cfg.response_timeout
        last_sig, stable_since = "", None
        while time.monotonic() < deadline:
            res = root.evaluate(_EXTRACT_DOM_JS, {
                "msgSel": self.cfg.assistant_msg_selector, "codeSel": self.cfg.code_block_selector,
                "thinkSel": self.cfg.thinking_selector, "seenAttr": SEEN_ATTR,
            })
            if res.get("found"):
                txt, blocks = res.get("text", ""), res.get("blocks", [])
                sig = f"{txt}\n---\n" + "\n".join(blocks)
                if self._is_generating() or sig != last_sig:
                    last_sig, stable_since = sig, None
                elif sig.strip():
                    stable_since = stable_since or time.monotonic()
                    if (time.monotonic() - stable_since) >= self.cfg.stability_seconds:
                        root.evaluate(_MARK_SEEN_JS, {"msgSel": self.cfg.assistant_msg_selector, "seenAttr": SEEN_ATTR})
                        return txt, blocks
            time.sleep(0.35)
        raise TimeoutError(f"Brak stabilnej odpowiedzi po {self.cfg.response_timeout:.0f}s.")

    def close(self) -> None:
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None


# ==============================================================================
# 4. PROSTA PĘTLA AGENTA I CLI
# ==============================================================================

def run_mini_task(
    driver: Any, sandbox: MiniSandbox, task: str, first_turn: bool = True, max_steps: int = 15,
    delay: float = 0.3, echo: Callable[..., None] = print, input_func: Callable[[str], str] = input,
) -> str:
    os_info = ("Windows (cmd.exe)" if IS_WINDOWS else "POSIX (sh)") + (f", .venv ({sandbox.project_python.name})" if sandbox.project_python else "")
    mode_info = "TURBO (auto-zatwierdzanie w sandboxie)" if sandbox.mode == "turbo" else "APPROVE (zatwierdzanie każdej edycji i komendy)"
    next_prompt = f"{MINI_SYSTEM_PROMPT.format(os_info=os_info, mode_info=mode_info)}\nZADANIE:\n{task}" if first_turn else f"NOWE ZADANIE:\n{task}\nOdpowiedz jednym blokiem ```json."

    proto_errs = 0
    for step in range(1, max_steps + 1):
        echo(f"\n=== MINI KROK {step}/{max_steps} [TRYB: {sandbox.mode.upper()}] ===")
        try:
            raw_text, blocks = driver.send_and_receive(next_prompt)
            action = extract_action(raw_text, blocks)
            if not action:
                proto_errs += 1
                echo("[WARN] Brak poprawnego bloku ```json.")
                if proto_errs >= 3:
                    return "aborted"
                next_prompt = 'BŁĄD FORMATU: odpowiedz wyłącznie jednym blokiem ```json z {"tool": "...", "args": {...}}.'
                continue
            proto_errs = 0
            tool, args = action["tool"], action["args"]
            echo(f"[AGENT -> {tool}] {json.dumps(args, ensure_ascii=False)[:240]}")
            if tool == "done":
                echo(f"\n[DONE] {args.get('summary', '')}")
                return "done"
            result = sandbox.dispatch(tool, args)
            next_prompt = f"WYNIK NARZĘDZIA `{tool}`:\n```json\n{json.dumps(result, ensure_ascii=False, indent=1)}\n```\nWybierz kolejny krok (1 blok ```json)."
            if delay > 0:
                time.sleep(delay)
        except KeyboardInterrupt:
            hint = input_func("\n[PAUZA] Wpisz podpowiedź (lub Enter aby przerwać): ").strip()
            if not hint:
                return "aborted"
            next_prompt = f"PODPOWIEDŹ UŻYTKOWNIKA:\n{hint}\nOdpowiedz jednym blokiem ```json."
    echo(f"[STOP] Osiągnięto limit {max_steps} kroków.")
    return "limit"


def read_multiline_task(input_func: Callable[[str], str] = input, echo: Callable[..., None] = print) -> str | None:
    echo("\nWklej zadanie (zakończ linią END; albo wpisz /turbo, /approve, /exit):")
    lines: list[str] = []
    while True:
        try:
            ln = input_func("> " if not lines else "  ")
        except EOFError:
            return None
        s = ln.strip()
        if not lines and s.lower() in {"/turbo", "/approve", "/exit", "/quit"}:
            return s.lower()
        if s.upper() == "END":
            return "\n".join(lines).strip()
        lines.append(ln)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"Minimalny, jednoplikowy harness pod Qwena (v{MINI_VERSION}).", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("workspace", nargs="?", help="Katalog projektu (jedyny obszar dostępu)")
    p.add_argument("--mode", choices=["approve", "turbo"], default="approve", help="approve = zatwierdzaj każdą edycję/komendę; turbo = pełna autonomia w sandboxie")
    p.add_argument("--turbo", action="store_true", help="Skrót dla --mode turbo")
    p.add_argument("--profile", default="qwen", help="Profil (qwen | deepseek | gemini | openwebui)")
    p.add_argument("--profiles-file", type=Path, default=Path(__file__).resolve().parent.parent / "profiles.json")
    p.add_argument("--cdp", default="http://127.0.0.1:9222", help="Lokalny adres CDP Edge/Chrome")
    p.add_argument("--check", action="store_true", help="Sprawdź selektory DOM i zakończ")
    p.add_argument("--strict", action="store_true", help="Biała lista komend (python/pytest/dotnet/node/git read-only; PowerShell wymaga ręcznej zgody)")
    p.add_argument("--allow-pwsh", action="store_true", help="Zezwól na bezpieczny PowerShell (-NoProfile -NonInteractive -File .ps1)")
    p.add_argument("--only-file", default="", help="Ogranicz edycje WYŁĄCZNIE do jednego pliku w projekcie")
    p.add_argument("--proposal-out", type=Path, default=None, help="Zapisz propozycje zmian do JSON zamiast modyfikować plik (do podglądu Diff w VS Code)")
    p.add_argument("--python", help="Jawny interpreter Pythona projektu")
    p.add_argument("--max-steps", type=int, default=15)
    p.add_argument("--delay", type=float, default=None)
    p.add_argument("--task", help="Wykonaj pojedyncze zadanie i zakończ")
    p.add_argument("--no-wait", action="store_true")
    for flag in ("--url", "--input-sel", "--msg-sel", "--send-sel", "--stop-sel", "--code-sel", "--thinking-sel", "--frame-sel"):
        p.add_argument(flag)
    p.add_argument("--input-type", choices=["auto", "textarea", "contenteditable"])
    p.add_argument("--stability", type=float)
    p.add_argument("--timeout", type=float)
    p.add_argument("--max-output-chars", type=int)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    mode, cfg = ("turbo" if args.turbo else args.mode), load_mini_config(args)

    if args.check:
        drv = MiniWebChatDriver(cfg, cdp_url=args.cdp)
        try:
            drv.start(wait_for_user=False)
            rep = drv.check_dom()
            print(f"[CHECK] URL={rep['url']} | input={rep['input_count']} | msg={rep['msg_count']} | OK={rep['ok']}")
            return 0 if rep["ok"] else 1
        except RuntimeError as exc:
            print(f"[BŁĄD] {exc}", file=sys.stderr)
            return 1
        finally:
            drv.close()

    if not args.workspace or not cfg.assistant_msg_selector:
        print("[BŁĄD] Podaj katalog workspace oraz upewnij się, że profil ma assistant_msg_selector (--msg-sel).", file=sys.stderr)
        return 2
    try:
        sb = MiniSandbox(Path(args.workspace), mode=mode, strict=args.strict, allow_pwsh=args.allow_pwsh, python=args.python, max_output_chars=cfg.max_output_chars, only_file=args.only_file, proposal_file=args.proposal_out)
    except ValueError as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 2

    delay = args.delay if args.delay is not None else (0.2 if mode == "turbo" else 0.8)
    print(f"[MINI v{MINI_VERSION}] workspace={sb.root} | profil={cfg.name} | TRYB={sb.mode.upper()} | strict={sb.strict}")
    drv = MiniWebChatDriver(cfg, cdp_url=args.cdp)
    try:
        drv.start(wait_for_user=not args.no_wait)
        if args.task:
            return 0 if run_mini_task(drv, sb, args.task, first_turn=True, max_steps=args.max_steps, delay=delay) == "done" else 1
        first = True
        while True:
            t = read_multiline_task()
            if t is None or t in {"/exit", "/quit"}:
                break
            if t in {"/turbo", "/approve"}:
                sb.mode = t[1:]
                delay = args.delay if args.delay is not None else (0.2 if sb.mode == "turbo" else 0.8)
                print(f"[TRYB] Aktywny: {sb.mode.upper()}")
                continue
            if t:
                run_mini_task(drv, sb, t, first_turn=first, max_steps=args.max_steps, delay=delay)
                first = False
    except (RuntimeError, TimeoutError) as exc:
        print(f"[BŁĄD] {exc}", file=sys.stderr)
        return 1
    finally:
        drv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
