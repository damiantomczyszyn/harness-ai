"""Autonomiczna pętla agenta (analiza -> edycja -> testy -> logi -> poprawka -> weryfikacja).

Odpowiedzialność modułu:
- Zarządzanie cyklem jednego zadania (`run_agent_task`) w czytelnych, krótkich krokach:
  budżety czasu/tokenów -> wywołanie web-chatu -> parsowanie akcji -> detekcja zapętleń
  -> wykonanie narzędzia w sandboxie -> deduplikacja odczytów -> bramka weryfikacji przed `done`.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from harness.config import MAX_PAYLOAD_CHARS, MAX_PROTOCOL_ERRORS
from harness.context_guard import ContextWindowMonitor, StuckDetector
from harness.payload import detect_transient_chat_error, estimate_tokens
from harness.protocol import (
    PROTOCOL_REMINDER,
    RunLogger,
    _drain_stdin,
    _pause_for_hint,
    build_system_prompt,
    extract_actions,
    format_tool_result,
    normalize_action,
)
from harness.stats import TaskMetrics


def _check_budget_limits(
    max_tokens: int,
    est_tokens_total: int,
    max_duration_s: float,
    started: float,
    echo: Callable[..., None],
    logger: RunLogger,
) -> bool:
    """Zwraca True, jeśli przekroczono budżet tokenów lub czasu zadania."""
    if max_tokens > 0 and est_tokens_total >= max_tokens:
        echo(f"[BUDGET] Osiągnięto limit szacowanych tokenów zadania ({est_tokens_total}/{max_tokens}).")
        logger.log("STOP", f"limit tokenów: {est_tokens_total}/{max_tokens}")
        return True
    if max_duration_s > 0 and (time.monotonic() - started) >= max_duration_s:
        echo(f"[BUDGET] Osiągnięto limit czasu zadania ({max_duration_s:.0f}s).")
        logger.log("STOP", f"limit czasu: {max_duration_s}s")
        return True
    return False


def _maybe_dedupe_read(
    tool: str,
    args: dict[str, Any],
    result: dict[str, Any],
    sandbox: Any,
    ctx_mon: ContextWindowMonitor,
    step: int,
) -> dict[str, Any]:
    """Zastępuje powtórny odczyt niezmienionego dużego fragmentu krótkim wskaźnikiem (oszczędność tokenów)."""
    if tool != "read_file" or not result.get("ok") or len(str(result.get("content") or "")) <= 400:
        return result
    rel_p = str(result.get("path") or args.get("path") or "")
    f_hash = sandbox.file_hash_for(rel_p) if hasattr(sandbox, "file_hash_for") else ""
    if not ctx_mon.check_and_record_read(rel_p, str(result.get("shown") or ""), f_hash, step):
        return result
    return {
        **result,
        "already_read_unchanged": True,
        "content": (
            f"[POMINIĘTO DUPLIKAT — plik '{rel_p}' ({result.get('shown')}) nie zmienił się "
            "od ostatniego odczytu kilka kroków temu; skorzystaj z treści z historii czatu.]"
        ),
    }


def run_agent_task(
    driver: Any,
    sandbox: Any,
    task: str,
    first_turn_in_chat: bool,
    max_steps: int,
    logger: RunLogger,
    input_func: Callable[[str], str] | None = None,
    echo: Callable[..., None] = print,
    on_reply: Callable[[], None] | None = None,
    metrics: TaskMetrics | None = None,
    max_tokens: int = 0,
    max_duration_s: float = 0.0,
    on_done: Callable[[str], None] | None = None,
    role_prefix: str = "",
    auto_verify: bool = False,
    context_monitor: ContextWindowMonitor | None = None,
) -> str:
    """Pętla agenta dla jednego zadania. Zwraca 'done' | 'aborted' | 'limit' | 'budget'."""
    inp = input_func or input
    started = time.monotonic()
    est_tokens_total = 0
    ctx_mon = context_monitor if context_monitor is not None else ContextWindowMonitor(
        context_window_tokens=int(getattr(getattr(driver, "cfg", None), "context_window_tokens", 32000) or 32000)
    )

    if first_turn_in_chat:
        style = getattr(getattr(driver, "cfg", None), "prompt_style", "standard") or "standard"
        next_prompt = f"{build_system_prompt(sandbox, style=style)}\nZADANIE UŻYTKOWNIKA:\n{task}"
    else:
        next_prompt = f"NOWE ZADANIE UŻYTKOWNIKA:\n{task}\n\n{PROTOCOL_REMINDER}"
    logger.log("TASK", task)

    def _finish(status: str) -> str:
        if metrics is not None:
            metrics.finish(status, started_monotonic=started)
        return status

    step = 0
    protocol_errors = 0
    chat_error_retries = 0
    dirty = False
    verify_nudged = False
    last_cmd_exit_code: int | None = None
    last_cmd_str = ""
    auto_verify_attempts = 0
    stuck = StuckDetector()

    while True:
        if _check_budget_limits(max_tokens, est_tokens_total, max_duration_s, started, echo, logger):
            return _finish("budget")

        step += 1
        if step > max_steps:
            _drain_stdin()
            try:
                ans = inp(f"\nOsiągnięto limit {max_steps} kroków. Dodać kolejne 10? [y/N]: ").strip().lower()
            except EOFError:
                ans = ""
            if ans != "y":
                echo("[STOP] Przerwano przez limit kroków.")
                logger.log("STOP", "limit kroków")
                return _finish("limit")
            max_steps += 10

        hdr_role = f"{role_prefix} " if role_prefix else ""
        ctx_badge = f" {ctx_mon.status_badge()}" if ctx_mon.used_tokens > 0 else ""
        echo(f"\n================ {hdr_role}KROK {step}/{max_steps}{ctx_badge} ================")
        logger.log(f"STEP {step} PROMPT", next_prompt)

        try:
            t_send = time.monotonic()
            raw_reply, code_blocks = driver.send_and_receive(next_prompt)
            turn_elapsed = time.monotonic() - t_send

            reply_len = len(raw_reply or "") + sum(len(b or "") for b in (code_blocks or []))
            p_tok = estimate_tokens(next_prompt)
            r_tok = estimate_tokens("x" * reply_len) if reply_len else 0
            est_tokens_total += p_tok + r_tok
            ctx_mon.record_exchange(p_tok, r_tok)

            if metrics is not None:
                delay_w = float(getattr(driver, "last_delay_waited", 0.0) or 0.0)
                metrics.record_turn(
                    prompt=next_prompt,
                    reply_text=raw_reply,
                    code_blocks=code_blocks,
                    model_wait_s=max(0.0, turn_elapsed - delay_w),
                    delay_wait_s=delay_w,
                    retries=int(getattr(driver, "last_retries", 0) or 0),
                    payload_trimmed=bool(getattr(driver, "last_payload_trimmed", False)),
                )
            if on_reply is not None:
                on_reply()
            logger.log(f"STEP {step} REPLY", raw_reply + "".join(f"\n[PRE]\n{b}" for b in code_blocks))

            # --- 1. Parsowanie odpowiedzi modelu ---
            actions = extract_actions(raw_reply, code_blocks)
            if not actions:
                transient_err = detect_transient_chat_error(raw_reply, code_blocks)
                cfg_obj = getattr(driver, "cfg", None)
                max_chat_retries = int(getattr(cfg_obj, "transport_retries", 1) or 0)
                if transient_err and chat_error_retries < max_chat_retries:
                    chat_error_retries += 1
                    if metrics is not None:
                        metrics.transport_retries += 1
                    backoff = float(getattr(cfg_obj, "retry_backoff_seconds", 3.0) or 0.0) * chat_error_retries
                    echo(
                        f"[WARN] Błąd po stronie web-chatu ({transient_err}). "
                        f"Ponawiam ten sam prompt ({chat_error_retries}/{max_chat_retries}) za {backoff:.1f}s..."
                    )
                    if backoff > 0:
                        getattr(driver, "_sleep", time.sleep)(backoff)
                    continue
                chat_error_retries = 0
                protocol_errors += 1
                if metrics is not None:
                    metrics.protocol_errors += 1
                echo('[WARN] Brak poprawnego bloku ```json z kluczem "tool" w odpowiedzi modelu.')
                if protocol_errors >= MAX_PROTOCOL_ERRORS:
                    hint = _pause_for_hint(input_func, echo, f"{protocol_errors} odpowiedzi z rzędu bez poprawnej akcji.")
                    if hint is None:
                        logger.log("ABORT", "błędy protokołu")
                        return _finish("aborted")
                    protocol_errors = 0
                    chat_error_retries = 0
                    next_prompt = f"PODPOWIEDŹ OD UŻYTKOWNIKA:\n{hint}\n\n{PROTOCOL_REMINDER}"
                    continue
                next_prompt = (
                    'BŁĄD PROTOKOŁU: nie wykryto poprawnego JSON-a z kluczem "tool". '
                    + PROTOCOL_REMINDER
                    + '\nPrzykład:\n```json\n{"tool": "list_files", "args": {"path": "."}}\n```'
                )
                continue

            protocol_errors = 0
            chat_error_retries = 0

            tool, args, err = normalize_action(actions[0])
            if err:
                if metrics is not None:
                    metrics.protocol_errors += 1
                next_prompt = f"BŁĄD PROTOKOŁU: {err}\n{PROTOCOL_REMINDER}"
                continue

            note = ""
            if len(actions) > 1:
                note = f"UWAGA: odpowiedź zawierała {len(actions)} akcje — wykonano tylko pierwszą ({tool})."

            agent_lbl = role_prefix or "AGENT"
            echo(f"[{agent_lbl} -> {tool}] {json.dumps(args, ensure_ascii=False)[:300]}")

            # --- 2. Obsługa zakończenia zadania (`done`) i bramki weryfikacji ---
            if tool == "done":
                test_cmd = (getattr(sandbox, "test_command", "") or "").strip()
                auto_verify_note = ""
                if (
                    auto_verify
                    and test_cmd
                    and not getattr(sandbox, "dry_run", False)
                    and (dirty or last_cmd_exit_code not in (0,))
                    and auto_verify_attempts < 2
                ):
                    auto_verify_attempts += 1
                    echo(f"\n[AUTO-VERIFY {auto_verify_attempts}/2] Uruchamiam bramkę testową przed done: {test_cmd}")
                    vres = sandbox.run_command(test_cmd)
                    if metrics is not None:
                        metrics.record_tool("run_command", vres)
                    vcode = vres.get("exit_code")
                    ctx_mon.record_command(test_cmd, vcode, vres.get("error_locations"))
                    last_cmd_exit_code = vcode if isinstance(vcode, int) else None
                    last_cmd_str = test_cmd
                    logger.log(f"STEP {step} AUTO-VERIFY", json.dumps(vres, ensure_ascii=False, indent=1))
                    dirty = False
                    if vres.get("ok") and vcode == 0:
                        auto_verify_note = f"\n[AUTO-VERIFY PASS] `{test_cmd}` -> exit_code=0."
                    else:
                        max_payload = getattr(getattr(driver, "cfg", None), "max_payload_chars", MAX_PAYLOAD_CHARS)
                        next_prompt = format_tool_result(
                            "run_command",
                            vres,
                            note=f"BRAMKA AUTO-VERIFY ZABLOKOWAŁA `done`: `{test_cmd}` nie przeszło. Napraw błąd i spróbuj ponownie.",
                            max_payload_chars=max_payload,
                        )
                        continue
                elif dirty and not verify_nudged:
                    verify_nudged = True
                    next_prompt = (
                        "Zmieniłeś pliki po ostatnim uruchomieniu komendy. Zanim wywołasz done, uruchom "
                        "testy/program przez run_command i potwierdź wynik w logach.\n" + PROTOCOL_REMINDER
                    )
                    continue
                elif last_cmd_exit_code not in (None, 0) and not verify_nudged:
                    verify_nudged = True
                    next_prompt = (
                        f"Ostatnia komenda (`{last_cmd_str}`) zakończyła się błędem (exit_code={last_cmd_exit_code}). "
                        "Zanim wywołasz done, napraw błąd i potwierdź przejście testów z exit_code 0 "
                        "(albo jeśli błędu nie da się rozwiązać — opisz dokładnie przyczynę w done).\n"
                        + PROTOCOL_REMINDER
                    )
                    continue

                if metrics is not None:
                    metrics.tools_used["done"] = metrics.tools_used.get("done", 0) + 1
                summary = str(args.get("summary") or raw_reply) + auto_verify_note
                if on_done is not None:
                    on_done(summary)
                echo(f"\n[{agent_lbl} DONE] ZADANIE ZAKOŃCZONE:")
                echo(summary)
                logger.log("DONE", summary)
                return _finish("done")

            # --- 3. Detekcja zapętleń i wykonanie narzędzia w sandboxie ---
            action_sig = f"{tool}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
            st_ev = stuck.before_dispatch(action_sig, tool)
            if st_ev.level == "pause":
                hint = _pause_for_hint(input_func, echo, st_ev.reason)
                if hint is None:
                    logger.log("ABORT", f"pętla: {st_ev.reason}")
                    return _finish("aborted")
                stuck.reset()
                next_prompt = f"PODPOWIEDŹ OD UŻYTKOWNIKA (wyjdź z pętli):\n{hint}\n\n{PROTOCOL_REMINDER}"
                continue
            if st_ev.level == "nudge":
                note = f"{note}\n{st_ev.hint_for_model}".strip()

            result = sandbox.dispatch(tool, args)
            if metrics is not None:
                metrics.record_tool(tool, result)

            if tool in {"write_file", "replace_in_file", "multi_replace_in_file", "replace_lines", "delete_file"} and result.get("ok"):
                dirty = True
                verify_nudged = False
                ctx_mon.note_file_touched(str(result.get("path") or args.get("path") or ""))
            if tool == "run_command" and "exit_code" in result:
                dirty = False
                last_cmd_exit_code = result.get("exit_code")
                last_cmd_str = str(args.get("command") or "")
                ctx_mon.record_command(last_cmd_str, last_cmd_exit_code, result.get("error_locations"))

            result = _maybe_dedupe_read(tool, args, result, sandbox, ctx_mon, step)

            err_ev = stuck.after_result(result)
            if err_ev.level == "pause":
                hint = _pause_for_hint(input_func, echo, err_ev.reason)
                if hint is None:
                    logger.log("ABORT", f"seria błędów: {err_ev.reason}")
                    return _finish("aborted")
                stuck.reset()
                next_prompt = f"PODPOWIEDŹ OD UŻYTKOWNIKA (seria błędów):\n{hint}\n\n{PROTOCOL_REMINDER}"
                continue
            if err_ev.level == "nudge":
                note = f"{note}\n{err_ev.hint_for_model}".strip()

            p_note = ctx_mon.pressure_note()
            if p_note:
                note = f"{note}\n{p_note}".strip()

            logger.log(f"STEP {step} TOOL {tool}", json.dumps(result, ensure_ascii=False, indent=1))
            max_payload = getattr(getattr(driver, "cfg", None), "max_payload_chars", MAX_PAYLOAD_CHARS)
            next_prompt = format_tool_result(tool, result, note, max_payload_chars=max_payload)

        except KeyboardInterrupt:
            hint = _pause_for_hint(input_func, echo, "Przerwano (Ctrl+C).")
            if hint is None:
                echo("[STOP] Zadanie przerwane przez użytkownika.")
                logger.log("ABORT", "Ctrl+C")
                return _finish("aborted")
            stuck.reset()
            next_prompt = (
                "PODPOWIEDŹ OD UŻYTKOWNIKA (poprzedni krok został przerwany i mógł nie zostać wykonany):\n"
                f"{hint}\n\n{PROTOCOL_REMINDER}"
            )
