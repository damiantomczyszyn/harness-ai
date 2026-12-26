"""Protokół komunikacji z modelem, parser akcji JSON/<tool_call>, prompty i stan wątków.

Odpowiedzialność modułu:
- Wyciąganie akcji JSON z odpowiedzi web-chatu (priorytet <pre>, obsługa <tool_call> Qwena,
  usuwanie bloków <think>/<thinking>/<thought>/<reasoning>, naprawa końcowych przecinków).
- Szablony SYSTEM_PROMPT / COMPACT_SYSTEM_PROMPT oraz formatowanie WYNIKU NARZĘDZIA.
- Wieloliniowe wczytywanie zadań (`read_task`), logowanie sesji (`RunLogger`) i
  przypisanie wątków czatu do projektów (`ThreadStore`).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

from harness.config import IS_WINDOWS, MAX_PAYLOAD_CHARS
from harness.payload import fit_tool_result_payload, make_code_fence

# ==============================================================================
# 1. PARSER AKCJI (ODPORNY NA RENDERING MARKDOWN -> HTML I BLOKI THINKING)
# ==============================================================================

_JSON_DECODER = json.JSONDecoder(strict=False)  # toleruje surowe nowe linie w stringach

KNOWN_TOOL_NAMES: set[str] = {
    "list_files",
    "repo_map",
    "outline_file",
    "read_file",
    "read_files",
    "search_text",
    "replace_in_file",
    "multi_replace_in_file",
    "replace_lines",
    "write_file",
    "delete_file",
    "get_diff",
    "run_command",
    "done",
    "verdict",
}

_TRAILING_COMMA_RX = re.compile(r",(\s*[}\]])")
_TOOL_CALL_TAG_RX = re.compile(r"(?is)<tool_call>\s*(.*?)\s*</tool_call>")
_THINK_TAG_RX = re.compile(r"(?is)<(?:think|thinking|thought|reasoning)>.*?</(?:think|thinking|thought|reasoning)>")
_THINK_CLOSE_RX = re.compile(r"(?i)</(?:think|thinking|thought|reasoning)>")


def _is_action_dict(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("tool"), str):
        return True
    # Natywny format tool-calling Qwena / Hermesa: {"name": "read_file", "arguments": {...}}
    # Akceptujemy wyłącznie znane narzędzia, aby przypadkowy JSON (np. package.json) nie odpalił akcji.
    for alias in ("name", "function"):
        val = obj.get(alias)
        if isinstance(val, str) and val.strip() in KNOWN_TOOL_NAMES:
            return True
    return False


def _scan_json_objects(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        start = text.find("{", idx)
        if start == -1:
            break
        try:
            obj, end = _JSON_DECODER.raw_decode(text, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if _is_action_dict(obj):
            found.append(obj)
            idx = end
        else:
            idx = start + 1
    return found


def _scan_json_actions(text: str) -> list[dict[str, Any]]:
    # 1. Priorytet dla bloków <tool_call>...</tool_call> (częsty format modeli Qwen 3.x)
    tc_found: list[dict[str, Any]] = []
    if "<tool_call" in text.lower():
        for m in _TOOL_CALL_TAG_RX.finditer(text):
            inner = m.group(1)
            hits = _scan_json_objects(inner)
            if not hits:
                hits = _scan_json_objects(_TRAILING_COMMA_RX.sub(r"\1", inner))
            tc_found.extend(hits)
        if tc_found:
            return tc_found

    found = _scan_json_objects(text)
    if found:
        return found
    # 2. Naprawa częstego błędu lokalnych modeli: końcowy przecinek przed } lub ]
    repaired = _TRAILING_COMMA_RX.sub(r"\1", text)
    if repaired != text:
        return _scan_json_objects(repaired)
    return []


def _strip_think_tags(text: str) -> str:
    """Usuwa bloki rozumowania <think>/<thinking>/<thought>/<reasoning> (Qwen / DeepSeek-R1)."""
    if not text:
        return text
    low = text.lower()
    if not any(tag in low for tag in ("<think", "</think", "<thought", "</thought", "<reason", "</reason")):
        return text
    cleaned = _THINK_TAG_RX.sub("", text)
    # Gdy model przerwał lub UI zawiera tylko końcówkę </think>, bierz część PO ostatnim tagu zamykającym
    last_close = None
    for m in _THINK_CLOSE_RX.finditer(cleaned):
        last_close = m
    if last_close is not None:
        cleaned = cleaned[last_close.end():]
    return cleaned


def extract_actions(raw_text: str, code_blocks: list[str]) -> list[dict[str, Any]]:
    """Wszystkie akcje: najpierw z surowych bloków <pre> (priorytet), potem z tekstu (po usunięciu <think>)."""
    from_blocks: list[dict[str, Any]] = []
    for block in code_blocks or []:
        cleaned_block = _strip_think_tags(block or "")
        from_blocks.extend(_scan_json_actions(cleaned_block))
    if from_blocks:
        return from_blocks
    return _scan_json_actions(_strip_think_tags(raw_text or ""))


def extract_action(raw_text: str, code_blocks: list[str]) -> dict[str, Any] | None:
    actions = extract_actions(raw_text, code_blocks)
    return actions[0] if actions else None


def normalize_action(action: dict[str, Any]) -> tuple[str, dict[str, Any], str | None]:
    tool = str(action.get("tool") or action.get("name") or action.get("function") or "").strip()
    if not tool:
        return "", {}, 'Pole "tool" jest puste.'
    args: Any = None
    for key in ("args", "arguments", "parameters"):
        if key in action and action[key] is not None:
            args = action[key]
            break
    if isinstance(args, str) and args.strip().startswith("{"):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            pass
    if args is None:
        args = {k: v for k, v in action.items() if k not in {"tool", "name", "function", "args", "arguments", "parameters"}}
    if not isinstance(args, dict):
        return tool, {}, 'Pole "args" musi być obiektem JSON.'
    return tool, args, None


# ==============================================================================
# 2. PROMPTY SYSTEMOWE I FORMATOWANIE WYNIKÓW NARZĘDZI
# ==============================================================================

SYSTEM_PROMPT = """Jesteś autonomicznym agentem programistycznym. Działasz WYŁĄCZNIE wewnątrz jednego katalogu projektu (i jego podkatalogów) za pomocą narzędzi opisanych niżej. Nie masz innego dostępu do komputera.
Pracujesz w pętli: ANALIZA -> EDYCJA -> URUCHOMIENIE/TESTY -> ODCZYT LOGÓW (exit_code, stdout, stderr) -> POPRAWKA -> WERYFIKACJA.

