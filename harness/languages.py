"""Wsparcie wielojęzykowe (Python, C#/.NET, PowerShell, HTML/CSS/JS/TS), BOM, walidacja składni i VS Code."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

EXTRA_IGNORED_DIRS = {
    ".vs",
    "TestResults",
    "BenchmarkDotNet.Artifacts",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".parcel-cache",
    "coverage",
    ".turbo",
    ".cache",
}

SUPPORTED_LANGS = ("auto", "python", "csharp", "powershell", "web")


# ==============================================================================
# 1. ODCZYT / ZAPIS Z ZACHOWANIEM UTF-8 BOM I KOŃCÓW LINII (C#, PowerShell, Windows)
# ==============================================================================


def read_text_with_meta(path: Path, errors: str = "strict") -> tuple[str, str, bool]:
    """Czyta plik UTF-8, zwraca (tekst z '\\n' bez BOM, styl końca linii, czy miał UTF-8 BOM)."""
    raw_bytes = path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    if has_bom:
        raw_bytes = raw_bytes[3:]
    raw = raw_bytes.decode("utf-8", errors=errors)
    newline = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), newline, has_bom


def write_text_with_meta(path: Path, text: str, newline: str = "\n", has_bom: bool = False) -> None:
    """Zapisuje plik UTF-8 z zachowaniem oryginalnych końców linii oraz ewentualnego UTF-8 BOM."""
    data = text.replace("\r\n", "\n")
    if newline != "\n":
        data = data.replace("\n", newline)
    encoded = (b"\xef\xbb\xbf" if has_bom else b"") + data.encode("utf-8")
    path.write_bytes(encoded)


# ==============================================================================
# 2. DETEKCJA JĘZYKÓW I NARZĘDZI W WORKSPACE
# ==============================================================================


def _scan_workspace_extensions(root: Path, ignored_dirs: set[str], max_files: int = 600) -> dict[str, int]:
    ext_counts: dict[str, int] = {}
    specials: dict[str, int] = {}
    base_depth = len(root.parts)
    seen = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        curr = Path(current)
        depth = len(curr.parts) - base_depth
        dirs[:] = [d for d in dirs if d not in ignored_dirs]
        if depth >= 3:
            dirs[:] = []
        for fname in files:
            seen += 1
            low = fname.lower()
            if low.endswith(".tests.ps1"):
                specials["pester"] = specials.get("pester", 0) + 1
            ext = Path(low).suffix
            if ext:
                ext_counts[ext] = ext_counts.get(ext, 0) + 1
            if seen >= max_files:
                break
        if seen >= max_files:
            break
    ext_counts.update({f"__special_{k}": v for k, v in specials.items()})
    return ext_counts


def detect_workspace_languages(root: Path, ignored_dirs: set[str]) -> list[str]:
    """Zwraca uporządkowaną listę wykrytych stosów: python, csharp, powershell, web."""
    counts = _scan_workspace_extensions(root, ignored_dirs)
    langs: list[str] = []

    if (
        counts.get(".py", 0) > 0
        or (root / "pyproject.toml").is_file()
        or (root / "requirements.txt").is_file()
        or (root / "manage.py").is_file()
    ):
        langs.append("python")

    if (
        counts.get(".cs", 0) > 0
        or counts.get(".csproj", 0) > 0
        or counts.get(".sln", 0) > 0
        or counts.get(".slnx", 0) > 0
        or (root / "Directory.Build.props").is_file()
    ):
        langs.append("csharp")

    if (
        counts.get(".ps1", 0) > 0
        or counts.get(".psm1", 0) > 0
        or counts.get(".psd1", 0) > 0
    ):
        langs.append("powershell")

    if (
        counts.get(".html", 0) > 0
        or counts.get(".htm", 0) > 0
        or counts.get(".js", 0) > 0
        or counts.get(".mjs", 0) > 0
        or counts.get(".ts", 0) > 0
        or counts.get(".jsx", 0) > 0
        or counts.get(".tsx", 0) > 0
        or counts.get(".css", 0) > 0
        or (root / "package.json").is_file()
    ):
        langs.append("web")

    return langs


def _inspect_csproj_details(root: Path) -> list[str]:
    details: list[str] = []
    csprojs = list(root.glob("*.csproj")) + list(root.glob("*/*.csproj"))
    if not csprojs:
        return details
    frameworks: set[str] = set()
    test_libs: set[str] = set()
    for p in csprojs[:8]:
        try:
            text = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for m in re.findall(r"<TargetFrameworks?>([^<]+)</TargetFrameworks?>", text, flags=re.IGNORECASE):
            for fw in m.split(";"):
                if fw.strip():
                    frameworks.add(fw.strip())
        low = text.lower()
        for lib in ("xunit", "nunit", "mstest"):
            if lib in low:
                test_libs.add(lib)
    if frameworks:
        details.append(f"TargetFramework: {', '.join(sorted(frameworks)[:4])}")
    if test_libs:
        details.append(f"testy .NET ({', '.join(sorted(test_libs))})")
    return details


def _inspect_package_json(root: Path) -> list[str]:
    pkg = root / "package.json"
    if not pkg.is_file():
        return []
    try:
        data = json.loads(pkg.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return ["package.json (Node)"]
    if not isinstance(data, dict):
        return ["package.json (Node)"]
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    deps = set()
    for sec in ("dependencies", "devDependencies"):
        if isinstance(data.get(sec), dict):
            deps.update(k.lower() for k in data[sec])
    parts = ["package.json (Node)"]
    safe_scripts = [s for s in ("test", "lint", "typecheck", "build", "check") if s in scripts]
    if safe_scripts:
        parts.append("skrypty: " + ", ".join(f"`npm run {s}`" if s != "test" else "`npm test`" for s in safe_scripts))
    if "vitest" in deps:
        parts.append("Vitest -> `npx vitest run` (NIE samo `vitest`)")
    elif "jest" in deps:
        parts.append("Jest -> `npx jest --watchAll=false`")
    if "typescript" in deps or (root / "tsconfig.json").is_file():
        parts.append("TypeScript -> `npx tsc --noEmit`")
    if "eslint" in deps:
        parts.append("ESLint -> `npx eslint .`")
    return [" — ".join(parts)]


def find_working_powershell() -> str:
    """Zwraca nazwę działającej binarki PowerShell (omija stuby WindowsApps z WinError 1920)."""
    for candidate in ("pwsh", "powershell"):
        found = shutil.which(candidate)
        if not found:
            continue
        low = found.lower()
        if "\\microsoft\\windowsapps\\" in low:
            # Windows App Execution Alias może rzucić WinError 1920 — sprawdź, czy da się go odczytać
            try:
                Path(found).stat()
                with open(found, "rb") as fh:
                    fh.read(2)
            except OSError:
                continue
        return candidate
    return ""


def detect_multilang_tools(
    root: Path,
    ignored_dirs: set[str],
    project_python: Path | None = None,
    allow_pwsh: bool = False,
    lang_hint: str = "auto",
) -> tuple[list[str], list[str]]:
    """Zwraca (wykryte_języki, opisy_narzędzi_i_komend_weryfikacyjnych)."""
    langs = detect_workspace_languages(root, ignored_dirs)
    if lang_hint != "auto" and lang_hint not in langs:
        langs.insert(0, lang_hint)

    found: list[str] = []
    counts = _scan_workspace_extensions(root, ignored_dirs)

    def has(name: str) -> bool:
        return (root / name).exists()

    # --- Python
    pytest_available = False
    if project_python is not None:
        venv_root = Path(project_python).parent.parent
        if (venv_root / "Lib" / "site-packages" / "pytest").is_dir() or any(
            venv_root.glob("lib/python*/site-packages/pytest")
        ):
            pytest_available = True

    if has("manage.py"):
        found.append("manage.py (Django) — testy: `python manage.py test` (NIE runserver)")
    pyproject_pytest = False
    if has("pyproject.toml"):
        try:
            pyproject_pytest = "[tool.pytest" in (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    if has("pytest.ini") or has("conftest.py") or pyproject_pytest or pytest_available:
        found.append(
            "pytest — `python -m pytest -q`"
            + ("" if pytest_available or project_python is None else " (pytest nie znaleziony w .venv projektu)")
        )
    elif has("tests") or any(root.glob("test_*.py")) or any(root.glob("*_test.py")):
        found.append("testy unittest — `python -m unittest discover -v`")
    for name in ("pyproject.toml", "setup.py", "requirements.txt", "tox.ini"):
        if has(name):
            found.append(name)

    # --- C# / .NET
    if "csharp" in langs:
        cs_details = _inspect_csproj_details(root)
        dotnet_ok = shutil.which("dotnet") is not None
        detail_str = f" ({'; '.join(cs_details)})" if cs_details else ""
        if dotnet_ok:
            found.append(f"C#/.NET{detail_str} — `dotnet build --nologo`, `dotnet test --nologo` (NIE `dotnet watch`)")
        else:
            found.append(f"C#/.NET{detail_str} — brak `dotnet` w PATH")

    # --- PowerShell
    if "powershell" in langs:
        has_pester = counts.get("__special_pester", 0) > 0
        pwsh_bin = find_working_powershell()
        if allow_pwsh and pwsh_bin:
            cmd_hint = (
                f"`{pwsh_bin} -NoProfile -NonInteractive -Command \"Invoke-Pester -Output Detailed\"`"
                if has_pester
                else f"`{pwsh_bin} -NoProfile -NonInteractive -File <skrypt.ps1>` / `Invoke-ScriptAnalyzer`"
            )
            found.append(f"PowerShell (--allow-pwsh aktywne) — {cmd_hint}")
        else:
            found.append(
                "PowerShell (.ps1/.psm1) — wykonanie pwsh w run_command wymaga flagi `--allow-pwsh` "
                "(automatyczna walidacja nawiasów/BOM działa przy edycji)"
            )

    # --- HTML / CSS / JS / TS
    if has("package.json"):
        found.extend(_inspect_package_json(root))
    elif "web" in langs:
        web_bits: list[str] = []
        if counts.get(".js", 0) or counts.get(".mjs", 0):
            web_bits.append("JS — składnia: `node --check <plik.js>`" if shutil.which("node") else "JS (brak `node` w PATH)")
        if counts.get(".html", 0) or counts.get(".htm", 0):
            web_bits.append("HTML (automatyczna walidacja tagów po edycji)")
        if counts.get(".css", 0):
            web_bits.append("CSS")
        if web_bits:
            found.append("Web: " + ", ".join(web_bits))

    # --- Inne popularne ekosystemy
    if has("go.mod"):
        found.append("go.mod — `go test ./...`")
    if has("Cargo.toml"):
        found.append("Cargo.toml — `cargo test`")
    if has("Makefile"):
        found.append("Makefile")
    if has(".git"):
        found.append("repozytorium git")

    return langs, found


# ==============================================================================
# 3. ZERO-SHELL WALIDACJA SKŁADNI PO EDYCJI (Python, JSON, XML/CSPROJ, HTML, C#/PS/JS)
# ==============================================================================

_HTML_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class _HtmlBalanceChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[tuple[str, int]] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t not in _HTML_VOID_TAGS:
            self.stack.append((t, self.getpos()[0]))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _HTML_VOID_TAGS:
            return
        if not self.stack:
            self.errors.append(f"Nieoczekiwany tag zamykający </{t}> (linia {self.getpos()[0]})")
            return
        if self.stack[-1][0] == t:
            self.stack.pop()
            return
        # Spróbuj odnaleźć pasujący tag wyżej na stosie (np. brakujący </p> lub </li>)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == t:
                unclosed = ", ".join(f"<{x}> (linia {ln})" for x, ln in self.stack[i + 1:])
                self.errors.append(f"Niedomknięte tagi przed </{t}> (linia {self.getpos()[0]}): {unclosed}")
                del self.stack[i:]
                return
        self.errors.append(f"Niedopasowany tag zamykający </{t}> (linia {self.getpos()[0]})")


def _check_brace_balance(text: str, lang: str) -> str | None:
    """Lekki skaner bilansu (), [], {} odporny na stringi i komentarze (C#, PowerShell, JS/TS, CSS)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    closers = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []
    i = 0
    n = len(text)
    line = 1
    in_str: str | None = None
    in_line_comment = False
    in_block_comment: str | None = None  # "*/" lub "#>"

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if ch == "\n":
            line += 1
            in_line_comment = False
            if in_str in {'"', "'"} and lang != "powershell":
                in_str = None
            i += 1
            continue

        if in_line_comment:
            i += 1
            continue

        if in_block_comment:
            if ch + nxt == in_block_comment:
                in_block_comment = None
                i += 2
            else:
                i += 1
            continue

        if in_str:
            if lang == "powershell":
                if ch == "`" and in_str == '"' and i + 1 < n:
                    i += 2
                    continue
                if ch == in_str and nxt == in_str:
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            else:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            i += 1
            continue

        # Komentarze
        if lang == "powershell":
            if ch == "<" and nxt == "#":
                in_block_comment = "#>"
                i += 2
                continue
            if ch == "#":
                in_line_comment = True
                i += 1
                continue
        else:
            if ch == "/" and nxt == "/":
                in_line_comment = True
                i += 2
                continue
            if ch == "/" and nxt == "*":
                in_block_comment = "*/"
                i += 2
                continue

        # Stringi (JS template literals `, normalne " i ')
        if ch in {'"', "'"} or (lang == "js" and ch == "`"):
            # W C# pomijamy apostrofy wewnątrz verbatim/char — normalny char literal 'x' zamyka się poprawnie
            in_str = ch
            i += 1
            continue

        if ch in pairs:
            stack.append((ch, line))
        elif ch in closers:
            if not stack:
                return f"Nieoczekiwany znak '{ch}' (linia {line})"
            top, top_line = stack[-1]
            if top != closers[ch]:
                return f"Niezgodny nawias '{ch}' (linia {line}) — oczekiwano zamknięcia '{top}' z linii {top_line}"
            stack.pop()
        i += 1

    if stack:
        top, top_line = stack[-1]
        return f"Niezamknięty nawias '{top}' (linia {top_line})"
    return None


# ==============================================================================
# 3B. INDEKS SYMBOLI PLIKU (outline_file — oszczędza okno kontekstowe dla Qwena)
# ==============================================================================

_CS_SYMBOL_RX = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|partial|readonly|new|extern)\s+)*"
    r"(?:(namespace)\s+([A-Za-z0-9_.]+)|"
    r"(class|struct|record|interface|enum)\s+([A-Za-z_][A-Za-z0-9_<>,\s]*)|"
    r"([A-Za-z_][A-Za-z0-9_<>\[\]?.,]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:=>|\{|$))"
)
_CS_SKIP_NAMES = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed", "return", "throw", "new"}

