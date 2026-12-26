"""Lokalne zbieranie i agregacja statystyk sesji/zadań harnessa (JSONL, zero telemetrii)."""

from __future__ import annotations

import csv
import html
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from harness.payload import estimate_tokens


@dataclass
class TaskMetrics:
    session_id: str
    profile: str
    workspace: str
    languages: list[str] = field(default_factory=list)
    timestamp_start: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))
    timestamp_end: str = ""
    epoch_start: float = field(default_factory=time.time)
    status: str = "in_progress"
    duration_s: float = 0.0
    turns: int = 0
    protocol_errors: int = 0
    transport_retries: int = 0
    prompt_chars_sent: int = 0
    reply_chars_received: int = 0
    est_tokens_sent: int = 0
    est_tokens_received: int = 0
    payload_truncations: int = 0
    model_wait_s: float = 0.0
    cmd_exec_s: float = 0.0
    delay_wait_s: float = 0.0
    tools_used: dict[str, int] = field(default_factory=dict)
    files_modified: list[str] = field(default_factory=list)
    commands_run: int = 0
    commands_passed: int = 0
    commands_failed: int = 0
    commands_rejected: int = 0
    secrets_redacted: int = 0
    syntax_warnings: int = 0

    def record_turn(
        self,
        prompt: str,
        reply_text: str,
        code_blocks: list[str],
        model_wait_s: float,
        delay_wait_s: float = 0.0,
        retries: int = 0,
        payload_trimmed: bool = False,
    ) -> None:
        self.turns += 1
        self.prompt_chars_sent += len(prompt)
        self.est_tokens_sent += estimate_tokens(prompt)
        reply_len = len(reply_text or "") + sum(len(b or "") for b in (code_blocks or []))
        self.reply_chars_received += reply_len
        self.est_tokens_received += estimate_tokens("x" * reply_len) if reply_len else 0
        self.model_wait_s = round(self.model_wait_s + max(0.0, model_wait_s), 3)
        self.delay_wait_s = round(self.delay_wait_s + max(0.0, delay_wait_s), 3)
        self.transport_retries += max(0, int(retries))
        if payload_trimmed:
            self.payload_truncations += 1

    def record_tool(self, tool: str, result: dict[str, Any]) -> None:
        self.tools_used[tool] = self.tools_used.get(tool, 0) + 1
        red = int(result.get("secrets_redacted") or 0)
        if red > 0:
            self.secrets_redacted += red

        if tool in {"write_file", "replace_in_file", "multi_replace_in_file", "delete_file"} and result.get("ok"):
            rel = str(result.get("path") or "")
            if rel and rel not in self.files_modified:
                self.files_modified.append(rel)
            syntax = result.get("syntax")
            if isinstance(syntax, dict) and not syntax.get("ok", True):
                self.syntax_warnings += 1

        if tool == "run_command":
            if result.get("rejected"):
                self.commands_rejected += 1
            elif "exit_code" in result:
                self.commands_run += 1
                self.cmd_exec_s = round(self.cmd_exec_s + float(result.get("duration_s") or 0.0), 3)
                if result.get("exit_code") == 0:
                    self.commands_passed += 1
                else:
                    self.commands_failed += 1

    def finish(self, status: str, started_monotonic: float | None = None) -> None:
        self.status = status
        self.timestamp_end = time.strftime("%Y-%m-%d %H:%M:%S")
        if started_monotonic is not None:
            self.duration_s = round(max(0.0, time.monotonic() - started_monotonic), 2)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def format_summary(self) -> str:
        tools_str = ", ".join(f"{k}={v}" for k, v in sorted(self.tools_used.items())) or "brak"
        files_str = ", ".join(self.files_modified[:6]) or "brak"
        if len(self.files_modified) > 6:
            files_str += f" (+{len(self.files_modified) - 6})"
        lines = [
            "---------------- STATYSTYKI ZADANIA ----------------",
            f"  Status: {self.status} | Profil: {self.profile} | Czas: {self.duration_s:.1f}s "
            f"(AI: {self.model_wait_s:.1f}s, CMD: {self.cmd_exec_s:.1f}s, Delay: {self.delay_wait_s:.1f}s)",
            f"  Tury: {self.turns} | Błędy protokołu: {self.protocol_errors} | Ponowienia: {self.transport_retries} | "
            f"Przycięcia payloadu: {self.payload_truncations}",
            f"  Ruch: wysłano {self.prompt_chars_sent} zn. (~{self.est_tokens_sent} tok.), "
            f"odebrano {self.reply_chars_received} zn. (~{self.est_tokens_received} tok.)",
            f"  Narzędzia: {tools_str}",
            f"  Komendy: OK={self.commands_passed}, FAIL={self.commands_failed}, ODRZUCONE={self.commands_rejected} | "
            f"Zmaskowane sekrety: {self.secrets_redacted} | Ostrzeżenia składni: {self.syntax_warnings}",
            f"  Zmodyfikowane pliki: {files_str}",
            "----------------------------------------------------",
        ]
        return "\n".join(lines)


