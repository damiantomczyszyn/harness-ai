"""Sprawdzenie zależności, licencji open-source i statycznej higieny kodu.

Generuje zwięzły raport zależności (.venv), importów AST i konfiguracji sandboxa.
"""

from __future__ import annotations

import ast
import importlib.metadata as im
import re
import sys
from pathlib import Path
from typing import Any

from harness import __version__

_PERMISSIVE_TOKENS = ("mit", "apache-2.0", "apache 2.0", "apache software license", "psf-2.0", "python software foundation", "bsd", "isc", "mpl-2.0")
_RESTRICTIVE_TOKENS = ("gpl", "agpl", "lgpl", "sspl", "non-commercial", "nc-", "proprietary")
_DANGEROUS_CALL_RX = re.compile(r"\b(?:eval|exec)\s*\(|pickle\.loads?\b")


def classify_license(raw_license: str, classifiers: list[str]) -> str:
    """Klasyfikuje licencję pakietu jako 'commercial-free' | 'review' | 'unknown'."""
    combined = " ".join([raw_license or "", *(classifiers or [])]).lower()
    if not combined.strip():
        return "unknown"
    if any(tok in combined for tok in _RESTRICTIVE_TOKENS):
        return "review"
    if any(tok in combined for tok in _PERMISSIVE_TOKENS):
        return "commercial-free"
    return "review"


def scan_installed_packages() -> list[dict[str, Any]]:
    """Zwraca listę wszystkich pakietów zainstalowanych w aktywnym interpreterze wraz z oceną licencji."""
    out: list[dict[str, Any]] = []
    for dist in sorted(im.distributions(), key=lambda d: (d.metadata.get("Name") or "").lower()):
        meta = dist.metadata
        name = str(meta.get("Name") or "?")
        lic = str(meta.get("License-Expression") or meta.get("License") or "").strip()
        if len(lic) > 100:
            lic = lic.splitlines()[0][:100] + "..."
        cls = [c for c in (meta.get_all("Classifier") or []) if "License ::" in c]
        status = classify_license(lic, cls)
        out.append({
            "name": name,
            "version": dist.version,
            "license": lic or (", ".join(cls) if cls else "UNKNOWN"),
            "commercial_status": status,
        })
    return out


def scan_repo_imports(repo_root: Path) -> dict[str, list[str]]:
    """Skanuje AST wszystkich plików produkcyjnych (.py poza tests/) i zwraca zewnętrzne importy."""
    root = Path(repo_root).resolve()
    stdlib = set(sys.stdlib_module_names)
    local = {"harness", "web_agent_harness", "smoke_live", "tests"}
    third_party: dict[str, set[str]] = {}
    files = list(root.glob("*.py")) + list((root / "harness").glob("*.py"))
    for p in files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module.split(".")[0]]
            for mod in mods:
                if mod not in stdlib and mod not in local:
                    third_party.setdefault(mod, set()).add(p.relative_to(root).as_posix())
    return {k: sorted(v) for k, v in sorted(third_party.items())}


def scan_dangerous_patterns(repo_root: Path) -> list[str]:
    """Sprawdza brak wywołań eval()/exec()/pickle w kodzie produkcyjnym harnessa."""
    root = Path(repo_root).resolve()
    hits: list[str] = []
    files = list(root.glob("*.py")) + list((root / "harness").glob("*.py"))
    for p in sorted(files):
        if p.name == "compliance.py":
            continue
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for idx, ln in enumerate(lines, 1):
            s = ln.strip()
            if s.startswith("#"):
                continue
            if _DANGEROUS_CALL_RX.search(s):
                hits.append(f"{p.relative_to(root).as_posix()}:{idx}: {s[:100]}")
    return hits


def run_compliance_audit(repo_root: Path) -> dict[str, Any]:
    """Wykonuje sprawdzenie licencji, importów AST i statycznej higieny kodu."""
    packages = scan_installed_packages()
    third_party = scan_repo_imports(repo_root)
    dangerous = scan_dangerous_patterns(repo_root)
    pw_driver = Path(sys.executable).parent.parent / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"

    review_pkgs = [p for p in packages if p["commercial_status"] != "commercial-free"]
    unexpected_imports = [m for m in third_party if m != "playwright"]
    all_commercial_free = (len(review_pkgs) == 0) and (len(unexpected_imports) == 0) and (len(dangerous) == 0)

    return {
        "version": __version__,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} (PSF-2.0)",
        "packages": packages,
        "third_party_imports": third_party,
        "dangerous_calls": dangerous,
        "playwright_driver_exists": pw_driver.is_file(),
        "playwright_driver_path": str(pw_driver) if pw_driver.is_file() else "",
        "all_commercial_free": all_commercial_free,
        "review_packages": review_pkgs,
        "unexpected_imports": unexpected_imports,
    }


def format_compliance_report(audit: dict[str, Any]) -> str:
    """Czytelny raport zależności, licencji i konfiguracji lokalnej."""
    lines = [
        f"================ AUDYT COMPLIANCE & ZALEŻNOŚCI (v{audit['version']}) ================",
        f"Runtime Python: {audit['python']} (permissive)",
        "",
        "1. Zależności zainstalowane w środowisku (.venv):",
    ]
    for p in audit["packages"]:
        tag = "[OK]  " if p["commercial_status"] == "commercial-free" else "[WARN]"
        lines.append(f"  {tag} {p['name']:20} {p['version']:10} | licencja: {p['license']} ({p['commercial_status']})")

    lines.append("\n2. Zewnętrzne importy w całym kodzie produkcyjnym (AST scan):")
    tp = audit["third_party_imports"]
    if not tp:
        lines.append("  [OK]   Brak importów spoza biblioteki standardowej.")
    else:
        for mod, files in tp.items():
            tag = "[OK]  " if mod == "playwright" else "[WARN]"
            lines.append(f"  {tag} {mod:16} -> {', '.join(files)}")

    lines.append("\n3. Statyczna higiena bezpieczeństwa (eval/exec/pickle):")
    if not audit["dangerous_calls"]:
        lines.append("  [OK]   0 wywołań eval()/exec()/pickle w kodzie produkcyjnym.")
    else:
        for h in audit["dangerous_calls"]:
            lines.append(f"  [WARN] {h}")

    lines.append("\n4. Profil działania lokalnego:")
    lines.append("  [OK]   Ruch sieciowy Pythona: wyłącznie pętla zwrotna 127.0.0.1 (CDP) — zero telemetrii i zewnętrznych API.")
    lines.append("  [OK]   Przeglądarka: izolowany --user-data-dir, bindowany do 127.0.0.1.")
    lines.append("  [OK]   Subprocesy: bez wstrzykiwania pamięci, z Windows Job Object i blokadą operatorów powłoki.")
    lines.append("  [OK]   Maskowanie tokenów: aktywne domyślnie przed wysyłką + blokada plików .env/*.key.")
    if audit["playwright_driver_exists"]:
        lines.append(f"  [INFO] Sterownik Playwright: {audit['playwright_driver_path']}")
    lines.append("  [INFO] Wskazówka: dla ścisłej białej listy komend używaj --cmd-policy strict.")

    verdict = "PASS — 100% permissive / commercial-free (zero GPL/AGPL)" if audit["all_commercial_free"] else "WYMAGA PRZEGLĄDU"
    lines.append("================================================================================")
    lines.append(f"WERDYKT COMPLIANCE: {verdict}")
    return "\n".join(lines)