_PS_SYMBOL_RX = re.compile(
    r"(?i)^\s*(?:(function|filter|workflow|class|enum)\s+([A-Za-z0-9_:\-]+)|"
    r"(Describe|Context|It)\s+['\"]([^'\"]{1,80})['\"])"
)

_JS_SYMBOL_RX = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?"
    r"(?:(class)\s+([A-Za-z_$][A-Za-z0-9_$]*)|"
    r"(?:async\s+)?(function)\s*\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)|"
    r"(const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>|"
    r"(?:export\s+)?(interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*))"
)

_HTML_OUTLINE_RX = re.compile(
    r"(?i)<(title|h[1-3]|form|section|main|header|footer|nav|script|style)\b([^>]*)>"
)
_HTML_ID_RX = re.compile(r"""(?i)\bid\s*=\s*["']([^"']{1,60})["']""")
_HTML_SRC_RX = re.compile(r"""(?i)\bsrc\s*=\s*["']([^"']{1,80})["']""")


def outline_file_symbols(path: Path, text: str, max_items: int = 120) -> list[str]:
    """Zwraca zwięzłą listę symboli (klasy, funkcje, metody, sekcje HTML) z numerami linii."""
    ext = path.suffix.lower()
    out: list[str] = []

    if ext == ".py":
        try:
            tree = ast.parse(text, filename=path.name)
        except SyntaxError as exc:
            return [f"[SyntaxError linia {exc.lineno}: {exc.msg}]"]

        def walk_body(nodes: list[ast.stmt], indent: str = "") -> None:
            for node in nodes:
                if len(out) >= max_items:
                    return
                if isinstance(node, ast.ClassDef):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"L{node.lineno}-L{end}: {indent}class {node.name}")
                    walk_body(node.body, indent + "  ")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    arg_names = [a.arg for a in node.args.args[:6]]
                    sig = ", ".join(arg_names) + (", ..." if len(node.args.args) > 6 else "")
                    out.append(f"L{node.lineno}-L{end}: {indent}{prefix} {node.name}({sig})")

        walk_body(tree.body)
        return out

    lines = text.splitlines()
    if ext == ".cs":
        for idx, line in enumerate(lines, 1):
            m = _CS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: namespace {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: {m.group(3)} {m.group(4).strip()}")
            elif m.group(6) and m.group(6) not in _CS_SKIP_NAMES:
                out.append(f"L{idx}: method {m.group(5)} {m.group(6)}(...)")
            if len(out) >= max_items:
                break
        return out

    if ext in {".ps1", ".psm1", ".psd1"}:
        for idx, line in enumerate(lines, 1):
            m = _PS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: {m.group(1).lower()} {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: {m.group(3)} '{m.group(4)}'")
            if len(out) >= max_items:
                break
        return out

    if ext in {".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx"}:
        for idx, line in enumerate(lines, 1):
            m = _JS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: class {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: function {m.group(4)}")
            elif m.group(5):
                out.append(f"L{idx}: {m.group(5)} {m.group(6)} = (...) =>")
            elif m.group(7):
                out.append(f"L{idx}: {m.group(7)} {m.group(8)}")
            if len(out) >= max_items:
                break
        return out

    if ext in {".html", ".htm"}:
        for idx, line in enumerate(lines, 1):
            for m in _HTML_OUTLINE_RX.finditer(line):
                tag = m.group(1).lower()
                attrs = m.group(2) or ""
                idm = _HTML_ID_RX.search(attrs)
                srcm = _HTML_SRC_RX.search(attrs)
                extra = ""
                if idm:
                    extra += f" #{idm.group(1)}"
                if srcm:
                    extra += f" src={srcm.group(1)}"
                out.append(f"L{idx}: <{tag}{extra}>")
                if len(out) >= max_items:
                    return out
        return out

    # Fallback: nagłówki Markdown lub pusta lista
    if ext == ".md":
        for idx, line in enumerate(lines, 1):
            if line.startswith("#"):
                out.append(f"L{idx}: {line.strip()[:80]}")
                if len(out) >= max_items:
                    break
    return out


def check_file_syntax(path: Path, text: str) -> dict[str, Any] | None:
    """Szybka, bezpowłokowa walidacja składni dla wspieranych rozszerzeń. None = brak walidatora."""
    ext = path.suffix.lower()
    if ext == ".py":
        try:
            compile(text, path.name, "exec")
            return {"ok": True, "checker": "python"}
        except SyntaxError as exc:
            return {"ok": False, "checker": "python", "error": f"SyntaxError (linia {exc.lineno}): {exc.msg}"}

    if ext == ".json":
        try:
            json.loads(text)
            return {"ok": True, "checker": "json"}
        except json.JSONDecodeError as exc:
            return {"ok": False, "checker": "json", "error": f"JSONDecodeError (linia {exc.lineno}, kol {exc.colno}): {exc.msg}"}

    if ext in {".xml", ".csproj", ".vbproj", ".props", ".targets", ".xaml", ".resx", ".svg", ".config"}:
        try:
            ET.fromstring(text)
            return {"ok": True, "checker": "xml"}
        except ET.ParseError as exc:
            return {"ok": False, "checker": "xml", "error": f"XML ParseError: {exc}"}

    if ext in {".html", ".htm"}:
        parser = _HtmlBalanceChecker()
        try:
            parser.feed(text)
            parser.close()
        except Exception as exc:
            return {"ok": False, "checker": "html", "error": str(exc)}
        # Ignoruj typowe otwarte tagi w luźnych fragmentach, ale zgłoś niezgodności i niedomknięte script/style/div
        if parser.errors:
            return {"ok": False, "checker": "html", "error": parser.errors[0]}
        important_unclosed = [(t, ln) for t, ln in parser.stack if t in {"script", "style", "html", "head", "body", "table", "form"}]
        if important_unclosed:
            t, ln = important_unclosed[-1]
            return {"ok": False, "checker": "html", "error": f"Niezamknięty tag <{t}> (linia {ln})"}
        return {"ok": True, "checker": "html"}

    if ext in {".ps1", ".psm1", ".psd1"}:
        err = _check_brace_balance(text, "powershell")
        return {"ok": err is None, "checker": "powershell-balance", **({"error": err} if err else {})}

    if ext == ".cs":
        err = _check_brace_balance(text, "csharp")
        return {"ok": err is None, "checker": "csharp-balance", **({"error": err} if err else {})}

    if ext in {".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".css"}:
        err = _check_brace_balance(text, "js")
        return {"ok": err is None, "checker": "web-balance", **({"error": err} if err else {})}

    return None


# ==============================================================================
# 3B. INDEKS SYMBOLI PLIKU (outline_file — oszczędza okno kontekstowe dla Qwena)
# ==============================================================================

_CS_SYMBOL_RX = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|partial|readonly|new|extern)\s+)*"
    r"(?:(namespace)\s+([A-Za-z0-9_.]+)|"
    r"(class|struct|record|interface|enum)\s+([A-Za-z_][A-Za-z0-9_<>,\s]*)|"
    r"([A-Za-z_][A-Za-z0-9_<>\[\]?.,]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:=>|\{|$))"
)
_CS_SKIP_NAMES = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed", "return", "throw", "new"}

_PS_SYMBOL_RX = re.compile(
    r"(?i)^\s*(?:(function|filter|workflow|class|enum)\s+([A-Za-z0-9_:\-]+)|"
    r"(Describe|Context|It)\s+['\"]([^'\"]{1,80})['\"])"
)

_JS_SYMBOL_RX = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?"
    r"(?:(class)\s+([A-Za-z_$][A-Za-z0-9_$]*)|"
    r"(?:async\s+)?(function)\s*\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)|"
    r"(const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>|"
    r"(?:export\s+)?(interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*))"
)

