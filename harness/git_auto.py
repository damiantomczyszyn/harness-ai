"""Bezpieczne, automatyczne commity Git w kluczowych etapach pracy agenta (--auto-commit).

Zasady bezpieczeństwa:
- Wyłącznie `subprocess.run(["git", ...], shell=False)` — zero powłoki.
- Nigdy nie wykonuje `git push` ani `git reset --hard`.
- Przed każdym `git add` filtruje pliki przez `is_sensitive_path()` — pliki `.env`, `*.key`,
  `secrets.json`, `*.pem`, `*.pfx` NIGDY nie trafią do commita.
- Opcjonalna gałąź robocza (`--auto-commit-branch`) izoluje commity agenta od gałęzi `main`.
- Redaguje ewentualne sekrety z treści komunikatu commita i rejestruje każdy commit w `audit.jsonl`.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from harness.security import is_sensitive_path, redact_secrets


@dataclass
class CommitRecord:
    stage: str
    sha: str
    message: str
    files: list[str] = field(default_factory=list)
    skipped_sensitive: list[str] = field(default_factory=list)
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))


class GitAutoCommitter:
    """Tworzy czytelne commity Git w kluczowych momentach (runda DEV, testy Sędziego, zatwierdzenie)."""

    def __init__(
        self,
        workspace: Path,
        enabled: bool = False,
        branch: str = "",
        audit_logger: Any = None,
        echo: Callable[..., None] = print,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.enabled = bool(enabled)
        self.branch = (branch or "").strip()
        self.audit_logger = audit_logger
        self.echo = echo
        self.records: list[CommitRecord] = []
        self._warned_no_repo = False
        self._branch_ready = False

    def _run_git(self, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.workspace),
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def is_git_repo(self) -> bool:
        try:
            proc = self._run_git(["rev-parse", "--is-inside-work-tree"], timeout=10)
            return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
        except (OSError, subprocess.TimeoutExpired):
            return False

    def current_branch(self) -> str:
        try:
            proc = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def ensure_work_branch(self) -> str | None:
        """Przełącza lub tworzy bezpieczną gałąź roboczą dla commitów agenta (jeśli ustawiono `branch`)."""
        if not self.enabled or not self.branch or self._branch_ready:
            return self.branch or None
        if not self.is_git_repo():
            return None
        chk = self._run_git(["rev-parse", "--verify", self.branch])
        if chk.returncode == 0:
            res = self._run_git(["checkout", self.branch])
        else:
            res = self._run_git(["checkout", "-b", self.branch])
        if res.returncode != 0:
            self.echo(f"[AUTO-COMMIT WARN] Nie udało się przełączyć na gałąź '{self.branch}': {res.stderr.strip()}")
            return None
        self._branch_ready = True
        self.echo(f"[AUTO-COMMIT] Aktywna gałąź robocza: {self.branch}")
        return self.branch

    def _identity_args(self) -> list[str]:
        extra: list[str] = []
        name_p = self._run_git(["config", "user.name"])
        if name_p.returncode != 0 or not name_p.stdout.strip():
            extra += ["-c", "user.name=harness-ai"]
        mail_p = self._run_git(["config", "user.email"])
        if mail_p.returncode != 0 or not mail_p.stdout.strip():
            extra += ["-c", "user.email=harness-ai@local"]
        return extra

    def list_changed_files(self) -> tuple[list[str], list[str]]:
        """Zwraca (bezpieczne_pliki, pominięte_pliki_wrażliwe) z `git status --porcelain`."""
        proc = self._run_git(["-c", "core.quotepath=false", "status", "--porcelain", "-uall"])
        if proc.returncode != 0:
            return [], []
        safe: list[str] = []
        skipped: list[str] = []
        for raw_line in proc.stdout.splitlines():
            if len(raw_line) < 4:
                continue
            path_part = raw_line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            if path_part.startswith('"') and path_part.endswith('"'):
                path_part = path_part[1:-1]
            norm = path_part.replace("\\", "/")
            if not norm or norm.endswith("/"):
                continue
            if is_sensitive_path(norm):
                skipped.append(norm)
            else:
                safe.append(norm)
        return safe, skipped

    def commit_stage(
        self,
        stage: str,
        summary: str,
        details: list[str] | None = None,
        prefix: str = "chore",
        allow_empty: bool = False,
    ) -> CommitRecord | None:
        """Zapisuje stan etapu w lokalnym repozytorium Git (pomija wrażliwe pliki i puste commity, chyba że allow_empty=True)."""
        if not self.enabled:
            return None
        if not self.is_git_repo():
            if not self._warned_no_repo:
                self._warned_no_repo = True
                self.echo(f"[AUTO-COMMIT] Pominięto — katalog '{self.workspace}' nie jest repozytorium Git.")
            return None

        self.ensure_work_branch()
        safe_files, skipped = self.list_changed_files()
        if skipped:
            self.echo(f"[AUTO-COMMIT WARN] Pominięto wrażliwe pliki (nigdy nie trafiają do commita): {', '.join(skipped[:8])}")
        if not safe_files and not allow_empty:
            return None

        # Dodajemy wyłącznie zweryfikowane pliki (z obsługą usunięć przez -A -- <plik>)
        staged_files: list[str] = []
        if safe_files:
            add_res = self._run_git(["add", "-A", "--", *safe_files])
            if add_res.returncode != 0:
                self.echo(f"[AUTO-COMMIT WARN] git add nie powiódł się: {add_res.stderr.strip()}")
                return None

            staged_proc = self._run_git(["-c", "core.quotepath=false", "diff", "--cached", "--name-only"])
            staged_files = [ln.strip() for ln in staged_proc.stdout.splitlines() if ln.strip()]
            if not staged_files and not allow_empty:
                return None

        clean_summary, _ = redact_secrets(" ".join((summary or stage).split())[:120])
        title = f"{prefix}(harness): [{stage}] {clean_summary}"
        body_lines = [title]
        if details:
            body_lines.append("")
            for d in details[:25]:
                clean_d, _ = redact_secrets(str(d).strip())
                if clean_d:
                    body_lines.append(f"- {clean_d[:240]}")
        full_msg = "\n".join(body_lines)

        id_args = self._identity_args()
        commit_cmd = [*id_args, "commit"]
        if not staged_files and allow_empty:
            commit_cmd.append("--allow-empty")
        commit_cmd.extend(["-m", full_msg])
        commit_res = self._run_git(commit_cmd)
        if commit_res.returncode != 0:
            self.echo(f"[AUTO-COMMIT WARN] git commit nie powiódł się: {commit_res.stderr.strip() or commit_res.stdout.strip()}")
            return None

        sha_proc = self._run_git(["rev-parse", "--short", "HEAD"])
        sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else "?"
        rec = CommitRecord(
            stage=stage,
            sha=sha,
            message=title,
            files=staged_files,
            skipped_sensitive=skipped,
        )
        self.records.append(rec)
        if self.audit_logger is not None:
            self.audit_logger.record(
                "auto_commit",
                workspace=self.workspace.name,
                stage=stage,
                sha=sha,
                files=len(staged_files),
                skipped_sensitive=len(skipped) or None,
            )
        self.echo(f"[AUTO-COMMIT] {sha} | {stage} | pliki={len(staged_files)} | {title}")
        return rec

    def format_history(self) -> str:
        if not self.records:
            return "[AUTO-COMMIT] Brak utworzonych commitów w tej sesji."
        lines = [f"Automatyczne commity Git ({len(self.records)}):"]
        for r in self.records:
            lines.append(f"  {r.sha} | {r.stage:22} | pliki={len(r.files):2} | {r.message}")
        return "\n".join(lines)