class StatsStore:
    """Trwały, lokalny magazyn statystyk w formacie JSONL."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def record(self, metrics: TaskMetrics) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(metrics.to_dict(), ensure_ascii=False) + "\n")

    def load(self, profile: str | None = None, days: int | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        cutoff = (time.time() - days * 86400.0) if (days is not None and days > 0) else None
        records: list[dict[str, Any]] = []
        try:
            raw_lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if profile and rec.get("profile") != profile:
                continue
            if cutoff is not None and float(rec.get("epoch_start") or 0.0) < cutoff:
                continue
            records.append(rec)
        return records

    def reset(self) -> bool:
        if self.path.is_file():
            self.path.unlink()
            return True
        return False

    @staticmethod
    def export_csv(records: list[dict[str, Any]], dest: Path) -> int:
        """Eksportuje rekordy statystyk do pliku CSV (UTF-8 z BOM dla wygodnego otwarcia w Excel/VS Code)."""
        cols = [
            "timestamp_start", "session_id", "profile", "status", "workspace", "languages",
            "duration_s", "turns", "model_wait_s", "cmd_exec_s", "delay_wait_s",
            "prompt_chars_sent", "reply_chars_received", "est_tokens_sent", "est_tokens_received",
            "protocol_errors", "transport_retries", "payload_truncations",
            "commands_run", "commands_passed", "commands_failed", "commands_rejected",
            "secrets_redacted", "syntax_warnings", "files_modified",
        ]
        out_path = Path(dest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=cols)
            writer.writeheader()
            for r in records:
                row = {c: r.get(c, "") for c in cols}
                if isinstance(row["languages"], list):
                    row["languages"] = ",".join(str(x) for x in row["languages"])
                if isinstance(row["files_modified"], list):
                    row["files_modified"] = ";".join(str(x) for x in row["files_modified"])
                writer.writerow(row)
        return len(records)

    @staticmethod
    def export_html(
        records: list[dict[str, Any]],
        dest: Path,
        audit_entries: list[dict[str, Any]] | None = None,
    ) -> int:
        """Generuje samodzielny, 100% lokalny dashboard HTML ze statystykami i tabelą z filtrem (zero CDN)."""
        summary = StatsStore.aggregate(records)
        totals = summary.get("totals") or {}
        esc = html.escape

        prof_rows: list[str] = []
        speed_bars: list[tuple[str, float]] = []
        token_bars: list[tuple[str, float]] = []
        for pname, pdata in sorted((summary.get("by_profile") or {}).items()):
            pct = 100.0 * pdata["done"] / pdata["tasks"] if pdata["tasks"] else 0.0
            t_per_task = (pdata["turns"] / pdata["tasks"]) if pdata["tasks"] else 0.0
            s_per_turn = (pdata["duration_s"] / pdata["turns"]) if pdata["turns"] else 0.0
            tok_per_turn = (pdata["est_tokens_sent"] / pdata["turns"]) if pdata["turns"] else 0.0
            speed_bars.append((pname, round(s_per_turn, 2)))
            token_bars.append((pname, round(tok_per_turn, 1)))
            prof_rows.append(
                f"<tr><td><b>{esc(pname)}</b></td><td>{pdata['tasks']}</td>"
                f"<td><div class='bar'><span style='width:{pct:.0f}%'></span></div> {pct:.1f}%</td>"
                f"<td>{pdata['turns']} ({t_per_task:.1f}/z)</td><td>{pdata['duration_s']:.1f}s ({s_per_turn:.1f}s/tura)</td>"
                f"<td>{pdata['est_tokens_sent']} ({tok_per_turn:.0f}/tura)</td><td>{pdata['protocol_errors']}</td></tr>"
            )

        def _svg_hbar_chart(title: str, items: list[tuple[str, float]], unit: str, fill: str) -> str:
            if not items:
                return ""
            max_v = max((v for _, v in items), default=1.0) or 1.0
            row_h = 30
            h_px = 16 + len(items) * row_h
            svg_rows: list[str] = []
            for idx, (label, val) in enumerate(items):
                y = 10 + idx * row_h
                w = max(4.0, 240.0 * (val / max_v))
                svg_rows.append(
                    f"<text x='0' y='{y + 16}' fill='#cbd5e1' font-size='12' font-weight='600'>{esc(label[:14])}</text>"
                    f"<rect x='110' y='{y + 4}' width='240' height='16' rx='4' fill='#0f172a'/>"
                    f"<rect x='110' y='{y + 4}' width='{w:.1f}' height='16' rx='4' fill='{fill}'/>"
                    f"<text x='358' y='{y + 16}' fill='#f8fafc' font-size='12'>{val:.1f} {esc(unit)}</text>"
                )
            return (
                f"<div class='chart-card'><div class='chart-title'>{esc(title)}</div>"
                f"<svg viewBox='0 0 440 {h_px}' width='100%' height='{h_px}' role='img' aria-label='{esc(title)}'>"
                + "".join(svg_rows) + "</svg></div>"
            )

        charts_html = ""
        if speed_bars:
            charts_html = (
                "<div class='charts'>"
                + _svg_hbar_chart("Średni czas na turę (mniej = szybciej)", speed_bars, "s/tura", "#38bdf8")
                + _svg_hbar_chart("Średnie tokeny wysłane na turę", token_bars, "tok/t", "#a78bfa")
                + "</div>"
            )

        task_rows: list[str] = []
        for r in reversed(records[-200:]):
            st = str(r.get("status") or "unknown")
            sid = str(r.get("session_id") or "")
            role = "JUDGE" if sid.endswith("_judge") else ("DEV" if sid.endswith("_dev") else "SINGLE")
            langs = ", ".join(str(x) for x in (r.get("languages") or []))
            ws = Path(str(r.get("workspace") or "")).name or str(r.get("workspace") or "")
            task_rows.append(
                f"<tr data-prof='{esc(str(r.get('profile') or ''))}' data-status='{esc(st)}' data-role='{role}'>"
                f"<td>{esc(str(r.get('timestamp_start') or ''))}</td>"
                f"<td>{esc(str(r.get('profile') or ''))}</td>"
                f"<td><span class='badge role-{role.lower()}'>{role}</span></td>"
                f"<td><span class='badge st-{esc(st)}'>{esc(st)}</span></td>"
                f"<td>{esc(ws)}</td><td>{esc(langs)}</td>"
                f"<td>{int(r.get('turns') or 0)}</td>"
                f"<td>{float(r.get('duration_s') or 0.0):.1f}s</td>"
                f"<td>{int(r.get('est_tokens_sent') or 0)}</td>"
                f"<td>{int(r.get('commands_rejected') or 0)}</td>"
                f"<td>{int(r.get('secrets_redacted') or 0)}</td></tr>"
            )

        audit_html = ""
        if audit_entries:
            arows = "".join(
                f"<tr><td>{esc(str(e.get('timestamp') or ''))}</td>"
                f"<td>{esc(str(e.get('event') or ''))}</td>"
                f"<td>{esc(str(e.get('path') or e.get('command') or ''))[:120]}</td>"
                f"<td>{esc(str(e.get('reason') or e.get('exit_code') or ''))[:120]}</td></tr>"
                for e in reversed(audit_entries[-50:])
            )
            audit_html = (
                "<h2>Ostatnie zdarzenia audytu bezpieczeństwa</h2>"
                "<div class='table-wrap'><table><thead><tr><th>Czas</th><th>Zdarzenie</th><th>Cel / Komenda</th><th>Szczegóły</th></tr></thead>"
                f"<tbody>{arows}</tbody></table></div>"
            )

        doc = f"""<!doctype html>