ŚRODOWISKO (wykryte automatycznie):
{environment}

NARZĘDZIA (pole "args"):
1. list_files      {"path": ".", "max_depth": 3, "file_glob": "*.cs"}
2. repo_map        {"path": ".", "max_files": 40} (mapa plików + głównych klas/funkcji w 1 turze)
3. outline_file    {"path": "src/App.cs"} (lista klas/metod/funkcji z numerami linii)
4. search_text     {"pattern": "regex", "path": ".", "file_glob": "*.py", "ignore_case": false, "context_lines": 0}
5. read_file       {"path": "src/app.py", "start_line": 1, "end_line": 250} (lub {"path": "src/app.py", "around_line": 80, "context": 25})
   (wynik ma numery linii "  12 | kod" — numery NIE są częścią pliku)
6. read_files      {"paths": ["src/a.cs", "tests/a_test.cs"], "max_lines_per_file": 120} (odczyt do 6 małych plików w 1 turze)
7. replace_in_file {"path": "src/app.py", "old_str": "dokładny, unikalny fragment", "new_str": "nowy fragment"}
8. multi_replace_in_file {"path": "src/app.py", "edits": [{"old_str": "a", "new_str": "b"}, {"old_str": "c", "new_str": "d"}]}
9. replace_lines   {"path": "src/app.py", "start_line": 10, "end_line": 15, "new_str": "nowy blok", "expected_first_line": "def foo("}
10. write_file     {"path": "nowy_plik.py", "content": "pełna treść pliku"}
11. delete_file    {"path": "stary_plik.py"}
12. get_diff       {"path": "."}
13. run_command    {"command": "python -m pytest -q", "timeout": 60}
14. done           {"summary": "co zrobiono, wynik końcowych testów, wskazówki dla użytkownika"}

