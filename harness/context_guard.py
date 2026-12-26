"""Nadzór kontekstu, detekcja zapętleń, handoff i rejestr sesji (wzorce Claude Code / SWE-agent / OpenHands):
- ContextWindowMonitor: śledzi zużycie okna kontekstu, sygnalizuje presję (70% / 85%),
  deduplikuje powtórne odczyty niezmienionego zakresu pliku i generuje zwarty brief handoff,
- StuckDetector: wykrywa A->A->A, cykle ping-pong A->B->A->B oraz serię kolejnych błędów narzędzi,
- SessionRegistry: lokalny zapis stanu ostatnich sesji (`sessions/*.json`) dla `--sessions` / `--resume`,
- validate_target_url: szybka walidacja URL zanim Playwright otworzy pustą kartę w CDP.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harness.payload import truncate_output
from harness.security import redact_secrets

_PLACEHOLDER_HOST_RX = re.compile(r"(?i)^(?:twoj[_-]?ip|twoj[_-]?serwer|your[_-]?(?:ip|host|server)|example\.invalid)$")


def validate_target_url(url: str) -> str | None:
    """Sprawdza poprawność adresu URL zanim CDP otworzy kartę. Zwraca komunikat błędu albo None."""
    raw = (url or "").strip()
    if not raw:
        return None
    if any(ch.isspace() for ch in raw):
        return f"Adres URL zawiera białe znaki: {raw!r}."
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        return f"Niepoprawna składnia adresu URL {raw!r}: {exc}"
    if parsed.scheme.lower() not in {"http", "https"}:
        return f"Adres URL musi zaczynać się od http:// lub https:// (otrzymano: {raw!r})."
    if not parsed.hostname:
        return f"Adres URL nie zawiera nazwy hosta ani IP: {raw!r}."
    try:
        port = parsed.port
    except ValueError:
        return (
            f"Niepoprawny numer portu w adresie URL {raw!r} "
            "(zastąp np. ':PORT' prawdziwym numerem portu, np. 'http://192.168.1.50:3000')."
        )
    if port is not None and not (1 <= port <= 65535):
        return f"Numer portu {port} spoza zakresu 1-65535 w adresie {raw!r}."
    if _PLACEHOLDER_HOST_RX.match(parsed.hostname):
        return (
            f"Adres URL zawiera przykładowy placeholder hosta ({parsed.hostname!r}). "
            "Wpisz prawdziwy adres IP lub domenę serwera (np. http://192.168.1.50:3000)."
        )
    return None


@dataclass
class ContextWindowMonitor:
    """Monitoruje zużycie okna kontekstu wątku czatu i przygotowuje zwarty brief handoff."""

    context_window_tokens: int = 32000
    warn_pct: float = 0.70
    critical_pct: float = 0.85
    used_tokens: int = 0
    warned_soft: bool = False
    warned_critical: bool = False
    dedupe_reads_window: int = 4
    deduped_reads_count: int = 0
    recent_reads: dict[tuple[str, str], tuple[int, str]] = field(default_factory=dict)
    files_touched: list[str] = field(default_factory=list)
    command_history: list[dict[str, Any]] = field(default_factory=list)

    def record_exchange(self, prompt_tokens: int, reply_tokens: int) -> None:
        self.used_tokens += max(0, int(prompt_tokens)) + max(0, int(reply_tokens))

    def usage_pct(self) -> float:
        if self.context_window_tokens <= 0:
            return 0.0
        return (100.0 * self.used_tokens) / float(self.context_window_tokens)

    def status_badge(self) -> str:
        if self.context_window_tokens <= 0:
            return ""
        pct = self.usage_pct()
        bang = "!" if pct >= self.critical_pct * 100.0 else ""
        return f"[ctx ~{pct:.0f}%{bang}]"

    def is_critical(self) -> bool:
        return self.context_window_tokens > 0 and self.usage_pct() >= (self.critical_pct * 100.0)

    def pressure_note(self) -> str:
        if self.context_window_tokens <= 0:
            return ""
        ratio = self.used_tokens / float(self.context_window_tokens)
        if ratio >= self.critical_pct and not self.warned_critical:
            self.warned_critical = True
            self.warned_soft = True
            return (
                f"UWAGA KONTEKST ({ratio * 100:.0f}% z ~{self.context_window_tokens} tok.): "
                "wątek zbliża się do limitu pamięci modelu — kończ bieżące zmiany, uruchom finalne testy i wywołaj done."
            )
        if ratio >= self.warn_pct and not self.warned_soft:
            self.warned_soft = True
            return (
                f"INFO KONTEKST ({ratio * 100:.0f}% z ~{self.context_window_tokens} tok.): "
                "oszczędzaj okno — używaj outline_file, around_line i search_text zamiast czytać całe pliki."
            )
        return ""

    def note_file_touched(self, rel_path: str) -> None:
        if rel_path and rel_path not in self.files_touched:
            self.files_touched.append(rel_path)
        self.invalidate_path(rel_path)

    def invalidate_path(self, rel_path: str) -> None:
        if not rel_path:
            return
        for key in [k for k in self.recent_reads if k[0] == rel_path]:
            self.recent_reads.pop(key, None)

    def check_and_record_read(self, rel_path: str, shown: str, file_hash: str, step: int) -> bool:
        """Zwraca True, jeśli identyczny zakres niezmienionego pliku był już odczytany w ostatnich N krokach."""
        if not rel_path or not shown or not file_hash or self.dedupe_reads_window <= 0:
            return False
        key = (rel_path, shown)
        prev = self.recent_reads.get(key)
        self.recent_reads[key] = (step, file_hash)
        if prev is not None:
            prev_step, prev_hash = prev
            if prev_hash == file_hash and (step - prev_step) <= self.dedupe_reads_window:
                self.deduped_reads_count += 1
                return True
        return False

    def record_command(self, command: str, exit_code: Any, error_locations: list[str] | None = None) -> None:
        self.command_history.append({
            "command": str(command)[:180],
            "exit_code": exit_code,
            "error_locations": list(error_locations or [])[:5],
        })
        if len(self.command_history) > 12:
            self.command_history = self.command_history[-12:]

    def build_handoff_brief(
        self,
        task: str,
        workspace: str,
        diff_summary: str = "",
        extra_notes: str = "",
        max_chars: int = 3500,
    ) -> str:
        """Tworzy zwarty brief przekazania stanu (handoff) do świeżego wątku lub wznowienia sesji."""
        lines = [
            "=== STAN ZADANIA (HANDOFF BRIEF) ===",
            f"Workspace: {workspace}",
            f"Cel użytkownika:\n{truncate_output(task.strip(), 700)}",
        ]
        if self.files_touched:
            lines.append("Zmodyfikowane pliki: " + ", ".join(self.files_touched[:20]))
        if self.command_history:
            lines.append("Ostatnie komendy:")
            for item in self.command_history[-5:]:
                loc = f" | błędy: {', '.join(item['error_locations'])}" if item["error_locations"] else ""
                lines.append(f"  - `{item['command']}` -> exit_code={item['exit_code']}{loc}")
        if diff_summary.strip():
            clean_diff, _ = redact_secrets(diff_summary.strip())
            lines.append("Skrót zmian (diff):\n" + truncate_output(clean_diff, 1400))
        if extra_notes.strip():
            lines.append("Dodatkowe notatki:\n" + extra_notes.strip())
        lines.append("Kontynuuj od powyższego stanu bez powtarzania ukończonych kroków.")
        body = "\n".join(lines)
        clean_body, _ = redact_secrets(body)
        return truncate_output(clean_body, max_chars)


@dataclass
class StuckEvent:
    level: str  # "none" | "nudge" | "pause"
    reason: str = ""
    hint_for_model: str = ""


class StuckDetector:
    """Wykrywa zapętlenia agenta: powtórzenie A->A->A, cykl ping-pong A->B->A->B oraz serię błędów."""

    def __init__(self) -> None:
        self._sigs: list[str] = []
        self._tools: list[str] = []
        self._consecutive_errors: int = 0
        self._ping_pong_cycles: int = 0

    def reset(self) -> None:
        self._sigs.clear()
        self._tools.clear()
        self._consecutive_errors = 0
        self._ping_pong_cycles = 0

    def before_dispatch(self, action_sig: str, tool_name: str) -> StuckEvent:
        """Sprawdza zapętlenie przed wykonaniem narzędzia."""
        self._sigs.append(action_sig)
        self._tools.append(tool_name)
        if len(self._sigs) > 12:
            self._sigs = self._sigs[-12:]
            self._tools = self._tools[-12:]

        # 1. Dokładne powtórzenia A -> A -> A
        if len(self._sigs) >= 3 and self._sigs[-1] == self._sigs[-2] == self._sigs[-3]:
            return StuckEvent(
                level="pause",
                reason=f"Model powtórzył identyczną akcję '{tool_name}' 3 razy z rzędu (pętla).",
            )
        if len(self._sigs) >= 2 and self._sigs[-1] == self._sigs[-2]:
            return StuckEvent(
                level="nudge",
                reason=f"Powtórzona akcja '{tool_name}'.",
                hint_for_model="UWAGA: Powtarzasz identyczne wywołanie narzędzia — zmień podejście lub odczytaj aktualny plik.",
            )

        # 2. Cykl ping-pong A -> B -> A -> B (gdzie A != B)
        if (
            len(self._sigs) >= 4
            and self._sigs[-1] == self._sigs[-3]
            and self._sigs[-2] == self._sigs[-4]
            and self._sigs[-1] != self._sigs[-2]
        ):
            self._ping_pong_cycles += 1
            if self._ping_pong_cycles >= 2:
                return StuckEvent(
                    level="pause",
                    reason=f"Model utknął w cyklu 2-krokowym ({self._tools[-2]} <-> {self._tools[-1]}).",
                )
            return StuckEvent(
                level="nudge",
                reason=f"Wykryto cykl 2-krokowy ({self._tools[-2]} <-> {self._tools[-1]}).",
                hint_for_model=(
                    f"UWAGA PĘTLA: powtarzasz cykl {self._tools[-2]} <-> {self._tools[-1]}. "
                    "Zmień strategię (np. użyj replace_lines, outline_file lub przeanalizuj pełny komunikat błędu)."
                ),
            )

        self._ping_pong_cycles = 0
        return StuckEvent(level="none")

    def after_result(self, result: dict[str, Any]) -> StuckEvent:
        """Śledzi serię kolejnych błędów narzędzi (error storm)."""
        if result.get("ok", True):
            self._consecutive_errors = 0
            return StuckEvent(level="none")
        self._consecutive_errors += 1
        if self._consecutive_errors >= 5:
            return StuckEvent(
                level="pause",
                reason=f"5 kolejnych błędów wywołań narzędzi z rzędu (ostatni: {str(result.get('error') or '')[:120]}).",
            )
        if self._consecutive_errors == 3:
            return StuckEvent(
                level="nudge",
                reason="3 kolejne błędy narzędzi.",
                hint_for_model=(
                    "UWAGA: 3 ostatnie akcje zakończyły się błędem. Zatrzymaj się na chwilę, "
                    "sprawdź nazwy plików (list_files) i dokładną treść (read_file) przed kolejną edycją."
                ),
            )
        return StuckEvent(level="none")


class SessionRegistry:
    """Lokalny rejestr ostatnich sesji harness-ai (do podglądu `--sessions` i wznawiania `--resume`)."""

    def __init__(self, sessions_dir: Path) -> None:
        self.sessions_dir = Path(sessions_dir)

    def save_session(
        self,
        session_id: str,
        workspace: Path | str,
        profile: str,
        mode: str = "single",
        status: str = "done",
        task: str = "",
        thread_url: str = "",
        judge_profile: str = "",
        judge_thread_url: str = "",
        files_modified: list[str] | None = None,
        last_cmd: str = "",
        last_exit_code: Any = None,
        handoff_brief: str = "",
        log_path: str = "",
    ) -> Path:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_id).strip("_") or f"session_{int(time.time())}"
        dest = self.sessions_dir / f"{safe_id}.json"
        clean_task, _ = redact_secrets(truncate_output(task, 1200))
        clean_brief, _ = redact_secrets(truncate_output(handoff_brief, 4000))
        payload = {
            "session_id": safe_id,
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "profile": profile,
            "judge_profile": judge_profile,
            "workspace": str(Path(workspace).resolve()) if workspace else "",
            "status": status,
            "task": clean_task,
            "thread_url": thread_url,
            "judge_thread_url": judge_thread_url,
            "files_modified": list(files_modified or [])[:40],
            "last_cmd": str(last_cmd)[:240],
            "last_exit_code": last_exit_code,
            "handoff_brief": clean_brief,
            "log_path": str(log_path),
        }
        dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return dest

    def list_sessions(self, limit: int = 20, workspace: Path | None = None) -> list[dict[str, Any]]:
        if not self.sessions_dir.is_dir():
            return []
        ws_norm = str(Path(workspace).resolve()).lower() if workspace is not None else ""
        items: list[dict[str, Any]] = []
        files = sorted(self.sessions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
            except (OSError, json.JSONDecodeError):
                continue
            if ws_norm and str(data.get("workspace") or "").lower() != ws_norm:
                continue
            items.append(data)
            if len(items) >= max(1, int(limit)):
                break
        return items

    def load_session(self, session_id: str | None = None, workspace: Path | None = None) -> dict[str, Any] | None:
        if session_id:
            cand = self.sessions_dir / (session_id if session_id.endswith(".json") else f"{session_id}.json")
            if cand.is_file():
                try:
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    return data if isinstance(data, dict) else None
                except (OSError, json.JSONDecodeError):
                    return None
        items = self.list_sessions(limit=1, workspace=workspace)
        return items[0] if items else None

    @staticmethod
    def format_sessions_table(sessions: list[dict[str, Any]]) -> str:
        if not sessions:
            return "[SESSIONS] Brak zapisanych sesji. Uruchom zadanie, aby zapisać stan do wznowienia (--resume)."
        lines = ["=== OSTATNIE SESJE HARNESS-AI (do wznowienia przez --resume) ==="]
        for s in sessions:
            sid = str(s.get("session_id") or "?")
            upd = str(s.get("updated") or "")
            mode = str(s.get("mode") or "single")
            prof = str(s.get("profile") or "?")
            if mode == "dual" and s.get("judge_profile"):
                prof = f"{prof}+{s['judge_profile']}"
            st = str(s.get("status") or "?")
            ws = Path(str(s.get("workspace") or "")).name or str(s.get("workspace") or "")
            task_preview = str(s.get("task") or "").replace("\n", " ")[:60]
            lines.append(f"  {sid:28} | {upd} | {mode:6} | {prof:18} | {st:8} | {ws} | {task_preview}")
        lines.append("Użycie: .\\harness.ps1 run <projekt> --resume [SESSION_ID]  (lub --resume w trybie dual)")
        return "\n".join(lines)
