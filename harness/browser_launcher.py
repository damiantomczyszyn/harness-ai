"""Automatyczne uruchamianie Edge/Chrome z lokalnym portem CDP (127.0.0.1) i osobnym profilem."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/microsoft-edge",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

_CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_browser_binary(preferred: str = "auto") -> tuple[str, str] | None:
    """Szuka lokalnej binarki Edge lub Chrome. Zwraca ('edge'|'chrome', ścieżka) albo None."""
    pref = (preferred or "auto").lower()
    if pref not in {"auto", "edge", "chrome"}:
        raise ValueError(f"Nieznana przeglądarka '{preferred}' (dozwolone: auto, edge, chrome)")

    order = ["edge", "chrome"] if pref == "auto" else [pref]
    for kind in order:
        candidates = _EDGE_CANDIDATES if kind == "edge" else _CHROME_CANDIDATES
        which_names = ("msedge", "microsoft-edge") if kind == "edge" else ("chrome", "google-chrome", "chromium")
        for c in candidates:
            if os.path.isfile(c):
                return kind, c
        for w in which_names:
            found = shutil.which(w)
            if found and os.path.isfile(found):
                return kind, found
    return None


def is_cdp_ready(cdp_url: str, timeout: float = 1.0) -> dict[str, Any] | None:
    """Sprawdza, czy endpoint CDP /json/version odpowiada; zwraca słownik wersji lub None."""
    url = cdp_url.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return None


def parse_local_cdp_port(cdp_url: str) -> int:
    """Weryfikuje, że adres CDP jest lokalny (127.0.0.1 / localhost) i zwraca numer portu."""
    parsed = urlsplit(cdp_url)
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError(
            f"Ze względów bezpieczeństwa --launch-browser dopuszcza tylko lokalny host 127.0.0.1/localhost (jest: {cdp_url})"
        )
    port = parsed.port
    if not port or not (1024 <= port <= 65535):
        raise ValueError(f"Niepoprawny port CDP w adresie {cdp_url} (oczekiwano 1024..65535)")
    return port


def profile_dir_for_cdp(state_dir: Path, cdp_url: str) -> Path:
    """Zwraca katalog profilu przeglądarki dla portu CDP (9222 -> browser-profile, inny port -> browser-profile-PORT)."""
    try:
        port = parse_local_cdp_port(cdp_url)
    except ValueError:
        return Path(state_dir) / "browser-profile"
    if port == 9222:
        return Path(state_dir) / "browser-profile"
    return Path(state_dir) / f"browser-profile-{port}"


def list_cdp_tabs(cdp_url: str, timeout: float = 2.0) -> list[dict[str, Any]]:
    """Zwraca ponumerowaną listę otwartych kart (type=page) z endpointu CDP /json/list (bez Playwrighta)."""
    url = cdp_url.rstrip("/") + "/json/list"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        raise RuntimeError(
            f"Nie można odczytać kart z CDP ({cdp_url}): {exc}\n"
            "Uruchom przeglądarkę z CDP (np. `.\\harness.ps1 browser deepseek`)."
        ) from exc
    if not isinstance(raw, list):
        return []
    tabs: list[dict[str, Any]] = []
    idx = 0
    for item in raw:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        idx += 1
        tabs.append({
            "index": idx,
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
        })
    return tabs


def launch_cdp_browser(
    cdp_url: str,
    user_data_dir: Path,
    start_url: str = "",
    browser: str = "auto",
    wait_seconds: float = 12.0,
    headless: bool = False,
    popen_fn: Any = subprocess.Popen,
) -> dict[str, Any]:
    """Uruchamia odłączony proces Edge/Chrome z CDP i osobnym --user-data-dir (jeśli CDP nie działa)."""
    port = parse_local_cdp_port(cdp_url)
    existing = is_cdp_ready(cdp_url, timeout=1.0)
    if existing is not None:
        return {
            "already_running": True,
            "cdp_url": cdp_url,
            "browser": existing.get("Browser", "chromium"),
            "user_data_dir": str(user_data_dir),
        }

    found = find_browser_binary(browser)
    if found is None:
        raise RuntimeError(
            f"Nie znaleziono przeglądarki ({browser}). Zainstaluj Edge lub Chrome albo uruchom ręcznie z --remote-debugging-port={port}."
        )
    kind, binary = found
    prof_dir = Path(user_data_dir).resolve()
    prof_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        binary,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={prof_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        cmd += ["--headless=new", "--disable-gpu"]
    if start_url and urlsplit(start_url).scheme in {"http", "https"}:
        cmd.append(start_url)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | new_group
    else:
        popen_kwargs["start_new_session"] = True

    proc = popen_fn(cmd, **popen_kwargs)

    deadline = time.monotonic() + max(1.0, float(wait_seconds))
    version_info: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        version_info = is_cdp_ready(cdp_url, timeout=0.6)
        if version_info is not None:
            break
        time.sleep(0.25)

    if version_info is None:
        raise RuntimeError(
            f"Uruchomiono {kind} (PID {getattr(proc, 'pid', '?')}), ale port CDP {cdp_url} nie odpowiedział w {wait_seconds}s."
        )

    return {
        "already_running": False,
        "browser": version_info.get("Browser", kind),
        "kind": kind,
        "binary": binary,
        "pid": getattr(proc, "pid", None),
        "cdp_url": cdp_url,
        "user_data_dir": str(prof_dir),
    }
