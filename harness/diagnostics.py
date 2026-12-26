"""Diagnostyka środowiska (--doctor) i wielojęzykowy parser błędów kompilacji/testów (Python, C#, PowerShell, JS/TS)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from harness import __version__
from harness.languages import detect_workspace_languages, find_working_powershell

# ==============================================================================
# 1. WIELOJĘZYKOWY EKSTRAKTOR LOKALIZACJI BŁĘDÓW (Python, C#, PowerShell, JS/TS)
# ==============================================================================

_ERROR_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Python traceback: File "path/to/file.py", line 14, in func
    ("python", re.compile(r'File\s+"([^"]+\.py)",\s+line\s+(\d+)(?:,\s+in\s+([^\r\n]+))?')),
    # C# / MSBuild / TypeScript paren syntax: Program.cs(42,15): error CS1002: ; expected
    ("msbuild_ts", re.compile(r'([^\r\n:*?"<>|]+\.(?:cs|csproj|ts|tsx|js|jsx))\((\d+)(?:,\d+)?\):\s*(error[^\r\n]*)', re.IGNORECASE)),
    # PowerShell: At C:\...\math.psm1:12 char:5  lub  at Fn, C:\...\math.psm1: line 12
    ("powershell", re.compile(r'(?:At\s+|,\s+)([^\r\n:*?"<>|]+\.(?:ps1|psm1|psd1)):(?:\s*line\s+)?(\d+)(?:\s+char:\d+)?', re.IGNORECASE)),
    # Node / JS / TS / pytest / ruff / flake8 colon syntax: file:///.../calc.js:18:5 lub src/app.py:22: AssertionError
    ("colon", re.compile(r'(?:file:///)?([^\s()"\'<>]+\.(?:py|cs|ps1|psm1|js|mjs|cjs|ts|tsx|jsx)):(\d+)(?::\d+)?(?::\s*([^\r\n]+))?')),
]


def _normalize_workspace_rel(raw_path: str, workspace_root: Path) -> str | None:
    """Konwertuje ścieżkę z logu na względną ścieżkę w workspace; odrzuca ścieżki spoza workspace."""
    cleaned = unquote(raw_path.strip().strip("\"'"))
    if not cleaned:
        return None
    # file:///C:/... na Windows
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", cleaned):
        cleaned = cleaned[1:]
    try:
        p = Path(cleaned)
        resolved = p.resolve() if p.is_absolute() else (workspace_root / p).resolve()
    except (OSError, ValueError):
        return None
    if not resolved.is_file():
        return None
    try:
        rel = resolved.relative_to(workspace_root).as_posix()
    except ValueError:
        return None
    # Ignoruj pliki wewnątrz .venv / node_modules
    parts = set(Path(rel).parts)
    if parts & {".venv", "venv", "node_modules", "bin", "obj"}:
        return None
    return rel


def extract_error_locations(output: str, workspace_root: Path, max_items: int = 8) -> list[dict[str, Any]]:
    """Wyciąga lokalizacje błędów (path, line, message) wewnątrz workspace z logów kompilacji/testów."""
    if not output:
        return []
    root = Path(workspace_root).resolve()
    seen: set[tuple[str, int]] = set()
    locations: list[dict[str, Any]] = []

    for kind, rx in _ERROR_PATTERNS:
        for m in rx.finditer(output):
            raw_path = m.group(1)
            try:
                lineno = int(m.group(2))
            except (TypeError, ValueError):
                continue
            rel = _normalize_workspace_rel(raw_path, root)
            if not rel:
                continue
            key = (rel, lineno)
            if key in seen:
                continue
            seen.add(key)
            msg = (m.group(3) or "").strip()[:140] if m.lastindex and m.lastindex >= 3 else ""
            entry: dict[str, Any] = {"path": rel, "line": lineno, "kind": kind}
            if msg:
                entry["message"] = msg
            locations.append(entry)
            if len(locations) >= max_items:
                return locations
    return locations


# ==============================================================================
# 2. DIAGNOSTYKA ŚRODOWISKA (--doctor)
# ==============================================================================


def _probe_version(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4
        )
        line = ((proc.stdout or proc.stderr or "").strip().splitlines() or [""])[0]
        return line[:80]
    except Exception:
        return ""


def _check_cdp_endpoint(cdp_url: str) -> dict[str, Any]:
    url = cdp_url.rstrip("/") + "/json/list"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        pages = [item.get("url", "") for item in data if isinstance(item, dict) and item.get("type") == "page"]
        return {"reachable": True, "tabs": len(pages), "urls": pages[:10]}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def _dir_size_bytes(path: Path) -> tuple[int, int]:
    if not path.is_dir():
        return 0, 0
    count = 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            count += 1
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return count, total


def collect_doctor_report(
    cdp_url: str,
    profiles: dict[str, dict[str, Any]],
    build_cfg_fn: Callable[[str, dict[str, dict[str, Any]]], Any],
    state_dir: Path,
    ignored_dirs: set[str],
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Zbiera kompleksowy raport zdrowia środowiska harnessa (bez wysyłania wiadomości do czatu)."""
    try:
        import importlib.metadata
        pw_ver = importlib.metadata.version("playwright")
    except Exception:
        pw_ver = "(niezainstalowany)"

    pwsh_working = find_working_powershell()
    pwsh_raw = shutil.which("pwsh")
    pwsh_stub_warn = bool(pwsh_raw and "\\microsoft\\windowsapps\\" in pwsh_raw.lower() and pwsh_working != "pwsh")

    toolchains: dict[str, dict[str, Any]] = {
        "python": {"found": True, "path": sys.executable, "version": sys.version.split()[0]},
        "dotnet": {"found": bool(shutil.which("dotnet")), "path": shutil.which("dotnet") or ""},
        "powershell": {"found": bool(pwsh_working), "binary": pwsh_working, "windowsapps_stub": pwsh_stub_warn},
        "node": {"found": bool(shutil.which("node")), "path": shutil.which("node") or ""},
        "npm": {"found": bool(shutil.which("npm")), "path": shutil.which("npm") or ""},
        "git": {"found": bool(shutil.which("git")), "path": shutil.which("git") or ""},
    }
    if toolchains["dotnet"]["found"]:
        toolchains["dotnet"]["version"] = _probe_version([toolchains["dotnet"]["path"], "--version"])
    if toolchains["node"]["found"]:
        toolchains["node"]["version"] = _probe_version([toolchains["node"]["path"], "--version"])
    if toolchains["npm"]["found"]:
        toolchains["npm"]["version"] = _probe_version([toolchains["npm"]["path"], "--version"])
    if toolchains["git"]["found"]:
        toolchains["git"]["version"] = _probe_version([toolchains["git"]["path"], "--version"])
    if pwsh_working:
        ps_path = shutil.which(pwsh_working) or pwsh_working
        toolchains["powershell"]["version"] = _probe_version(
            [ps_path, "-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()"]
        )

    browsers = {
        "edge": next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            shutil.which("msedge"),
        ) if p and os.path.isfile(p)), ""),
        "chrome": next((p for p in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            shutil.which("chrome"),
        ) if p and os.path.isfile(p)), ""),
    }

    profile_status: dict[str, list[str]] = {}
    for name in sorted(profiles):
        try:
            profile_status[name] = build_cfg_fn(name, profiles).validate()
        except ValueError as exc:
            profile_status[name] = [str(exc)]

    logs_n, logs_b = _dir_size_bytes(state_dir / "logs")
    bak_n, bak_b = _dir_size_bytes(state_dir / "backups")

    ws_info: dict[str, Any] | None = None
    if workspace is not None:
        ws_candidate = Path(workspace)
        if ws_candidate.is_dir():
            ws = ws_candidate.resolve()
            ws_info = {
                "path": str(ws),
                "exists": True,
                "languages": detect_workspace_languages(ws, ignored_dirs),
                "has_harness_json": (ws / ".harness.json").is_file(),
                "has_vscode_tasks": (ws / ".vscode" / "tasks.json").is_file(),
                "has_venv": (ws / ".venv").is_dir(),
            }
        else:
            ws_info = {"path": str(ws_candidate), "exists": False}

    return {
        "harness_version": __version__,
        "playwright_version": pw_ver,
        "cdp": {"url": cdp_url, **_check_cdp_endpoint(cdp_url)},
        "toolchains": toolchains,
        "browsers": browsers,
        "profiles": profile_status,
        "state_dir": {
            "path": str(state_dir),
            "logs_files": logs_n,
            "logs_kb": round(logs_b / 1024, 1),
            "backup_files": bak_n,
            "backup_kb": round(bak_b / 1024, 1),
        },
        "workspace": ws_info,
    }


