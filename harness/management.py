"""Zarządzanie stanem harnessa: logi, wątki, kopie zapasowe, konfiguracja i komendy /slash."""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from typing import Any, Callable

from harness.config import ALLOWED_CONFIG_KEYS, PROJECT_CONFIG_NAME
from harness.languages import detect_workspace_languages
from harness.security import BackupManager, redact_secrets
from harness.stats import StatsStore, TaskMetrics

# Jedno źródło prawdy w harness.config.CONFIG_SCHEMA
PROJECT_CONFIG_KEYS = ALLOWED_CONFIG_KEYS


def load_project_config(workspace: Path, warn: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Wczytuje opcjonalny plik .harness.json z katalogu projektu (ignoruje klucze z '_')."""
    cfg_path = Path(workspace).resolve() / PROJECT_CONFIG_NAME
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Niepoprawny plik {cfg_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{cfg_path}: oczekiwano obiektu JSON")
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        if k.startswith("_"):
            continue
        if k not in PROJECT_CONFIG_KEYS:
            if warn:
                warn(f"[WARN] {PROJECT_CONFIG_NAME}: nieznany klucz '{k}' — pomijam.")
            continue
        cleaned[k] = v
    return cleaned


def init_project_config(
    workspace: Path,
    ignored_dirs: set[str],
    profile: str = "deepseek",
    force: bool = False,
) -> Path:
    """Tworzy domyślny .harness.json dopasowany do wykrytych języków w projekcie."""
    ws = Path(workspace).resolve()
    if not ws.is_dir():
        raise ValueError(f"Katalog projektu nie istnieje: {ws}")
    cfg_path = ws / PROJECT_CONFIG_NAME
    if cfg_path.exists() and not force:
        raise FileExistsError(f"Plik już istnieje: {cfg_path} (użyj --force aby nadpisać)")

    langs = detect_workspace_languages(ws, ignored_dirs)
    primary_lang = langs[0] if len(langs) == 1 else "auto"
    default_test_cmd = ""
    default_build_cmd = ""
    if "csharp" in langs:
        default_build_cmd = "dotnet build --nologo"
        default_test_cmd = "dotnet test --nologo"
    elif "python" in langs:
        default_test_cmd = "python -m pytest -q" if (ws / "pytest.ini").exists() or (ws / "conftest.py").exists() else "python -m unittest discover -v"
    elif "web" in langs and (ws / "package.json").exists():
        default_test_cmd = "npm test"
    data: dict[str, Any] = {
        "_comment": "Lokalna konfiguracja harness-ai dla tego projektu (flagi CLI mają pierwszeństwo). Chroniona przed edycją agenta.",
        "profile": profile,
        "lang": primary_lang,
        "cmd_policy": "default",
        "allow_pwsh": "powershell" in langs,
        "approve_writes": False,
        "max_steps": 20,
        "min_turn_delay_seconds": 0.5,
        "turn_delay_jitter_seconds": 0.5,
        "max_payload_chars": 16000,
        "test_command": default_test_cmd,
        "build_command": default_build_cmd,
        "ignored_dirs": [],
    }
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def init_criteria_file(
    workspace: Path,
    ignored_dirs: set[str],
    force: bool = False,
) -> Path:
    """Tworzy startowy, chroniony przed edycją agenta plik CRITERIA.md w katalogu projektu."""
    ws = Path(workspace).resolve()
    if not ws.is_dir():
        raise ValueError(f"Katalog projektu nie istnieje: {ws}")
    crit_path = ws / "CRITERIA.md"
    if crit_path.exists() and not force:
        raise FileExistsError(f"Plik już istnieje: {crit_path} (użyj --force aby nadpisać)")

    langs = detect_workspace_languages(ws, ignored_dirs)
    test_hint = "Wszystkie testy projektu kończą się kodem wyjścia exit_code == 0"
    if "csharp" in langs:
        test_hint = "`dotnet build --nologo` i `dotnet test --nologo` kończą się exit_code == 0 bez ostrzeżeń krytycznych"
    elif "powershell" in langs and "python" in langs:
        test_hint = "Testy PowerShell (`test_*.ps1` / Pester) oraz Python (`unittest`/`pytest`) przechodzą z exit_code == 0"
    elif "python" in langs:
        test_hint = "Wszystkie testy Pythona (`unittest`/`pytest`) przechodzą z exit_code == 0"
    elif "powershell" in langs:
        test_hint = "Skrypty testowe PowerShell (`-NoProfile -NonInteractive`) kończą się exit_code == 0"
    elif "web" in langs:
        test_hint = "Testy JS/TS (`npm test` / `node ...`) przechodzą z exit_code == 0"

    content = (
        "# Kryteria akceptacji projektu (CRITERIA.md)\n"
        "<!-- Plik wczytywany automatycznie przez harness-ai i chroniony przed modyfikacją przez agenta. -->\n"
        "<!-- W trybie Dual-Chat Sędzia MUSI potwierdzić każde kryterium dowodem z uruchomionych testów zanim wyda approved=true. -->\n\n"
        f"- [ ] AC-1: {test_hint}\n"
        "- [ ] AC-2: Przypadki brzegowe (0, puste dane, wartości ujemne / błędne wejście) są obsłużone i pokryte testem\n"
        "- [ ] AC-3: Brak regresji w istniejących funkcjach oraz brak pozostałych uwag Sędziego\n"
    )
    crit_path.write_text(content, encoding="utf-8")
    return crit_path


def save_profile_to_file(
    profiles_path: Path,
    profile_name: str,
    patch: dict[str, Any],
    base_profiles: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """Bezpiecznie zapisuje/aktualizuje profil w profiles.json (tworzy kopię .bak przed nadpisaniem)."""
    p = Path(profiles_path)
    existing: dict[str, Any] = {}
    if p.is_file():
        existing = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(existing, dict):
            raise ValueError(f"{p}: oczekiwano obiektu JSON")
        p.with_suffix(p.suffix + ".bak").write_bytes(p.read_bytes())
    elif base_profiles:
        existing = {k: dict(v) for k, v in base_profiles.items()}

    merged = dict(existing.get(profile_name) or (base_profiles or {}).get(profile_name) or {})
    for k, v in patch.items():
        if not k.startswith("_") and v is not None:
            merged[k] = v
    existing[profile_name] = merged
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def format_profiles_validation(
    profiles: dict[str, dict[str, Any]],
    build_cfg_fn: Callable[[str, dict[str, dict[str, Any]]], Any],
) -> tuple[str, bool]:
    """Waliduje wszystkie profile z profiles.json i zwraca (raport, czy_wszystkie_poprawne)."""
    lines = ["=== WALIDACJA PROFILI ==="]
    all_ok = True
    for name in sorted(profiles):
        try:
            cfg = build_cfg_fn(name, profiles)
            probs = cfg.validate()
        except ValueError as exc:
            probs = [str(exc)]
        if not probs:
            lines.append(
                f"  [OK]   {name:12} | {cfg.url} | input={cfg.input_type} | "
                f"payload={cfg.max_payload_chars} | delay={cfg.min_turn_delay_seconds}s"
            )
        else:
            all_ok = False
            lines.append(f"  [WARN] {name:12} | {'; '.join(probs)}")
    return "\n".join(lines), all_ok

INTERACTIVE_HELP = """Komendy interaktywne (wpisz bez END):
  /help                         — ta pomoc
  /status                       — bieżący stan sesji (profil, wątek, tury, delay, payload, polityka)
  /stats                        — statystyki historyczne z stats.jsonl
  /config                       — pełna aktywna konfiguracja profilu i sandboxa (JSON)
  /diff [ścieżka]               — pokaż bieżące zmiany w workspace (git diff lub backupy sesji)
  /patch [plik.patch]           — wyeksportuj zmiany z workspace do pliku unified diff (.patch, z redakcją sekretów)
  /context [add <plik>|clear]   — podepnij pliki kontekstowe do SYSTEM_PROMPT (np. /context add Program.cs)
  /add <plik> / /drop <plik|all> — skróty przypinania/odpinania plików (jak w Aider; w promptach działa też @plik!)
  /plan [on|off]                — tryb planowania read-only (jak w Claude Code: analiza + plan bez zapisu)
  /lint [komenda|off]           — ustaw lub uruchom automatyczny hook lintera po każdej edycji (--lint-cmd)
  /review [uwaga]               — uruchom strukturalny przegląd kodu (Code Review) bieżących zmian git diff
  /commit [opis]                — utwórz bezpieczny lokalny commit Git bieżących zmian (nigdy git push, bez sekretów)
  /memory                       — pokaż aktywne pliki pamięci projektu (HARNESS.md / QWEN.md / CLAUDE.md / CRITERIA.md)
  /commands                     — lista własnych komend Markdown z .harness/commands/*.md (wywołaj: /nazwa [arg])
  /verify [komenda]             — uruchom komendę testową projektu (domyślnie test_command z .harness.json/--test-cmd)
  /tabs                         — wypisz otwarte karty w przeglądarce CDP
  /doctor                       — szybki podgląd środowiska (języki, narzędzia, CDP)
  /export [plik.md]             — wyeksportuj log bieżącej sesji do Markdown (z redakcją sekretów)
  /delay <sek> [jitter]         — ustaw opóźnienie między turami (np. /delay 2.0 0.5)
  /payload <znaki>              — ustaw max_payload_chars (0 = bez limitu, albo >= 1000)
  /output <znaki>               — ustaw max_output_chars (>= 500)
  /policy <default|strict|readonly> — zmień politykę komend w locie
  /rounds <0-20|until>          — zmień limit rund Dual-Chat (0 lub until = wieczna pętla --until-approved)
  /criteria [add <opis>|clear|save] — podgląd, dodawanie, czyszczenie lub zapis kryteriów akceptacji (CRITERIA.md)
  /autocommit [on [gałąź]|off]  — stan/historia automatycznych commitów Git lub przełączenie w locie
  /compliance                   — sprawdzenie licencji pakietów, importów AST i stanu sandboxa
  /prompt-style <standard|compact>  — zmień styl promptu systemowego w locie
  /dry-run [on|off]             — włącz/wyłącz tryb symulacji zapisu (bez zmian na dysku)
  /backups                      — lista migawek plików z bieżącej sesji
  /checkpoint [save|list|restore] — nazwane punkty kontrolne workspace (bezpieczny powrót do stanu sprzed zadania)
  /handoff [plik.md]            — wygeneruj zwarty brief stanu zadania (do nowego wątku przy zapełnieniu kontekstu)
  /undo                         — cofnij ostatnią edycję agenta
  /undo-all                     — cofnij wszystkie edycje agenta z bieżącej sesji
  /reset-context                — wyślij ponownie pełny SYSTEM_PROMPT w kolejnym zadaniu
  /exit                         — zakończ sesję"""


def list_log_files(logs_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    root = Path(logs_dir)
    if not root.is_dir():
        return []
    files = sorted((p for p in root.glob("*.log") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    out: list[dict[str, Any]] = []
    for p in files[:limit]:
        st = p.stat()
        out.append({
            "name": p.name,
            "path": str(p),
            "bytes": st.st_size,
            "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
        })
    return out


def tail_latest_log(logs_dir: Path, lines: int = 40) -> tuple[Path | None, str]:
    files = list_log_files(logs_dir, limit=1)
    if not files:
        return None, ""
    p = Path(files[0]["path"])
    content = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return p, "\n".join(content[-max(1, int(lines)):])


def export_log_to_markdown(log_path: Path, out_path: Path) -> int:
    """Konwertuje surowy plik .log harnessa na czytelny raport Markdown (z dodatkową redakcją sekretów)."""
    import re

    raw = Path(log_path).read_text(encoding="utf-8", errors="replace")
    raw, _ = redact_secrets(raw)
    header_rx = re.compile(r"^===== (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (.+?) =====$", re.MULTILINE)
    matches = list(header_rx.finditer(raw))
    lines = [
        f"# Raport sesji harness-ai — `{Path(log_path).name}`",
        "",
        f"- Plik źródłowy: `{log_path}`",
        f"- Liczba sekcji: {len(matches)}",
        "",
    ]
    for idx, m in enumerate(matches):
        ts, title = m.group(1), m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        body = raw[start:end].strip()
        lines.append(f"## {title} ({ts})")
        lines.append("")
        if len(body) > 600 and ("PROMPT" in title or "TOOL" in title):
            lines.append("<details><summary>Rozwiń treść (" + str(len(body)) + " znaków)</summary>")
            lines.append("")
            lines.append("```text")
            lines.append(body)
            lines.append("```")
            lines.append("</details>")
        else:
            lines.append("```text")
            lines.append(body)
            lines.append("```")
        lines.append("")

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines), encoding="utf-8")
    return len(matches)


def clean_old_logs(logs_dir: Path, older_than_days: int = 14) -> int:
    root = Path(logs_dir)
    if not root.is_dir():
        return 0
    cutoff = time.time() - max(0, int(older_than_days)) * 86400.0
    removed = 0
    for p in root.glob("*.log"):
        try:
            if p.is_file() and p.stat().st_mtime <= cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def format_backups_list(backups_root: Path) -> str:
    sessions = BackupManager.list_sessions(backups_root)
    if not sessions:
        return "[BACKUPS] Brak zapisanych kopii zapasowych."
    lines = ["Zapisane sesje kopii zapasowych:"]
    for s in sessions[:20]:
        lines.append(
            f"  {s['session_id']:32} | edycje={s['total_edits']} (aktywne={s['active_edits']}) | "
            f"{s['created']} | {s['workspace']}"
        )
    return "\n".join(lines)


def rollback_backup_session(backups_root: Path, session_id: str | None = None, last_only: bool = False) -> list[str]:
    sessions = BackupManager.list_sessions(backups_root)
    if not sessions:
        raise ValueError("Brak zapisanych sesji kopii zapasowych.")
    chosen = sessions[0] if not session_id else next((s for s in sessions if s["session_id"] == session_id), None)
    if chosen is None:
        raise ValueError(f"Nie znaleziono sesji kopii zapasowej: {session_id}")
    bm = BackupManager(chosen["dir"], Path(chosen["workspace"]))
    if last_only:
        msg = bm.rollback_last()
        return [msg] if msg else []
    return bm.rollback_all()


def build_effective_config_dict(cfg: Any, sandbox: Any | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"chat": dataclasses.asdict(cfg)}
    if sandbox is not None:
        data["sandbox"] = {
            "root": str(sandbox.root),
            "languages": sandbox.detected_languages(),
            "python": str(sandbox.project_python) if sandbox.project_python else "(system)",
            "python_source": sandbox.python_source,
            "cmd_policy": sandbox.cmd_policy,
            "allow_pwsh": sandbox.allow_pwsh,
            "allow_shell_ops": sandbox.allow_shell_ops,
            "read_only": sandbox.read_only,
            "dry_run": sandbox.dry_run,
            "redact_outbound_secrets": sandbox.redact_outbound_secrets,
            "allow_sensitive_files": sandbox.allow_sensitive_files,
            "auto_approve_cmd": sandbox.auto_approve_cmd,
            "approve_writes": sandbox.approve_writes,
            "max_output_chars": sandbox.max_output_chars,
            "max_cmd_timeout": sandbox.max_cmd_timeout,
            "max_write_bytes": sandbox.max_write_bytes,
            "backups_enabled": sandbox.backup_manager is not None,
            "allow_fuzzy_edit": getattr(sandbox, "allow_fuzzy_edit", True),
            "test_command": getattr(sandbox, "test_command", ""),
            "build_command": getattr(sandbox, "build_command", ""),
        }
    return data


def handle_slash_command(
    raw_cmd: str,
    cfg: Any,
    driver: Any,
    sandbox: Any,
    stats_store: StatsStore,
    session_metrics: list[TaskMetrics],
    reset_context_cb: Callable[[], None],
    echo: Callable[..., None] = print,
    log_path: Path | None = None,
    dual_state: dict[str, Any] | None = None,
    context_monitor: Any | None = None,
    last_task: str = "",
    criteria_list: list[Any] | None = None,
    auto_committer: Any | None = None,
) -> str:
    """Obsługuje komendę /slash w pętli interaktywnej. Zwraca 'handled' albo 'exit'."""
    parts = raw_cmd.strip().split()
    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in {"/exit", "/quit"}:
        return "exit"

    if cmd == "/help":
        echo(INTERACTIVE_HELP)
        return "handled"

    if cmd == "/status":
        turns = sum(m.turns for m in session_metrics)
        sent = sum(m.prompt_chars_sent for m in session_metrics)
        recv = sum(m.reply_chars_received for m in session_metrics)
        used_tok = sum(m.est_tokens_sent + m.est_tokens_received for m in session_metrics)
        ctx_win = getattr(cfg, "context_window_tokens", 0) or 0
        ctx_info = f" (~{used_tok}/{ctx_win} tok., {100.0 * used_tok / ctx_win:.0f}%)" if ctx_win > 0 else ""
        files = sorted({f for m in session_metrics for f in m.files_modified})
        p_style = getattr(cfg, "prompt_style", "standard") or "standard"
        dry = getattr(sandbox, "dry_run", False)
        ac_n = len(criteria_list) if criteria_list is not None else 0
        ac_cm = (
            f"ON (gałąź={auto_committer.branch or auto_committer.current_branch() or '-'}, commitów={len(auto_committer.records)})"
            if (auto_committer is not None and auto_committer.enabled)
            else "OFF"
        )
        echo(
            f"[STATUS] profil={cfg.name} | prompt={p_style} | wątek={driver.current_url()}\n"
            f"  workspace={sandbox.root} | języki={', '.join(sandbox.detected_languages()) or '-'}\n"
            f"  polityka={sandbox.cmd_policy} | allow_pwsh={sandbox.allow_pwsh} | read_only={sandbox.read_only} | dry_run={dry}\n"
            f"  delay={cfg.min_turn_delay_seconds}s+{cfg.turn_delay_jitter_seconds}s | "
            f"max_payload={cfg.max_payload_chars} | max_output={cfg.max_output_chars}\n"
            f"  kryteria={ac_n} | auto_commit={ac_cm}\n"
            f"  ta sesja: zadań={len(session_metrics)}, tur={turns}, wysłano={sent} zn., odebrano={recv} zn.{ctx_info}, "
            f"sekrety_zmaskowane={sandbox.secrets_redacted_count}\n"
            f"  zmodyfikowane pliki: {', '.join(files) or 'brak'}"
        )
        if dual_state:
            j_cfg = dual_state.get("judge_cfg")
            j_drv = dual_state.get("judge_driver")
            j_url = j_drv.current_url() if j_drv and hasattr(j_drv, "current_url") else "-"
            j_name = getattr(j_cfg, "name", "?") if j_cfg else "?"
            mr_txt = "∞ (--until-approved)" if dual_state.get("until_approved") else str(dual_state.get("max_rounds", 3))
            echo(
                f"  [DUAL] Sędzia={j_name} | wątek_Sędziego={j_url} | max_rounds={mr_txt} | "
                f"tylko_testy={dual_state.get('judge_test_only', True)}"
            )
        return "handled"

    if cmd == "/diff":
        target = args[0] if args else "."
        res = sandbox.get_diff(target)
        if not res.get("ok"):
            echo(f"[DIFF BŁĄD] {res.get('error', 'nieznany błąd')}")
            return "handled"
        status_txt = (res.get("status") or "").strip()
        diff_txt = (res.get("diff") or "").strip()
        modified = res.get("modified") or []
        if not status_txt and not diff_txt and not modified:
            echo("[DIFF] Brak niezapisanych zmian w workspace.")
            return "handled"
        echo(f"[DIFF] źródło={res.get('source', 'git')}")
        if status_txt:
            echo(status_txt)
        if diff_txt:
            echo(diff_txt)
        for item in modified:
            echo(f"  - {item}")
        return "handled"

    if cmd == "/patch":
        out_path = Path(args[0]) if args else (sandbox.root / f"harness_{time.strftime('%Y%m%d-%H%M%S')}.patch")
        patch_text = ""
        res = sandbox.get_diff(".")
        if res.get("ok") and res.get("source") == "git" and (res.get("diff") or "").strip():
            patch_text = str(res["diff"])
        elif sandbox.backup_manager is not None:
            patch_text = sandbox.backup_manager.export_unified_diff()
        if not patch_text.strip():
            echo("[PATCH] Brak zmian do wyeksportowania.")
            return "handled"
        patch_text, nred = redact_secrets(patch_text)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(patch_text, encoding="utf-8")
            note_red = f" (zmaskowano sekretów: {nred})" if nred else ""
            echo(f"[PATCH] Zapisano łatkę ({len(patch_text)} B){note_red}: {out_path}")
        except OSError as exc:
            echo(f"[BŁĄD] Nie udało się zapisać pliku patch: {exc}")
        return "handled"

    if cmd == "/context":
        if not args:
            pinned = list(getattr(sandbox, "context_files", []) or [])
            echo(f"[CONTEXT] Przypięte pliki ({len(pinned)}): {', '.join(pinned) or 'brak'}")
            echo("  Użycie: /context add <ścieżka_w_workspace>  |  /context clear")
            return "handled"
        sub = args[0].lower()
        if sub == "clear":
            sandbox.clear_context_files()
            reset_context_cb()
            echo("[CONTEXT] Wyczyszczono przypięte pliki (kolejne zadanie odświeży SYSTEM_PROMPT).")
            return "handled"
        if sub == "add" and len(args) >= 2:
            rel_arg = " ".join(args[1:]).strip()
            try:
                added = sandbox.pin_context_file(rel_arg)
                reset_context_cb()
                echo(f"[CONTEXT] Przypięto '{added}' do SYSTEM_PROMPT (kolejne zadanie odświeży prompt).")
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                echo(f"[BŁĄD] {exc}")
            return "handled"
        echo("[BŁĄD] Użycie: /context add <ścieżka> | /context clear")
        return "handled"

    if cmd == "/verify":
        verify_cmd = " ".join(args).strip() or (getattr(sandbox, "test_command", "") or "").strip()
        if not verify_cmd:
            echo("[VERIFY] Podaj komendę (np. `/verify dotnet test --nologo`) albo ustaw `test_command` w .harness.json / `--test-cmd`.")
            return "handled"
        res = sandbox.run_command(verify_cmd)
        if res.get("ok"):
            echo(f"[VERIFY OK] exit_code={res.get('exit_code')} ({res.get('duration_s', 0)}s)")
        else:
            err = res.get("error") or f"exit_code={res.get('exit_code')}"
            echo(f"[VERIFY FAIL] {err}")
        return "handled"

    if cmd == "/tabs":
        tabs = driver.list_open_tabs() if hasattr(driver, "list_open_tabs") else []
        curr = driver.current_url() if hasattr(driver, "current_url") else ""
        j_drv = dual_state.get("judge_driver") if dual_state else None
        j_curr = j_drv.current_url() if j_drv and hasattr(j_drv, "current_url") else ""
        if not tabs:
            echo("[TABS] Brak informacji o otwartych kartach CDP.")
            return "handled"
        echo(f"[TABS] Otwarte karty ({len(tabs)}):")
        for idx, url in enumerate(tabs, 1):
            if dual_state:
                tags: list[str] = []
                if url == curr:
                    tags.append("DEV")
                if j_curr and url == j_curr:
                    tags.append("JUDGE")
                marker = f" [{' / '.join(tags)}]" if tags else ""
            else:
                marker = " *" if url == curr else ""
            echo(f"  {idx}. {url}{marker}")
        return "handled"

    if cmd == "/rounds":
        if not dual_state:
            echo("[INFO] Komenda /rounds działa w trybie Dual-Chat (--dual).")
            return "handled"
        if not args:
            cur = "∞ (--until-approved)" if dual_state.get("until_approved") else str(dual_state.get("max_rounds", 3))
            echo(f"Bieżący limit rund Dual-Chat: max_rounds={cur}. Użycie: /rounds <0-20|until>")
            return "handled"
        tok = args[0].strip().lower()
        if tok in {"0", "until", "until-approved", "inf", "∞", "unlimited"}:
            dual_state["max_rounds"] = 0
            dual_state["until_approved"] = True
            echo("[OK] Włączono wieczną pętlę do zatwierdzenia (--until-approved, max_rounds=∞).")
            return "handled"
        try:
            n = int(tok)
            if not (1 <= n <= 20):
                raise ValueError("zakres 0 (wieczna pętla) lub 1..20")
            dual_state["max_rounds"] = n
            dual_state["until_approved"] = False
            echo(f"[OK] Ustawiono max_rounds={n} (tryb z limitem rund).")
        except ValueError as exc:
            echo(f"[BŁĄD] Użycie: /rounds <0-20|until> ({exc})")
        return "handled"

    if cmd == "/criteria":
        if criteria_list is None:
            echo("[KRYTERIA] Zarządzanie kryteriami nie jest podpięte do tej sesji.")
            return "handled"
        if not args or args[0].lower() == "list":
            if not criteria_list:
                echo("[KRYTERIA] Brak aktywnych założeń. Użyj: /criteria add <opis> | /criteria save [CRITERIA.md]")
            else:
                echo(f"[KRYTERIA] Aktywne założenia ({len(criteria_list)}):")
                for c in criteria_list:
                    echo(f"  - [{c.id}] {c.description}")
            return "handled"
        sub = args[0].lower()
        if sub == "add":
            desc = " ".join(args[1:]).strip()
            if not desc:
                echo("[BŁĄD] Użycie: /criteria add <treść założenia>")
                return "handled"
            from harness.dual import parse_criteria_text
            existing_lines = [f"{c.id}: {c.description}" for c in criteria_list]
            existing_lines.append(desc)
            updated = parse_criteria_text("\n".join(existing_lines))
            criteria_list[:] = updated
            echo(f"[KRYTERIA] Dodano założenie. Łącznie aktywnych: {len(criteria_list)} (ostatnie: [{criteria_list[-1].id}] {criteria_list[-1].description}).")
            return "handled"
        if sub == "clear":
            criteria_list.clear()
            echo("[KRYTERIA] Wyczyszczono listę aktywnych założeń.")
            return "handled"
        if sub == "save":
            if not criteria_list:
                echo("[KRYTERIA] Brak założeń do zapisania — najpierw dodaj je przez `/criteria add ...`.")
                return "handled"
            target_p = Path(args[1]) if len(args) >= 2 else (sandbox.root / "CRITERIA.md")
            body = ["# Kryteria akceptacji (CRITERIA.md)", ""] + [f"- [ ] {c.id}: {c.description}" for c in criteria_list]
            try:
                target_p.parent.mkdir(parents=True, exist_ok=True)
                target_p.write_text("\n".join(body) + "\n", encoding="utf-8")
                echo(f"[KRYTERIA] Zapisano {len(criteria_list)} założeń do: {target_p}")
            except OSError as exc:
                echo(f"[BŁĄD] Nie udało się zapisać kryteriów: {exc}")
            return "handled"
        echo("[BŁĄD] Użycie: /criteria [list | add <opis> | clear | save [CRITERIA.md]]")
        return "handled"

    if cmd == "/autocommit":
        if auto_committer is None:
            echo("[AUTO-COMMIT] Moduł automatycznych commitów nie jest dostępny w tej sesji.")
            return "handled"
        if not args or args[0].lower() == "status":
            st = "WŁĄCZONY" if auto_committer.enabled else "WYŁĄCZONY"
            br = auto_committer.branch or auto_committer.current_branch() or "(brak repo Git)"
            echo(f"[AUTO-COMMIT] Status: {st} | gałąź: {br}")
            echo(auto_committer.format_history())
            return "handled"
        flag = args[0].lower()
        if flag in {"on", "1", "true", "tak"}:
            auto_committer.enabled = True
            if len(args) >= 2:
                auto_committer.branch = args[1].strip()
                auto_committer._branch_ready = False
            br_txt = f" (gałąź robocza: {auto_committer.branch})" if auto_committer.branch else ""
            echo(f"[AUTO-COMMIT] Włączono automatyczne commity etapowe Git{br_txt}.")
            return "handled"
        if flag in {"off", "0", "false", "nie"}:
            auto_committer.enabled = False
            echo("[AUTO-COMMIT] Wyłączono automatyczne commity etapowe Git.")
            return "handled"
        echo("[BŁĄD] Użycie: /autocommit [status | on [gałąź] | off]")
        return "handled"

    if cmd == "/compliance":
        from harness.compliance import format_compliance_report, run_compliance_audit
        from harness.config import HARNESS_DIR
        echo(format_compliance_report(run_compliance_audit(HARNESS_DIR)))
        return "handled"

    if cmd == "/doctor":
        langs = ", ".join(sandbox.detected_languages()) or "brak"
        env_lines = sandbox.describe_environment() if hasattr(sandbox, "describe_environment") else []
        tabs_n = len(driver.list_open_tabs()) if hasattr(driver, "list_open_tabs") else 0
        echo(f"[DOCTOR] workspace={sandbox.root} | języki={langs} | karty_CDP={tabs_n}")
        for line in env_lines:
            echo(f"  {line}")
        return "handled"

    if cmd == "/export":
        if log_path is None or not Path(log_path).is_file():
            echo("[EXPORT] Brak aktywnego pliku logu w tej sesji.")
            return "handled"
        out_md = Path(args[0]) if args else Path(log_path).with_suffix(".md")
        try:
            sections = export_log_to_markdown(Path(log_path), out_md)
            echo(f"[EXPORT] Wyeksportowano {sections} sekcji do Markdown: {out_md}")
        except OSError as exc:
            echo(f"[BŁĄD] Nie udało się wyeksportować logu: {exc}")
        return "handled"

    if cmd == "/prompt-style":
        curr = getattr(cfg, "prompt_style", "standard") or "standard"
        if not args or args[0] not in {"standard", "compact"}:
            echo(f"Bieżący styl promptu: {curr}. Użycie: /prompt-style <standard|compact>")
            return "handled"
        cfg.prompt_style = args[0]
        reset_context_cb()
        echo(f"[OK] Zmieniono prompt_style na '{args[0]}' (kolejne zadanie wyśle odświeżony prompt systemowy).")
        return "handled"

    if cmd == "/dry-run":
        if not args:
            echo(f"Tryb dry-run (symulacja zapisu): {'WŁĄCZONY' if sandbox.dry_run else 'WYŁĄCZONY'}. Użycie: /dry-run <on|off>")
            return "handled"
        flag = args[0].lower()
        if flag in {"on", "1", "true", "tak"}:
            sandbox.dry_run = True
        elif flag in {"off", "0", "false", "nie"}:
            sandbox.dry_run = False
        else:
            echo("[BŁĄD] Użycie: /dry-run <on|off>")
            return "handled"
        echo(f"[OK] Tryb dry-run: {'WŁĄCZONY (pliki nie będą zmieniane)' if sandbox.dry_run else 'WYŁĄCZONY (zapis aktywny)'}")
        return "handled"

    if cmd == "/stats":
        recs = stats_store.load()
        echo(StatsStore.format_report(StatsStore.aggregate(recs), recent=recs))
        return "handled"

    if cmd == "/config":
        echo(json.dumps(build_effective_config_dict(cfg, sandbox), ensure_ascii=False, indent=2))
        return "handled"

    if cmd == "/delay":
        if not args:
            echo(f"Bieżące opóźnienie: min_delay={cfg.min_turn_delay_seconds}s, jitter={cfg.turn_delay_jitter_seconds}s")
            return "handled"
        try:
            d = float(args[0])
            j = float(args[1]) if len(args) > 1 else cfg.turn_delay_jitter_seconds
            if d < 0 or j < 0:
                raise ValueError("wartości muszą być >= 0")
            cfg.min_turn_delay_seconds = d
            cfg.turn_delay_jitter_seconds = j
            if hasattr(driver, "pacer"):
                driver.pacer.update(d, j)
            echo(f"[OK] Ustawiono opóźnienie: min_delay={d}s, jitter={j}s")
        except ValueError as exc:
            echo(f"[BŁĄD] Użycie: /delay <sek> [jitter] ({exc})")
        return "handled"

    if cmd == "/payload":
        if not args:
            echo(f"Bieżący limit payloadu: max_payload_chars={cfg.max_payload_chars}")
            return "handled"
        try:
            val = int(args[0])
            if val != 0 and val < 1000:
                raise ValueError("0 (bez limitu) albo >= 1000")
            cfg.max_payload_chars = val
            echo(f"[OK] Ustawiono max_payload_chars={val}")
        except ValueError as exc:
            echo(f"[BŁĄD] Użycie: /payload <znaki> ({exc})")
        return "handled"

    if cmd == "/output":
        if not args:
            echo(f"Bieżący limit wyjścia narzędzia: max_output_chars={cfg.max_output_chars}")
            return "handled"
        try:
            val = int(args[0])
            if val < 500:
                raise ValueError(">= 500")
            cfg.max_output_chars = val
            sandbox.max_output_chars = val
            echo(f"[OK] Ustawiono max_output_chars={val}")
        except ValueError as exc:
            echo(f"[BŁĄD] Użycie: /output <znaki> ({exc})")
        return "handled"

    if cmd == "/policy":
        if not args or args[0] not in {"default", "strict", "readonly"}:
            echo(f"Bieżąca polityka: {sandbox.cmd_policy}. Użycie: /policy <default|strict|readonly>")
            return "handled"
        sandbox.cmd_policy = args[0]
        echo(f"[OK] Zmieniono politykę komend na: {sandbox.cmd_policy}")
        return "handled"

    if cmd == "/backups":
        if sandbox.backup_manager is None:
            echo("[INFO] Kopie zapasowe są wyłączone (--no-backup).")
            return "handled"
        entries = sandbox.backup_manager.entries()
        if not entries:
            echo("[BACKUPS] Brak edycji w bieżącej sesji.")
            return "handled"
        for e in entries:
            flag = " [COFNIĘTE]" if e.get("rolled_back") else ""
            echo(f"  #{e['index']} {e['timestamp']} {e['tool']} {e['rel_path']}{flag}")
        return "handled"

    if cmd == "/checkpoint":
        if sandbox.backup_manager is None:
            echo("[INFO] Punkty kontrolne wymagają kopii zapasowych (usuń --no-backup).")
            return "handled"
        sub = args[0].lower() if args else "list"
        if sub == "save":
            cp_name = args[1] if len(args) >= 2 else ""
            cp = sandbox.backup_manager.create_checkpoint(cp_name)
            echo(f"[CHECKPOINT] Zapisano punkt kontrolny '{cp['name']}' (indeks edycji: {cp['entry_index']}).")
            return "handled"
        if sub == "list":
            cps = sandbox.backup_manager.list_checkpoints()
            if not cps:
                echo("[CHECKPOINT] Brak zapisanych punktów kontrolnych. Użyj: /checkpoint save <nazwa>")
                return "handled"
            echo(f"[CHECKPOINT] Zapisane punkty ({len(cps)}):")
            for cp in cps:
                echo(f"  - {cp['name']:24} | {cp['timestamp']} | edycji po punkcie: {cp['edits_after']}")
            return "handled"
        if sub == "restore":
            if len(args) < 2:
                echo("[BŁĄD] Użycie: /checkpoint restore <nazwa>")
                return "handled"
            try:
                actions = sandbox.backup_manager.rollback_to_checkpoint(args[1])
            except (ValueError, PermissionError, FileNotFoundError) as exc:
                echo(f"[BŁĄD] {exc}")
                return "handled"
            if not actions:
                echo(f"[CHECKPOINT] Workspace jest już zgodny z punktem '{args[1]}'.")
            else:
                for a in actions:
                    echo(f"[CHECKPOINT RESTORE] {a}")
            return "handled"
        echo("[BŁĄD] Użycie: /checkpoint [save [nazwa] | list | restore <nazwa>]")
        return "handled"

    if cmd == "/handoff":
        diff_res = sandbox.get_diff(".")
        diff_txt = ""
        if diff_res.get("ok"):
            diff_txt = str(diff_res.get("diff") or "")
            if not diff_txt and sandbox.backup_manager is not None:
                diff_txt = sandbox.backup_manager.export_unified_diff()
        if context_monitor is not None and hasattr(context_monitor, "build_handoff_brief"):
            brief = context_monitor.build_handoff_brief(
                task=last_task or "(bieżąca sesja interaktywna)",
                workspace=str(sandbox.root),
                diff_summary=diff_txt,
            )
        else:
            from harness.context_guard import ContextWindowMonitor
            mon = ContextWindowMonitor(context_window_tokens=getattr(cfg, "context_window_tokens", 32000))
            for m in session_metrics:
                for f in m.files_modified:
                    mon.note_file_touched(f)
            brief = mon.build_handoff_brief(
                task=last_task or "(bieżąca sesja interaktywna)",
                workspace=str(sandbox.root),
                diff_summary=diff_txt,
            )
        echo("\n" + brief + "\n")
        if args:
            out_p = Path(args[0])
            try:
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(brief + "\n", encoding="utf-8")
                echo(f"[HANDOFF] Zapisano brief przekazania stanu do: {out_p}")
            except OSError as exc:
                echo(f"[BŁĄD] Nie udało się zapisać pliku handoff: {exc}")
        return "handled"

    if cmd == "/undo":
        if sandbox.backup_manager is None:
            echo("[INFO] Kopie zapasowe są wyłączone (--no-backup).")
            return "handled"
        msg = sandbox.backup_manager.rollback_last()
        echo(f"[UNDO] {msg}" if msg else "[UNDO] Brak niewycofanych edycji.")
        return "handled"

    if cmd == "/undo-all":
        if sandbox.backup_manager is None:
            echo("[INFO] Kopie zapasowe są wyłączone (--no-backup).")
            return "handled"
        msgs = sandbox.backup_manager.rollback_all()
        if not msgs:
            echo("[UNDO] Brak niewycofanych edycji.")
        else:
            for m in msgs:
                echo(f"[UNDO] {m}")
        return "handled"

    if cmd == "/reset-context":
        reset_context_cb()
        echo("[OK] Następne zadanie wyśle ponownie pełny SYSTEM_PROMPT.")
        return "handled"

    if cmd == "/plan":
        if not args:
            new_state = not bool(getattr(sandbox, "plan_mode", False))
        else:
            tok = args[0].strip().lower()
            if tok in {"on", "1", "true", "tak"}:
                new_state = True
            elif tok in {"off", "0", "false", "nie"}:
                new_state = False
            else:
                echo("[BŁĄD] Użycie: /plan [on|off]")
                return "handled"
        if hasattr(sandbox, "set_plan_mode"):
            sandbox.set_plan_mode(new_state)
        else:
            sandbox.read_only = new_state
        reset_context_cb()
        if new_state:
            echo("[PLAN MODE ON] Tryb planowania: wyłącznie odczyt i analiza (zapisy i mutujące komendy zablokowane). Wpisz `/plan off`, aby przejść do implementacji.")
        else:
            echo(f"[PLAN MODE OFF] Przywrócono normalny tryb pracy (read_only={sandbox.read_only}, cmd_policy={sandbox.cmd_policy}).")
        return "handled"

    if cmd == "/add":
        if not args:
            echo("[BŁĄD] Użycie: /add <ścieżka_pliku> (możesz też pisać `@plik` wprost w treści promptu!)")
            return "handled"
        for rel in args:
            try:
                added = sandbox.pin_context_file(rel)
                reset_context_cb()
                echo(f"[ADD] Przypięto '{added}' do kontekstu.")
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                echo(f"[BŁĄD] {rel}: {exc}")
        return "handled"

    if cmd == "/drop":
        if not args or args[0].lower() in {"all", "*"}:
            sandbox.clear_context_files()
            reset_context_cb()
            echo("[DROP] Wyczyszczono wszystkie przypięte pliki kontekstowe.")
            return "handled"
        for rel in args:
            ok = sandbox.unpin_context_file(rel) if hasattr(sandbox, "unpin_context_file") else False
            if ok:
                reset_context_cb()
                echo(f"[DROP] Odpięto '{rel}' z kontekstu.")
            else:
                echo(f"[DROP] Plik '{rel}' nie był przypięty.")
        return "handled"

    if cmd == "/lint":
        if not args:
            cur = getattr(sandbox, "lint_command", "") or ""
            if not cur:
                echo("[LINT] Brak skonfigurowanego hooka lint. Użycie: /lint <komenda> (np. `/lint ruff check .`) lub `/lint off`.")
            else:
                echo(f"[LINT] Aktywny hook post-edit: `{cur}`. Uruchamiam kontrolnie...")
                res = sandbox.run_command(cur.replace("{file}", "."))
                echo("[LINT OK]" if res.get("ok") else f"[LINT FAIL] {res.get('error') or 'exit ' + str(res.get('exit_code'))}")
            return "handled"
        val = " ".join(args).strip()
        if val.lower() in {"off", "none", "clear"}:
            sandbox.lint_command = ""
            reset_context_cb()
            echo("[LINT] Wyłączono automatyczny hook post-edit.")
        else:
            sandbox.lint_command = val[:200]
            reset_context_cb()
            echo(f"[LINT] Ustawiono automatyczny hook post-edit: `{sandbox.lint_command}`")
        return "handled"

    if cmd == "/commit":
        from harness.git_auto import GitAutoCommitter
        committer = auto_committer if auto_committer is not None else GitAutoCommitter(sandbox.root, enabled=True, echo=echo)
        prev_enabled = committer.enabled
        committer.enabled = True
        try:
            summary = " ".join(args).strip() or "manual checkpoint via /commit"
            rec = committer.commit_stage(stage="manual-commit", summary=summary, prefix="chore")
            if rec is None:
                echo("[COMMIT] Brak bezpiecznych zmian do zacommitowania (lub katalog nie jest repozytorium Git).")
        finally:
            committer.enabled = prev_enabled
        return "handled"

    if cmd == "/memory":
        from harness.ux import list_memory_files
        mem = list_memory_files(sandbox.root)
        if not mem:
            echo("[MEMORY] Brak plików instrukcji/pamięci (HARNESS.md, QWEN.md, CLAUDE.md, CRITERIA.md). Użyj `harness.ps1 init` lub utwórz HARNESS.md.")
        else:
            echo("[MEMORY] Wykryte pliki pamięci projektu (chronione przed edycją agenta):")
            for item in mem:
                echo(f"  - {item['name']:26} ({item['lines']} linii, {item['bytes']} B)")
        if getattr(sandbox, "context_files", None):
            echo(f"[MEMORY] Przypięte pliki (/add): {', '.join(sandbox.context_files)}")
        return "handled"

    if cmd == "/commands":
        from harness.ux import discover_custom_commands
        custom = discover_custom_commands(sandbox.root)
        if not custom:
            echo("[COMMANDS] Brak własnych komend Markdown. Dodaj plik `.harness/commands/mojakomenda.md`, a potem wpisz `/mojakomenda [argumenty]`.")
        else:
            echo(f"[COMMANDS] Własne komendy projektu ({len(custom)}):")
            for cname, cpath in custom.items():
                echo(f"  - /{cname:<18} -> {cpath.relative_to(sandbox.root).as_posix()}")
        return "handled"

    echo(f"[WARN] Nieznana komenda '{cmd}'. Wpisz /help.")
    return "handled"


def resolve_prompt_slash_command(
    raw_line: str,
    sandbox: Any,
) -> tuple[str, str] | None:
    """Rozpoznaje komendy slash generujące gotowy prompt dla modelu (`/review` oraz `.harness/commands/<nazwa>.md`).

    Zwraca `(etykieta, gotowy_prompt)` albo `None`, jeśli to zwykła komenda sterująca / tekst.
    """
    text = (raw_line or "").strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    head = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if head == "/review":
        from harness.ux import build_review_prompt
        return "/review", build_review_prompt(sandbox, focus_note=arg)
    from harness.ux import load_custom_command
    loaded = load_custom_command(sandbox.root, head, arguments=arg)
    if loaded is not None:
        rendered, cpath = loaded
        return f"{head} ({cpath.name})", rendered
    return None