<html lang="pl"><head><meta charset="utf-8"><title>harness-ai — Raport statystyk</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }}
  h1, h2 {{ color:#f8fafc; margin:0 0 14px; }}
  .sub {{ color:#94a3b8; margin-bottom:20px; font-size:13px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:24px; }}
  .card {{ background:#1e293b; border:1px solid #334155; border-radius:10px; padding:14px; }}
  .card .k {{ color:#94a3b8; font-size:12px; text-transform:uppercase; }}
  .card .v {{ font-size:24px; font-weight:700; margin-top:4px; color:#38bdf8; }}
  .table-wrap {{ width:100%; overflow-x:auto; border-radius:8px; margin-bottom:24px; }}
  table {{ width:100%; border-collapse:collapse; background:#1e293b; border-radius:8px; overflow:hidden; margin:0; font-size:13px; }}
  th, td {{ padding:9px 11px; text-align:left; border-bottom:1px solid #334155; }}
  th {{ background:#0b1220; color:#94a3b8; font-weight:600; }}
  .bar {{ display:inline-block; width:80px; height:8px; background:#334155; border-radius:4px; vertical-align:middle; margin-right:6px; }}
  .bar span {{ display:block; height:100%; background:#22c55e; border-radius:4px; }}
  .badge {{ padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
  .st-done {{ background:#14532d; color:#86efac; }}
  .st-aborted, .st-limit, .st-budget {{ background:#713f12; color:#fde047; }}
  .st-error {{ background:#7f1d1d; color:#fca5a5; }}
  .role-dev {{ background:#1e3a8a; color:#93c5fd; }}
  .role-judge {{ background:#4c1d95; color:#d8b4fe; }}
  .role-single {{ background:#334155; color:#cbd5e1; }}
  .charts {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:14px; margin-bottom:24px; }}
  .chart-card {{ background:#1e293b; border:1px solid #334155; border-radius:10px; padding:14px; }}
  .chart-title {{ color:#94a3b8; font-size:12px; text-transform:uppercase; margin-bottom:10px; font-weight:600; }}
  .filter {{ display:flex; gap:10px; align-items:center; margin-bottom:10px; flex-wrap:wrap; }}
  input, select {{ background:#1e293b; color:#e2e8f0; border:1px solid #475569; border-radius:6px; padding:6px 10px; }}
  input {{ width:280px; }}
</style></head>
<body>
  <h1>harness-ai — Dashboard statystyk</h1>
  <div class="sub">Wygenerowano lokalnie: {esc(time.strftime('%Y-%m-%d %H:%M:%S'))} | 100% offline (zero telemetrii, zero CDN)</div>
  <div class="cards">
    <div class="card"><div class="k">Zadania łącznie</div><div class="v">{summary['total_tasks']}</div></div>
    <div class="card"><div class="k">Skuteczność (done)</div><div class="v">{summary['success_rate_pct']}%</div></div>
    <div class="card"><div class="k">Śr. tur / zadanie</div><div class="v">{summary.get('avg_turns', 0)}</div></div>
    <div class="card"><div class="k">Tokeny wysłane (~)</div><div class="v">{totals.get('est_tokens_sent', 0)}</div></div>
    <div class="card"><div class="k">Komendy odrzucone</div><div class="v">{totals.get('commands_rejected', 0)}</div></div>
    <div class="card"><div class="k">Sekrety zmaskowane</div><div class="v">{totals.get('secrets_redacted', 0)}</div></div>
  </div>
  {charts_html}
  <h2>Porównanie profili</h2>
  <div class="table-wrap"><table><thead><tr><th>Profil</th><th>Zadania</th><th>Skuteczność</th><th>Tury</th><th>Czas</th><th>Tok. wysł.</th><th>Bł. prot.</th></tr></thead>
  <tbody>{''.join(prof_rows) or '<tr><td colspan="7">Brak danych</td></tr>'}</tbody></table></div>
  <h2>Historia zadań</h2>
  <div class="filter">
    <input id="q" type="text" placeholder="Filtruj (profil, status, projekt, język)...">
    <select id="roleFilter" aria-label="Filtr roli">
      <option value="">Wszystkie role</option>
      <option value="DEV">Dual: DEV</option>
      <option value="JUDGE">Dual: JUDGE</option>
      <option value="SINGLE">Single-Chat</option>
    </select>
  </div>
  <div class="table-wrap"><table id="tasks"><thead><tr><th>Start</th><th>Profil</th><th>Rola</th><th>Status</th><th>Projekt</th><th>Języki</th><th>Tury</th><th>Czas</th><th>Tok.</th><th>Odrz.</th><th>Sekr.</th></tr></thead>
  <tbody>{''.join(task_rows) or '<tr><td colspan="11">Brak danych</td></tr>'}</tbody></table></div>
  {audit_html}
  <script>
    const q = document.getElementById('q');
    const rf = document.getElementById('roleFilter');
    function applyFilters() {{
      const v = q.value.toLowerCase();
      const role = rf.value;
      document.querySelectorAll('#tasks tbody tr').forEach(tr => {{
        const matchTxt = tr.textContent.toLowerCase().includes(v);
        const matchRole = !role || tr.dataset.role === role;
        tr.style.display = (matchTxt && matchRole) ? '' : 'none';
      }});
    }}
    q.addEventListener('input', applyFilters);
    rf.addEventListener('change', applyFilters);
  </script>
</body></html>"""
        out_path = Path(dest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(doc, encoding="utf-8")
        return len(records)

    @staticmethod
    def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(records)
        if total == 0:
            return {
                "total_tasks": 0,
                "done_tasks": 0,
                "success_rate_pct": 0.0,
                "by_status": {},
                "by_profile": {},
                "by_language": {},
                "tools_used": {},
                "totals": {},
            }

        by_status: dict[str, int] = {}
        by_profile: dict[str, dict[str, Any]] = {}
        by_language: dict[str, int] = {}
        tools_used: dict[str, int] = {}
        totals = {
            "turns": 0,
            "duration_s": 0.0,
            "model_wait_s": 0.0,
            "cmd_exec_s": 0.0,
            "delay_wait_s": 0.0,
            "prompt_chars_sent": 0,
            "reply_chars_received": 0,
            "est_tokens_sent": 0,
            "est_tokens_received": 0,
            "protocol_errors": 0,
            "transport_retries": 0,
            "payload_truncations": 0,
            "commands_run": 0,
            "commands_passed": 0,
            "commands_failed": 0,
            "commands_rejected": 0,
            "secrets_redacted": 0,
            "syntax_warnings": 0,
            "files_modified_total": 0,
        }

        for r in records:
            st = str(r.get("status") or "unknown")
            by_status[st] = by_status.get(st, 0) + 1

            prof = str(r.get("profile") or "unknown")
            pb = by_profile.setdefault(prof, {
                "tasks": 0, "done": 0, "turns": 0, "duration_s": 0.0,
                "est_tokens_sent": 0, "est_tokens_received": 0, "protocol_errors": 0,
            })
            pb["tasks"] += 1
            if st == "done":
                pb["done"] += 1
            pb["turns"] += int(r.get("turns") or 0)
            pb["duration_s"] = round(pb["duration_s"] + float(r.get("duration_s") or 0.0), 2)
            pb["est_tokens_sent"] += int(r.get("est_tokens_sent") or 0)
            pb["est_tokens_received"] += int(r.get("est_tokens_received") or 0)
            pb["protocol_errors"] += int(r.get("protocol_errors") or 0)

            for lang in (r.get("languages") or []):
                by_language[str(lang)] = by_language.get(str(lang), 0) + 1

            for tname, tcnt in (r.get("tools_used") or {}).items():
                tools_used[str(tname)] = tools_used.get(str(tname), 0) + int(tcnt or 0)

            for k in totals:
                if k == "files_modified_total":
                    totals[k] += len(r.get("files_modified") or [])
                elif isinstance(totals[k], float):
                    totals[k] = round(totals[k] + float(r.get(k) or 0.0), 2)
                else:
                    totals[k] += int(r.get(k) or 0)

        done_tasks = by_status.get("done", 0)
        return {
            "total_tasks": total,
            "done_tasks": done_tasks,
            "success_rate_pct": round(100.0 * done_tasks / total, 1),
            "avg_turns": round(totals["turns"] / total, 2),
            "avg_duration_s": round(totals["duration_s"] / total, 2),
            "by_status": by_status,
            "by_profile": by_profile,
            "by_language": by_language,
            "tools_used": dict(sorted(tools_used.items(), key=lambda kv: (-kv[1], kv[0]))),
            "totals": totals,
        }

    @staticmethod
    def format_report(summary: dict[str, Any], recent: list[dict[str, Any]] | None = None) -> str:
        if summary["total_tasks"] == 0:
            return "[STATS] Brak zapisanych statystyk zadań."

        t = summary["totals"]
        lines = [
            "==================== STATYSTYKI HARNESS-AI ====================",
            f"Zadania: {summary['total_tasks']} (sukces: {summary['done_tasks']}, {summary['success_rate_pct']}%) | "
            f"Śr. tur: {summary['avg_turns']} | Śr. czas: {summary['avg_duration_s']}s",
            f"Statusy: {', '.join(f'{k}={v}' for k, v in sorted(summary['by_status'].items()))}",
            f"Czas łącznie: {t['duration_s']}s (AI: {t['model_wait_s']}s, CMD: {t['cmd_exec_s']}s, Delay: {t['delay_wait_s']}s)",
            f"Ruch łącznie: ~{t['est_tokens_sent']} tok. wysłanych ({t['prompt_chars_sent']} zn.) / "
            f"~{t['est_tokens_received']} tok. odebranych ({t['reply_chars_received']} zn.)",
            f"Bezpieczeństwo i jakość: komendy OK={t['commands_passed']} FAIL={t['commands_failed']} "
            f"ODRZUCONE={t['commands_rejected']} | sekrety zmaskowane={t['secrets_redacted']} | "
            f"ostrzeżenia składni={t['syntax_warnings']} | przycięcia payloadu={t['payload_truncations']} | "
            f"błędy protokołu={t['protocol_errors']} | ponowienia={t['transport_retries']}",
        ]
        if summary["by_profile"]:
            lines.append("\nPorównanie profili:")
            lines.append(f"  {'Profil':12} {'Zad.':>5} {'OK%':>6} {'Tury':>6} {'Tur/z':>6} {'Czas(s)':>9} {'s/tura':>7} {'Tok.wysł':>10} {'Bł.prot':>8}")
            for pname, pdata in sorted(summary["by_profile"].items()):
                pct = 100.0 * pdata["done"] / pdata["tasks"] if pdata["tasks"] else 0.0
                t_per_task = pdata["turns"] / pdata["tasks"] if pdata["tasks"] else 0.0
                s_per_turn = pdata["duration_s"] / pdata["turns"] if pdata["turns"] else 0.0
                lines.append(
                    f"  {pname:12} {pdata['tasks']:>5} {pct:>5.1f}% {pdata['turns']:>6} {t_per_task:>6.1f} "
                    f"{pdata['duration_s']:>9.1f} {s_per_turn:>7.1f} {pdata['est_tokens_sent']:>10} {pdata['protocol_errors']:>8}"
                )
        if summary["by_language"]:
            lines.append("\nJęzyki projektów: " + ", ".join(f"{k}={v}" for k, v in sorted(summary["by_language"].items())))
        if summary["tools_used"]:
            lines.append("Narzędzia:        " + ", ".join(f"{k}={v}" for k, v in summary["tools_used"].items()))
        if recent:
            lines.append("\nOstatnie zadania:")
            for r in recent[-5:]:
                ws_name = Path(str(r.get("workspace") or "")).name or "?"
                lines.append(
                    f"  {r.get('timestamp_start', '?')} | {str(r.get('profile', '?')):10} | "
                    f"{str(r.get('status', '?')):7} | tury={r.get('turns', 0):>2} | "
                    f"{float(r.get('duration_s') or 0):>5.1f}s | {ws_name}"
                )
        lines.append("===============================================================")
        return "\n".join(lines)