FORMAT ODPOWIEDZI (BEZWZGLĘDNY):
- Każda odpowiedź to DOKŁADNIE JEDEN blok kodu ```json z JEDNYM obiektem {"tool": "...", "args": {...}}, np.:
```json
{"tool": "read_file", "args": {"path": "main.py", "start_line": 1, "end_line": 120}}
```
- Żadnego tekstu przed ani po bloku i nigdy kilku bloków. Wyjaśnienia dla użytkownika umieszczaj WYŁĄCZNIE w "summary" narzędzia done.
- JSON musi być poprawny: cudzysłów w stringu jako \\", backslash jako \\\\, nowa linia jako \\n. Zachowuj dokładne wcięcia kodu.
- Po każdej akcji otrzymasz "WYNIK NARZĘDZIA" — dopiero wtedy wybierz następną akcję.

ZASADY PRACY:
- Ścieżki podawaj względem katalogu projektu (np. "src/app.py"). Nigdy "..", ścieżki absolutne ani "~".
- Nie zgaduj zawartości plików — najpierw je przeczytaj. Przed replace_in_file odczytaj aktualny fragment.
- Preferuj replace_in_file; write_file tylko dla nowych plików lub przepisania małego pliku.
- PO KAŻDEJ ZMIANIE KODU uruchom testy / kompilację / program przez run_command i przeczytaj exit_code, stdout i stderr.
- Gdy coś nie działa (wyjątek, nieprzechodzący test, błąd składni), zdiagnozuj przyczynę z logów, popraw kod i uruchom ponownie.
- Wywołaj done DOPIERO, gdy logi z konsoli potwierdzą, że rozwiązanie działa (np. testy z exit_code 0).
"""

COMPACT_SYSTEM_PROMPT = """Jesteś lokalnym agentem programistycznym w jednym katalogu projektu. Pętla: analiza -> edycja -> testy -> logi -> poprawka -> done.
ŚRODOWISKO:
{environment}
NARZĘDZIA ("tool" + "args"):
list_files(path,max_depth,file_glob) | repo_map(path,max_files) | outline_file(path) | search_text(pattern,path,file_glob,ignore_case,context_lines) | read_file(path,start_line,end_line,around_line,context) | read_files(paths,max_lines_per_file) | replace_in_file(path,old_str,new_str) | multi_replace_in_file(path,edits) | replace_lines(path,start_line,end_line,new_str,expected_first_line) | write_file(path,content) | delete_file(path) | get_diff(path) | run_command(command,timeout) | done(summary)
FORMAT: WYŁĄCZNIE 1 blok ```json z 1 obiektem {"tool":"...","args":{...}}, zero tekstu poza blokiem; wyjaśnienia tylko w done.summary.
ZASADY: ścieżki względne (bez .., ~, absolutnych); najpierw czytaj plik; po edycji uruchom testy przez run_command i sprawdź exit_code/stdout/stderr; done dopiero po weryfikacji.
"""

PROTOCOL_REMINDER = (
    "Odpowiedz DOKŁADNIE jednym blokiem ```json z jednym obiektem "
    '{"tool": "...", "args": {...}} — bez tekstu poza blokiem; '
    "wyjaśnienia tylko w done.summary."
)


def build_system_prompt(sandbox: Any, style: str = "standard") -> str:
    template = COMPACT_SYSTEM_PROMPT if style == "compact" else SYSTEM_PROMPT
    prompt = template.replace("{environment}", "\n".join(sandbox.describe_environment()))
    ctx_block = sandbox.render_project_context() if hasattr(sandbox, "render_project_context") else ""
    if ctx_block:
        prompt = f"{prompt.rstrip()}\n\n{ctx_block}\n"
    return prompt


def _fence(text: str, lang: str = "json") -> str:
    return make_code_fence(text, lang)


def format_tool_result(
    tool: str,
    result: dict[str, Any],
    note: str = "",
    max_payload_chars: int = MAX_PAYLOAD_CHARS,
) -> str:
    hint = "Przeanalizuj wynik."
    if tool == "run_command":
        if result.get("rejected"):
            hint = "Komenda została odrzucona przez sandbox — użyj dozwolonej formy (patrz ograniczenia run_command)."
        elif "exit_code" not in result:
            hint = "Komenda nie została uruchomiona — wybierz inną akcję albo zakończ przez done z wyjaśnieniem."
        elif result.get("exit_code") not in (0, None) or result.get("error"):
            hint = (
                "Komenda zakończyła się błędem — zdiagnozuj przyczynę na podstawie stderr/stdout, "
                "popraw kod i uruchom ponownie."
            )
        else:
            hint = "Komenda zakończyła się sukcesem (exit_code 0) — zweryfikuj, czy to potwierdza rozwiązanie."
    elif not result.get("ok", True):
        hint = "Narzędzie zwróciło błąd — popraw argumenty lub odczytaj plik ponownie."
    rendered, _trimmed = fit_tool_result_payload(
        tool=tool,
        result=result,
        hint=hint,
        protocol_reminder=PROTOCOL_REMINDER,
        max_payload_chars=max_payload_chars,
        note=note,
    )
    return rendered


# ==============================================================================
# 3. WEJŚCIE UŻYTKOWNIKA, LOGI SESJI I ZAPAMIĘTYWANIE WĄTKÓW
# ==============================================================================


def _drain_stdin() -> None:
    """Wyrzuca z bufora konsoli resztki wklejonego tekstu, by nie wpadły w pytanie [y/N]."""
    if not IS_WINDOWS:
        return
    try:
        import msvcrt  # type: ignore[import-not-found]
        while msvcrt.kbhit():
            msvcrt.getwch()
    except Exception:
        pass


def read_task(
    prompt_text: str = "Polecenie dla agenta (wieloliniowe; zakończ linią END, '/help' = komendy, 'exit' = wyjście):",
    input_func: Callable[[str], str] | None = None,
    echo: Callable[..., None] = print,
    terminator: str = "END",
) -> str | None:
    """Wczytuje wieloliniowy prompt zakończony linią END. Komendy /slash w 1. linii zwracane są od razu. None = wyjście."""
    inp = input_func or input
    echo(prompt_text)
    lines: list[str] = []
    while True:
        try:
            line = inp("> " if not lines else "... ")
        except EOFError:
            if not lines:
                return None
            break
        if line.strip() == terminator:
            break
        if not lines and line.strip().lower() in {"exit", "quit"}:
            return None
        if not lines and line.strip().startswith("/"):
            return line.strip()
        lines.append(line.rstrip("\r"))
    return "\n".join(lines).strip()


def _pause_for_hint(input_func: Callable[[str], str] | None, echo: Callable[..., None], reason: str) -> str | None:
    echo(f"\n[PAUZA] {reason}")
    try:
        hint = read_task(
            "Podpowiedź dla agenta (zakończ linią END; samo END = przerwij zadanie):",
            input_func=input_func,
            echo=echo,
        )
    except KeyboardInterrupt:
        return None
    return hint or None


class RunLogger:
    """Dopisuje pełny przebieg sesji (prompty, odpowiedzi, wyniki narzędzi) do lokalnego pliku .log."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, title: str, body: str = "") -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n===== {stamp} | {title} =====\n{body}\n")


class ThreadStore:
    """Trwałe przypisanie: (profil, katalog projektu) -> URL wątku czatu."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @staticmethod
    def key(profile: str, root: Path) -> str:
        return f"{profile}::{os.path.normcase(str(Path(root).resolve()))}"

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self, profile: str, root: Path) -> str | None:
        entry = self._load().get(self.key(profile, root))
        return entry.get("url") if isinstance(entry, dict) else None

    def set(self, profile: str, root: Path, url: str) -> None:
        data = self._load()
        data[self.key(profile, root)] = {"url": url, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def list_all(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for k, v in sorted(self._load().items()):
            if not isinstance(v, dict):
                continue
            prof, _, ws = k.partition("::")
            out.append({
                "key": k,
                "profile": prof,
                "workspace": ws,
                "url": str(v.get("url") or ""),
                "updated": str(v.get("updated") or ""),
            })
        return out

    def remove(self, profile: str, root: Path) -> bool:
        data = self._load()
        k = self.key(profile, root)
        if k not in data:
            return False
        del data[k]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True

    def clear(self) -> int:
        data = self._load()
        n = len(data)
        if self.path.is_file():
            self.path.unlink()
        return n
