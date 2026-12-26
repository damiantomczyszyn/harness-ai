"""Elastyczny silnik edycji kodu (wzorce Aider / SWE-agent / Codex):
- wielostopniowe dopasowanie search-replace (exact -> strip numerów linii -> rstrip -> indent-flexible),
- bezpieczna odmowa przy niejednoznaczności (>1 dopasowania) z podaniem numerów linii,
- diagnostyka najbliższego fragmentu (`closest_match`) przy braku trafienia,
- deterministyczna zamiana zakresu linii (`replace_line_range`),
- skróty SHA-256 do wykrywania nieaktualnego odczytu (stale-file guard).
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass

_READ_FILE_LINE_RX = re.compile(r"^\s*\d+\s*\|\s?(.*)$")


@dataclass
class EditMatch:
    ok: bool
    updated: str = ""
    strategy: str = ""
    match_line: int = 0
    error: str = ""
    closest_lines: tuple[int, int] | None = None
    closest_snippet: str = ""
    ambiguous_lines: list[int] | None = None


def sha256_short(text: str) -> str:
    """Krótki, deterministyczny skrót treści pliku (16 znaków hex)."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def strip_read_file_line_numbers(text: str) -> tuple[str, bool]:
    """Usuwa prefiksy '  12 | ' skopiowane przez model z wyniku read_file, jeśli występują na KAŻDEJ niepustej linii."""
    lines = text.splitlines(keepends=True)
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return text, False
    out: list[str] = []
    for ln in lines:
        if not ln.strip():
            out.append(ln)
            continue
        eol = "\n" if ln.endswith("\n") else ""
        body = ln[:-1] if eol else ln
        m = _READ_FILE_LINE_RX.match(body)
        if not m:
            return text, False
        out.append(m.group(1) + eol)
    return "".join(out), True


def _find_all_exact_lines(original: str, needle: str) -> list[int]:
    lines: list[int] = []
    pos = 0
    while True:
        idx = original.find(needle, pos)
        if idx == -1:
            break
        lines.append(original[:idx].count("\n") + 1)
        pos = idx + max(1, len(needle))
    return lines