_HTML_OUTLINE_RX = re.compile(
    r"(?i)<(title|h[1-3]|form|section|main|header|footer|nav|script|style)\b([^>]*)>"
)
_HTML_ID_RX = re.compile(r"""(?i)\bid\s*=\s*["']([^"']{1,60})["']""")
_HTML_SRC_RX = re.compile(r"""(?i)\bsrc\s*=\s*["']([^"']{1,80})["']""")


def outline_file_symbols(path: Path, text: str, max_items: int = 120) -> list[str]:
    """Zwraca zwięzłą listę symboli (klasy, funkcje, metody, sekcje HTML) z numerami linii."""
    ext = path.suffix.lower()
    out: list[str] = []

    if ext == ".py":
        try:
            tree = ast.parse(text, filename=path.name)
        except SyntaxError as exc:
            return [f"[SyntaxError linia {exc.lineno}: {exc.msg}]"]

        def walk_body(nodes: list[ast.stmt], indent: str = "") -> None:
            for node in nodes:
                if len(out) >= max_items:
                    return
                if isinstance(node, ast.ClassDef):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"L{node.lineno}-L{end}: {indent}class {node.name}")
                    walk_body(node.body, indent + "  ")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    arg_names = [a.arg for a in node.args.args[:6]]
                    sig = ", ".join(arg_names) + (", ..." if len(node.args.args) > 6 else "")
                    out.append(f"L{node.lineno}-L{end}: {indent}{prefix} {node.name}({sig})")

        walk_body(tree.body)
        return out

    lines = text.splitlines()
    if ext == ".cs":
        for idx, line in enumerate(lines, 1):
            m = _CS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: namespace {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: {m.group(3)} {m.group(4).strip()}")
            elif m.group(6) and m.group(6) not in _CS_SKIP_NAMES:
                out.append(f"L{idx}: method {m.group(5)} {m.group(6)}(...)")
            if len(out) >= max_items:
                break
        return out

    if ext in {".ps1", ".psm1", ".psd1"}:
        for idx, line in enumerate(lines, 1):
            m = _PS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: {m.group(1).lower()} {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: {m.group(3)} '{m.group(4)}'")
            if len(out) >= max_items:
                break
        return out

    if ext in {".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx"}:
        for idx, line in enumerate(lines, 1):
            m = _JS_SYMBOL_RX.match(line)
            if not m:
                continue
            if m.group(1):
                out.append(f"L{idx}: class {m.group(2)}")
            elif m.group(3):
                out.append(f"L{idx}: function {m.group(4)}")
            elif m.group(5):
                out.append(f"L{idx}: {m.group(5)} {m.group(6)} = (...) =>")
            elif m.group(7):
                out.append(f"L{idx}: {m.group(7)} {m.group(8)}")
            if len(out) >= max_items:
                break
        return out

    if ext in {".html", ".htm"}:
        for idx, line in enumerate(lines, 1):
            for m in _HTML_OUTLINE_RX.finditer(line):
                tag = m.group(1).lower()
                attrs = m.group(2) or ""
                idm = _HTML_ID_RX.search(attrs)
                srcm = _HTML_SRC_RX.search(attrs)
                extra = ""
                if idm:
                    extra += f" #{idm.group(1)}"
                if srcm:
                    extra += f" src={srcm.group(1)}"
                out.append(f"L{idx}: <{tag}{extra}>")
                if len(out) >= max_items:
                    return out
        return out

    # Fallback: nagłówki Markdown lub pusta lista
    if ext == ".md":
        for idx, line in enumerate(lines, 1):
            if line.startswith("#"):
                out.append(f"L{idx}: {line.strip()[:80]}")
                if len(out) >= max_items:
                    break
    return out


# ==============================================================================
# 4. INTEGRACJA Z VS CODE (.vscode/tasks.json)
# ==============================================================================


def build_vscode_tasks_config(harness_dir: Path, python_exe: Path | None = None, portable: bool = False) -> dict[str, Any]:
    """Generuje gotowy plik .vscode/tasks.json do uruchamiania harnessa z VS Code (Ctrl+Shift+P -> Run Task)."""
    if portable:
        hdir = "${workspaceFolder}"
        py = str(python_exe) if python_exe else "${workspaceFolder}/.venv/Scripts/python.exe"
        harness_script = "${workspaceFolder}/web_agent_harness.py"
        smoke_script = "${workspaceFolder}/smoke_live.py"
    else:
        hdir = str(Path(harness_dir).resolve())
        py = str(python_exe) if python_exe else str(Path(harness_dir).resolve() / ".venv" / "Scripts" / "python.exe")
        harness_script = str(Path(harness_dir).resolve() / "web_agent_harness.py")
        smoke_script = str(Path(harness_dir).resolve() / "smoke_live.py")

    return {
        "version": "2.0.0",
        "tasks": [
            {
                "label": "harness: Start Edge/Chrome (CDP 9222)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--launch-browser", "--profile", "${input:harnessProfile}"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Check CDP & DOM",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--profile", "${input:harnessProfile}", "--check"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Doctor (diagnostyka środowiska i narzędzi)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "${workspaceFolder}", "--doctor"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Probe DOM (wykryj selektory)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--profile", "${input:harnessProfile}", "--probe"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Uruchom agenta na bieżącym projekcie",
                "type": "shell",
                "command": py,
                "args": [
                    harness_script,
                    "${workspaceFolder}",
                    "--profile",
                    "${input:harnessProfile}",
                    "--cmd-policy",
                    "${input:harnessCmdPolicy}",
                ],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "dedicated", "focus": True},
            },
            {
                "label": "harness: Uruchom agenta (PowerShell --allow-pwsh)",
                "type": "shell",
                "command": py,
                "args": [
                    harness_script,
                    "${workspaceFolder}",
                    "--profile",
                    "${input:harnessProfile}",
                    "--lang",
                    "powershell",
                    "--allow-pwsh",
                ],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "dedicated", "focus": True},
            },
            {
                "label": "harness: Dual-Chat v3.1 — 2 karty (ten sam profil lub wybór kart --pick-tabs)",
                "type": "shell",
                "command": py,
                "args": [
                    harness_script,
                    "${workspaceFolder}",
                    "--dual",
                    "--profile",
                    "${input:harnessProfile}",
                    "--judge-profile",
                    "${input:harnessProfile}",
                    "--pick-tabs",
                    "--cmd-policy",
                    "${input:harnessCmdPolicy}",
                ],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "dedicated", "focus": True},
            },
            {
                "label": "harness: Dual-Chat DO ZATWIERDZENIA (--until-approved --auto-commit)",
                "type": "shell",
                "command": py,
                "args": [
                    harness_script,
                    "${workspaceFolder}",
                    "--dual",
                    "--profile",
                    "${input:harnessProfile}",
                    "--judge-profile",
                    "${input:harnessProfile}",
                    "--pick-tabs",
                    "--until-approved",
                    "--auto-commit",
                    "--cmd-policy",
                    "${input:harnessCmdPolicy}",
                ],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "dedicated", "focus": True},
            },
            {
                "label": "harness: Sprawdzenie zależności i licencji (--compliance-audit)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--compliance-audit"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Kreator konfiguracji Dual-Chat / Single (--wizard)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "${workspaceFolder}", "--wizard"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "dedicated", "focus": True},
            },
            {
                "label": "harness: Konfiguracja — efektywne ustawienia (--config-show)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "${workspaceFolder}", "--config-show"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Waliduj całą konfigurację (--validate-config)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "${workspaceFolder}", "--validate-config"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Pokaż otwarte karty CDP (--list-tabs)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--list-tabs"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Live Smoke Dual-Chat v3.1 (PowerShell + Python, 2 karty tego samego profilu)",
                "type": "shell",
                "command": py,
                "args": [
                    smoke_script,
                    "--dual",
                    "--scenario",
                    "ps-py-dual",
                    "--profile",
                    "${input:harnessProfile}",
                    "--judge-profile",
                    "${input:harnessProfile}",
                    "--tab-mode",
                    "new",
                    "--record-stats",
                ],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Live Smoke Test (bugfix na kopii sandbox/)",
                "type": "shell",
                "command": py,
                "args": [smoke_script, "--profile", "${input:harnessProfile}", "--scenario", "bugfix"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Live Smoke Test C#/.NET (csharp-bugfix)",
                "type": "shell",
                "command": py,
                "args": [smoke_script, "--profile", "${input:harnessProfile}", "--scenario", "csharp-bugfix"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Statystyki sesji (--stats)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--stats"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Lista ostatnich sesji (--sessions / --resume)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--sessions"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Dashboard HTML ze statystykami (--stats-html)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--stats-html", "dashboard.html"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Dziennik audytu (--audit)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--audit", "30"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Waliduj profile (--validate-profiles)",
                "type": "shell",
                "command": py,
                "args": [harness_script, "--validate-profiles"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Utwórz .harness.json w bieżącym projekcie",
                "type": "shell",
                "command": py,
                "args": [harness_script, "${workspaceFolder}", "--init-project-config", "--profile", "${input:harnessProfile}"],
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
            {
                "label": "harness: Testy jednostkowe harness-ai",
                "type": "shell",
                "command": py,
                "args": ["-m", "unittest", "discover", "-s", "tests", "-v"],
                "options": {"cwd": hdir},
                "group": {"kind": "test", "isDefault": True},
                "problemMatcher": [],
            },
            {
                "label": "harness: Testy E2E na bezgłowym Edge CDP (offline)",
                "type": "shell",
                "command": py,
                "args": ["-m", "unittest", "tests.test_real_cdp_e2e", "-v"],
                "options": {"cwd": hdir, "env": {"HARNESS_REAL_CDP_TESTS": "1"}},
                "problemMatcher": [],
                "presentation": {"reveal": "always", "panel": "shared"},
            },
        ],
        "inputs": [
            {
                "id": "harnessProfile",
                "type": "pickString",
                "description": "Wybierz profil web-chatu AI",
                "options": ["deepseek", "gemini", "openwebui", "qwen", "webui"],
                "default": "deepseek",
            },
            {
                "id": "harnessCmdPolicy",
                "type": "pickString",
                "description": "Polityka bezpieczeństwa komend",
                "options": ["default", "strict", "readonly"],
                "default": "default",
            },
        ],
    }


def init_vscode_workspace(target_workspace: Path, harness_dir: Path, force: bool = False) -> Path:
    """Zapisuje .vscode/tasks.json w wybranym katalogu (nie nadpisuje bez force=True)."""
    tw = Path(target_workspace).resolve()
    hd = Path(harness_dir).resolve()
    vscode_dir = tw / ".vscode"
    tasks_path = vscode_dir / "tasks.json"
    if tasks_path.exists() and not force:
        raise FileExistsError(f"Plik już istnieje: {tasks_path} (użyj --force aby nadpisać)")
    vscode_dir.mkdir(parents=True, exist_ok=True)
    cfg = build_vscode_tasks_config(hd, portable=(tw == hd))
    tasks_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return tasks_path