def format_doctor_report(rep: dict[str, Any]) -> str:
    lines = [
        f"================ HARNESS-AI DOCTOR (v{rep['harness_version']}) ================",
        f"Python:     {rep['toolchains']['python']['version']} ({rep['toolchains']['python']['path']})",
        f"Playwright: {rep['playwright_version']}",
        "\nNarzędzia lokalne (VS Code / języki):",
    ]
    tc = rep["toolchains"]
    for key in ("dotnet", "node", "npm", "git"):
        item = tc[key]
        mark = "[OK]  " if item["found"] else "[BRAK]"
        ver = f" {item.get('version')}" if item.get("version") else ""
        lines.append(f"  {mark} {key:11}{ver}")
    ps = tc["powershell"]
    ps_mark = "[OK]  " if ps["found"] else "[BRAK]"
    ps_ver = f" {ps.get('version')}" if ps.get("version") else ""
    stub_note = " (uwaga: pwsh w WindowsApps to stub — harness użyje powershell.exe)" if ps.get("windowsapps_stub") else ""
    lines.append(f"  {ps_mark} {'powershell':11} {ps.get('binary') or '-'}{ps_ver}{stub_note}")

    lines.append("\nPrzeglądarki i CDP:")
    for bname, bpath in rep["browsers"].items():
        lines.append(f"  {'[OK]  ' if bpath else '[BRAK]'} {bname:11} {bpath or '-'}")
    cdp = rep["cdp"]
    if cdp.get("reachable"):
        lines.append(f"  [OK]   CDP {cdp['url']} aktywne — otwartych kart: {cdp['tabs']}")
    else:
        lines.append(f"  [INFO] CDP {cdp['url']} nie nasłuchuje (uruchom Edge/Chrome z --remote-debugging-port=9222)")

    lines.append("\nProfile:")
    for pname, probs in sorted(rep["profiles"].items()):
        if not probs:
            lines.append(f"  [OK]   {pname}")
        else:
            lines.append(f"  [WARN] {pname}: {'; '.join(probs)}")

    st = rep["state_dir"]
    lines.append(f"\nStan lokalny ({st['path']}): logi={st['logs_files']} ({st['logs_kb']} KB), "
                 f"backupy={st['backup_files']} ({st['backup_kb']} KB)")

    ws = rep.get("workspace")
    if ws:
        if not ws.get("exists", True):
            lines.append(f"\n[WARN] Wskazany katalog workspace nie istnieje: {ws['path']}")
        else:
            lines.append(
                f"\nWorkspace ({ws['path']}):\n"
                f"  Języki: {', '.join(ws['languages']) or 'brak'} | "
                f".venv={'TAK' if ws['has_venv'] else 'nie'} | "
                f".harness.json={'TAK' if ws['has_harness_json'] else 'nie'} | "
                f".vscode/tasks.json={'TAK' if ws['has_vscode_tasks'] else 'nie'}"
            )
    lines.append("================================================================")
    return "\n".join(lines)