def _common_indent(lines: list[str]) -> str:
    indents: list[str] = []
    for ln in lines:
        if ln.strip():
            ws_len = len(ln) - len(ln.lstrip(" \t"))
            indents.append(ln[:ws_len])
    if not indents:
        return ""
    # Wspólny prefiks białych znaków (znak po znaku, żeby nie mieszać spacji z tabulatorami)
    prefix = indents[0]
    for ind in indents[1:]:
        i = 0
        limit = min(len(prefix), len(ind))
        while i < limit and prefix[i] == ind[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    return prefix


def _strip_prefix(line: str, prefix: str) -> str:
    if prefix and line.startswith(prefix):
        return line[len(prefix):]
    return line


def _reindent_lines(new_lines: list[str], old_indent: str, target_indent: str) -> list[str]:
    if old_indent == target_indent:
        return new_lines
    out: list[str] = []
    for ln in new_lines:
        if not ln.strip():
            out.append("")
            continue
        if ln.startswith(old_indent):
            out.append(target_indent + ln[len(old_indent):])
        else:
            out.append(target_indent + ln.lstrip(" \t"))
    return out


def _replace_span(orig_lines_ke: list[str], start_idx: int, span_len: int, new_norm: str) -> str:
    """Podmienia dokładnie linie [start_idx : start_idx + span_len], zachowując końcowy znak nowej linii."""
    last_orig = orig_lines_ke[start_idx + span_len - 1]
    keep_eol = "\n" if last_orig.endswith("\n") else ""
    if new_norm == "":
        replacement_chunk = ""
    else:
        body = new_norm[:-1] if new_norm.endswith("\n") else new_norm
        replacement_chunk = body + keep_eol
    return "".join(orig_lines_ke[:start_idx]) + replacement_chunk + "".join(orig_lines_ke[start_idx + span_len:])


def find_closest_block(original: str, old_norm: str, max_snippet_lines: int = 15) -> tuple[tuple[int, int] | None, str]:
    """Znajduje najbardziej zbliżony blok w pliku (SequenceMatcher), aby model mógł naprawić edycję w 1 turze."""
    orig_lines = original.splitlines()
    old_lines = old_norm.splitlines()
    if not orig_lines or not old_lines:
        return None, ""
    win = max(1, min(len(old_lines), len(orig_lines), 40))
    needle = "\n".join(ln.strip() for ln in old_lines[:win])
    if not needle.strip():
        return None, ""

    # Dla bardzo dużych plików ograniczamy kandydatów do okien zawierających pierwszą/kluczową niepustą linię lub token
    candidate_starts: list[int]
    if len(orig_lines) > 1200:
        tokens = [t for t in re.findall(r"[A-Za-z_]\w{2,}", needle)][:6]
        hit_idx: set[int] = set()
        for i, ln in enumerate(orig_lines):
            if any(tok in ln for tok in tokens):
                for s in range(max(0, i - win), min(len(orig_lines) - win + 1, i + 2)):
                    hit_idx.add(s)
        candidate_starts = sorted(hit_idx)[:400]
    else:
        candidate_starts = list(range(0, len(orig_lines) - win + 1))

    best_ratio = 0.0
    best_start = -1
    for s in candidate_starts:
        cand = "\n".join(ln.strip() for ln in orig_lines[s: s + win])
        ratio = difflib.SequenceMatcher(None, needle, cand).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = s

    if best_start < 0 or best_ratio < 0.50:
        return None, ""

    lo = max(0, best_start - 1)
    hi = min(len(orig_lines), best_start + win + 1)
    if hi - lo > max_snippet_lines:
        hi = lo + max_snippet_lines
    snippet_lines = [f"{i + 1:4d} | {orig_lines[i]}" for i in range(lo, hi)]
    snippet = "\n".join(snippet_lines)
    if len(snippet) > 1200:
        snippet = snippet[:1200] + "\n..."
    return (lo + 1, hi), snippet


def smart_replace(original: str, old_str: str, new_str: str, allow_fuzzy: bool = True) -> EditMatch:
    """Wielostopniowe, bezpieczne search-replace: exact -> strip numerów linii -> rstrip -> indent-flexible."""
    if not isinstance(old_str, str) or not isinstance(new_str, str):
        return EditMatch(ok=False, error="old_str i new_str muszą być tekstem.")
    if old_str == "":
        return EditMatch(ok=False, error="old_str nie może być pusty (do nowych plików użyj write_file).")

    old_norm = old_str.replace("\r\n", "\n")
    new_norm = new_str.replace("\r\n", "\n")

    # 1. Dokładne dopasowanie (priorytet 1 — zero magii)
    exact_cnt = original.count(old_norm)
    if exact_cnt == 1:
        pos = original.index(old_norm)
        line_no = original[:pos].count("\n") + 1
        return EditMatch(
            ok=True,
            updated=original.replace(old_norm, new_norm, 1),
            strategy="exact",
            match_line=line_no,
        )
    if exact_cnt > 1:
        occ = _find_all_exact_lines(original, old_norm)
        lines_str = ", ".join(map(str, occ[:6]))
        return EditMatch(
            ok=False,
            error=f"Fragment old_str występuje {exact_cnt} razy (linie: {lines_str}). Podaj szerszy, unikalny kontekst.",
            ambiguous_lines=occ,
        )

    if not allow_fuzzy:
        closest_rng, snippet = find_closest_block(original, old_norm)
        return EditMatch(
            ok=False,
            error="Nie znaleziono dokładnego fragmentu old_str.",
            closest_lines=closest_rng,
            closest_snippet=snippet,
        )

    # 2. Zdjęcie prefiksów numerów linii z read_file ("  12 | kod")
    stripped_old, was_numbered = strip_read_file_line_numbers(old_norm)
    if was_numbered and stripped_old:
        stripped_new, new_was_numbered = strip_read_file_line_numbers(new_norm)
        candidate_new = stripped_new if new_was_numbered else new_norm
        cnt2 = original.count(stripped_old)
        if cnt2 == 1:
            pos = original.index(stripped_old)
            line_no = original[:pos].count("\n") + 1
            return EditMatch(
                ok=True,
                updated=original.replace(stripped_old, candidate_new, 1),
                strategy="line_number_strip",
                match_line=line_no,
            )
        if cnt2 > 1:
            occ = _find_all_exact_lines(original, stripped_old)
            return EditMatch(
                ok=False,
                error=f"Po usunięciu numerów linii old_str występuje {cnt2} razy (linie: {', '.join(map(str, occ[:6]))}). Podaj szerszy kontekst.",
                ambiguous_lines=occ,
            )
        old_norm = stripped_old
        new_norm = candidate_new

    orig_lines_ke = original.splitlines(keepends=True)
    orig_lines = [ln.rstrip("\r\n") for ln in orig_lines_ke]
    old_lines = old_norm.splitlines()
    if not old_lines or len(old_lines) > len(orig_lines):
        closest_rng, snippet = find_closest_block(original, old_norm)
        return EditMatch(
            ok=False,
            error="Nie znaleziono dokładnego fragmentu old_str (sprawdź wcięcia; numery linii z read_file nie są częścią pliku).",
            closest_lines=closest_rng,
            closest_snippet=snippet,
        )

    span = len(old_lines)

    # 3. Dopasowanie z pominięciem końcowych spacji/tabulatorów (rstrip)
    old_rstripped = [ln.rstrip(" \t") for ln in old_lines]
    rstrip_hits: list[int] = []
    for i in range(0, len(orig_lines) - span + 1):
        if [orig_lines[i + k].rstrip(" \t") for k in range(span)] == old_rstripped:
            rstrip_hits.append(i)
    if len(rstrip_hits) == 1:
        idx = rstrip_hits[0]
        return EditMatch(
            ok=True,
            updated=_replace_span(orig_lines_ke, idx, span, new_norm),
            strategy="rstrip_lines",
            match_line=idx + 1,
        )
    if len(rstrip_hits) > 1:
        occ = [i + 1 for i in rstrip_hits]
        return EditMatch(
            ok=False,
            error=f"Fragment old_str (po pominięciu spacji na końcu linii) występuje {len(occ)} razy (linie: {', '.join(map(str, occ[:6]))}). Podaj szerszy kontekst.",
            ambiguous_lines=occ,
        )

    # 4. Dopasowanie elastyczne na jednolitym wcięciu (indent-flexible + automatyczne przeindeksowanie new_str)
    old_indent = _common_indent(old_lines)
    old_dedented = [_strip_prefix(ln, old_indent).rstrip(" \t") for ln in old_lines]
    if any(ln.strip() for ln in old_dedented):
        indent_hits: list[tuple[int, str]] = []
        for i in range(0, len(orig_lines) - span + 1):
            window = orig_lines[i: i + span]
            win_indent = _common_indent(window)
            win_dedented = [_strip_prefix(ln, win_indent).rstrip(" \t") for ln in window]
            if win_dedented == old_dedented:
                indent_hits.append((i, win_indent))
        if len(indent_hits) == 1:
            idx, win_indent = indent_hits[0]
            new_lines = new_norm.splitlines()
            reindented = "\n".join(_reindent_lines(new_lines, old_indent, win_indent))
            return EditMatch(
                ok=True,
                updated=_replace_span(orig_lines_ke, idx, span, reindented),
                strategy="indent_flexible",
                match_line=idx + 1,
            )
        if len(indent_hits) > 1:
            occ = [i + 1 for i, _ in indent_hits]
            return EditMatch(
                ok=False,
                error=f"Fragment old_str (z innym wcięciem) występuje {len(occ)} razy (linie: {', '.join(map(str, occ[:6]))}). Podaj szerszy, unikalny kontekst.",
                ambiguous_lines=occ,
            )

    # 5. Brak dopasowania — zwróć najbliższy blok jako diagnostykę dla modelu
    closest_rng, snippet = find_closest_block(original, old_norm)
    near_hint = ""
    first_nonempty = next((ln.strip() for ln in old_norm.splitlines() if ln.strip()), "")
    if first_nonempty:
        near = [i for i, ln in enumerate(orig_lines, 1) if first_nonempty in ln]
        if near:
            near_hint = f" Zbliżony fragment jest w okolicy linii: {', '.join(map(str, near[:3]))}."
    if closest_rng:
        near_hint += f" Najbardziej zbliżony blok: linie {closest_rng[0]}-{closest_rng[1]} (zobacz closest_snippet)."
    return EditMatch(
        ok=False,
        error=(
            "Nie znaleziono dokładnego fragmentu old_str "
            "(sprawdź wcięcia; numery linii z read_file nie są częścią pliku)."
            + near_hint
            + " Odczytaj plik ponownie lub użyj replace_lines."
        ),
        closest_lines=closest_rng,
        closest_snippet=snippet,
    )


def replace_line_range(
    original: str,
    start_line: int,
    end_line: int,
    new_str: str,
    expected_first_line: str = "",
) -> EditMatch:
    """Deterministyczna zamiana zakresu linii 1-based [start_line, end_line] (włącznie)."""
    try:
        s_ln = int(start_line)
        e_ln = int(end_line)
    except (TypeError, ValueError):
        return EditMatch(ok=False, error="start_line i end_line muszą być liczbami całkowitymi (>= 1).")
    if not isinstance(new_str, str):
        return EditMatch(ok=False, error="new_str musi być tekstem.")

    orig_lines_ke = original.splitlines(keepends=True)
    total = len(orig_lines_ke)
    if total == 0:
        return EditMatch(ok=False, error="Plik jest pusty — użyj write_file.")
    if s_ln < 1 or e_ln < s_ln or e_ln > total:
        return EditMatch(
            ok=False,
            error=f"Niepoprawny zakres linii {s_ln}..{e_ln} (plik ma {total} linii).",
        )

    if expected_first_line:
        actual_first = orig_lines_ke[s_ln - 1].rstrip("\r\n")
        if expected_first_line.strip() not in actual_first:
            return EditMatch(
                ok=False,
                error=(
                    f"Bezpiecznik expected_first_line nie pasuje w linii {s_ln}: "
                    f"oczekiwano fragmentu {expected_first_line.strip()!r}, na dysku jest {actual_first.strip()!r}. "
                    "Odczytaj aktualny plik przez read_file."
                ),
            )

    new_norm = new_str.replace("\r\n", "\n")
    stripped_new, new_was_numbered = strip_read_file_line_numbers(new_norm)
    if new_was_numbered:
        new_norm = stripped_new
    updated = _replace_span(orig_lines_ke, s_ln - 1, e_ln - s_ln + 1, new_norm)
    return EditMatch(ok=True, updated=updated, strategy="line_range", match_line=s_ln)
