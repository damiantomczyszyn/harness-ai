"""Ergonomia terminalowa inspirowana Claude Code, Qwen Code i Aiderem (v4.6.0).

Zero zewnętrznych zależności (100% Python stdlib):
- `@ścieżka` inline file mentions w promptach (z pełną walidacją safe_path + redakcją sekretów),
- własne komendy slash z Markdown (`.harness/commands/<nazwa>.md`, `.qwen/commands/`, `.claude/commands/`),
- przegląd plików pamięci projektu (`/memory`: HARNESS.md, QWEN.md, CLAUDE.md, CRITERIA.md),
- gotowy prompt audytu zmian dla komendy `/review`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from harness.payload import truncate_output

# Dopasowuje `@ścieżka` (nie łapie maili `a@b.pl` ani dekoratorów `@dataclass` bez rozszerzenia/ukośnika)
_AT_MENTION_RX = re.compile(
    r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9_.\-\\/]+(?:\.[A-Za-z0-9_]+|[\\/][A-Za-z0-9_.\-\\/]+))"
)

PROJECT_MEMORY_CANDIDATES = (
    ".harness-instructions.md",
    "HARNESS.md",
    "QWEN.md",
    "CLAUDE.md",
    ".harness-criteria.md",
    "CRITERIA.md",
)

CUSTOM_COMMANDS_DIRS = (
    Path(".harness") / "commands",
    Path(".qwen") / "commands",
    Path(".claude") / "commands",
)


def expand_at_mentions(
    prompt_text: str,
    sandbox: Any,
    *,
    max_files: int = 5,
    max_chars_per_file: int = 2500,
) -> tuple[str, list[str], list[str]]:
    """Rozwija wzmianki `@plik` w treści zadania, bezpiecznie dołączając ich treść z sandboxa.

    Zwraca `(rozszerzony_prompt, lista_załaczonych_ścieżek, lista_ostrzeżeń)`.
    Każda ścieżka przechodzi przez `sandbox.safe_path()` i `sandbox._check_sensitive()` —
    wzmianki typu `@../.env` lub `@secrets.json` są twardo odrzucane.
    """
    if not prompt_text or "@" not in prompt_text:
        return prompt_text, [], []

    seen: set[str] = set()
    attached: list[str] = []
    warnings: list[str] = []
    blocks: list[str] = []

    for m in _AT_MENTION_RX.finditer(prompt_text):
        raw_ref = m.group(1).rstrip(".,;:!?)\"'")
        if not raw_ref or raw_ref in seen:
            continue
        seen.add(raw_ref)
        if len(attached) >= max_files:
            warnings.append(f"Pominięto @{raw_ref} (limit {max_files} załączonych plików na prompt).")
            continue
        try:
            res = sandbox.read_file(raw_ref, start_line=1, end_line=220)
        except PermissionError as exc:
            warnings.append(f"Zablokowano @{raw_ref}: {exc}")
            continue
        except Exception as exc:
            warnings.append(f"Błąd odczytu @{raw_ref}: {exc}")
            continue
        if not res.get("ok"):
            # Nie traktuj jako twardy błąd — mogło to być nieistniejące odwołanie w tekście
            warnings.append(f"Nie załączono @{raw_ref}: {res.get('error', 'brak pliku')}")
            continue
        rel = str(res.get("path") or raw_ref)
        content = truncate_output(str(res.get("content") or ""), max_chars_per_file)
        attached.append(rel)
        blocks.append(f"--- @{rel} (linie {res.get('shown', '1-?')}) ---\n{content}")

    if not blocks:
        return prompt_text, [], warnings

    expanded = (
        f"{prompt_text}\n\n"
        "ZAŁĄCZONE PLIKI Z PROMPTU (@mentions — już odczytane, nie musisz wołać read_file ponownie jeśli wystarczą):\n"
        + "\n\n".join(blocks)
    )
    return expanded, attached, warnings


def discover_custom_commands(workspace: Path) -> dict[str, Path]:
    """Szuka własnych komend Markdown w `.harness/commands/`, `.qwen/commands/` i `.claude/commands/`."""
    root = Path(workspace).resolve()
    found: dict[str, Path] = {}
    for rel_dir in CUSTOM_COMMANDS_DIRS:
        cmd_dir = root / rel_dir
        if not cmd_dir.is_dir():
            continue
        for md in sorted(cmd_dir.glob("*.md")):
            if not md.is_file() or md.is_symlink():
                continue
            try:
                if not md.resolve().is_relative_to(root):
                    continue
            except ValueError:
                continue
            name = md.stem.lower().strip()
            if name and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) and name not in found:
                found[name] = md
    return found


def load_custom_command(workspace: Path, name: str, arguments: str = "") -> tuple[str, Path] | None:
    """Wczytuje szablon komendy `.md` i podstawia `$ARGUMENTS` (albo dopisuje argumenty na końcu)."""
    clean = name.strip().lower().lstrip("/")
    if clean.startswith("cmd:"):
        clean = clean[4:]
    cmds = discover_custom_commands(workspace)
    path = cmds.get(clean)
    if path is None:
        return None
    template = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if "$ARGUMENTS" in template:
        rendered = template.replace("$ARGUMENTS", arguments.strip())
    elif arguments.strip():
        rendered = f"{template}\n\nDodatkowy kontekst użytkownika:\n{arguments.strip()}"
    else:
        rendered = template
    return rendered, path


def list_memory_files(workspace: Path) -> list[dict[str, Any]]:
    """Zwraca listę wykrytych plików pamięci / instrukcji projektu (HARNESS.md, QWEN.md, CLAUDE.md, CRITERIA.md)."""
    root = Path(workspace).resolve()
    out: list[dict[str, Any]] = []
    for fname in PROJECT_MEMORY_CANDIDATES:
        cand = root / fname
        if cand.is_file() and not cand.is_symlink():
            try:
                if not cand.resolve().is_relative_to(root):
                    continue
                txt = cand.read_text(encoding="utf-8-sig", errors="replace")
                out.append({
                    "name": fname,
                    "bytes": len(txt.encode("utf-8")),
                    "lines": len(txt.splitlines()),
                })
            except OSError:
                continue
    return out


def build_review_prompt(sandbox: Any, focus_note: str = "") -> str:
    """Buduje strukturalny prompt code-review (jak /review w Qwen Code / Claude Code) z bieżącego diffu."""
    diff_res = sandbox.get_diff(".")
    diff_body = ""
    if diff_res.get("ok"):
        if diff_res.get("diff"):
            diff_body = str(diff_res["diff"])
        elif diff_res.get("modified"):
            diff_body = "Zmodyfikowane pliki sesji: " + ", ".join(diff_res["modified"])
    diff_excerpt = truncate_output(diff_body.strip(), 3500) if diff_body.strip() else "(brak niezatwierdzonego git diff — sprawdź pliki przez list_files/read_file)"
    extra = f"\nSzczególny nacisk użytkownika: {focus_note.strip()}" if focus_note.strip() else ""
    return (
        "Wykonaj rzetelny przegląd kodu (Code Review) bieżących zmian w projekcie. "
        "Sprawdź błędy logiczne, przypadki brzegowe, bezpieczeństwo, wydajność oraz pokrycie testami. "
        f"Jeśli potrzebujesz szerszego kontekstu, odczytaj wskazane pliki i uruchom testy, a pełny raport zwróć w `done.summary`.{extra}\n\n"
        f"BIEŻĄCY DIFF:\n```diff\n{diff_excerpt}\n```"
    )
