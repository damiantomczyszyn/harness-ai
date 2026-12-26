"""Zarządzanie limitem payloadu, przycinaniem wyjścia i opóźnieniami między turami."""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any, Callable

DEFAULT_MAX_OUTPUT_CHARS = 8000
DEFAULT_MAX_PAYLOAD_CHARS = 16000

_TRANSIENT_CHAT_ERROR_RX: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bserver\s+is\s+busy\b"), "server is busy"),
    (re.compile(r"(?i)\bplease\s+try\s+again\s+later\b"), "try again later"),
    (re.compile(r"(?i)\b(?:rate\s*limit|too\s+many\s+requests|http\s*429)\b"), "rate limit / 429"),
    (re.compile(r"(?i)\b(?:502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout)\b"), "gateway/service error"),
    (re.compile(r"(?i)\b(?:something\s+went\s+wrong|network\s+error|failed\s+to\s+fetch)\b"), "transient chat UI error"),
    (re.compile(r"(?i)\b(?:przekroczono\s+limit|spróbuj\s+ponownie\s+później|serwer\s+jest\s+przeciążony)\b"), "limit/przeciążenie serwera"),
]


def detect_transient_chat_error(raw_text: str, code_blocks: list[str]) -> str | None:
    """Wykrywa krótką odpowiedź błędu web-chatu (np. DeepSeek 'The server is busy'), bez bloków kodu."""
    if code_blocks:
        return None
    text = (raw_text or "").strip()
    if not text or len(text) > 400 or "{" in text:
        return None
    for rx, label in _TRANSIENT_CHAT_ERROR_RX:
        if rx.search(text):
            return label
    return None


def estimate_tokens(text: str | None) -> int:
    """Przybliżona liczba tokenów (~4 znaki/token, bez zewnętrznych tokenizerów)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def truncate_output(text: str | None, limit: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """Przycina długie logi, zachowując początek i KONIEC (stack trace / podsumowanie testów)."""
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    if limit < 60:
        return text[:limit]
    head = int(limit * 0.35)
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n\n... [UCIĘTO {omitted} ZNAKÓW] ...\n\n{text[-tail:]}"


def make_code_fence(text: str, lang: str = "json") -> str:
    """Dobiera długość znacznika ``` tak, aby nie kolidował z treścią wewnątrz bloku."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{text}\n{ticks}"


def enforce_payload_limit(
    prompt: str,
    max_payload_chars: int,
    preserve_tail: str = "",
) -> tuple[str, bool]:
    """Twardy bezpiecznik rozmiaru payloadu wysyłanego do web-chatu.

    Gdy prompt przekracza max_payload_chars (> 0), przycina jego środek, zachowując
    początek, końcówkę (np. stack trace) oraz opcjonalny ogon protokołu `preserve_tail`.
    """
    if max_payload_chars <= 0 or len(prompt) <= max_payload_chars:
        return prompt, False

    marker_budget = 64
    if preserve_tail and prompt.endswith(preserve_tail):
        tail_block = "\n" + preserve_tail
        body_limit = max_payload_chars - len(tail_block) - marker_budget
        if body_limit >= 120:
            body = prompt[: len(prompt) - len(preserve_tail)].rstrip("\n")
            trimmed_body = truncate_output(body, body_limit)
            candidate = f"{trimmed_body}{tail_block}"
            if len(candidate) <= max_payload_chars:
                return candidate, True

    inner_limit = max(60, max_payload_chars - marker_budget)
    trimmed = truncate_output(prompt, inner_limit)
    if len(trimmed) > max_payload_chars:
        trimmed = trimmed[:max_payload_chars]
    return trimmed, True


def fit_tool_result_payload(
    tool: str,
    result: dict[str, Any],
    hint: str,
    protocol_reminder: str,
    max_payload_chars: int = DEFAULT_MAX_PAYLOAD_CHARS,
    note: str = "",
) -> tuple[str, bool]:
    """Formatuje wynik narzędzia i dopasowuje jego rozmiar do limitu `max_payload_chars`."""

    def render(payload_dict: dict[str, Any]) -> str:
        result_json = json.dumps(payload_dict, ensure_ascii=False, indent=1)
        parts = [f"WYNIK NARZĘDZIA `{tool}`:", make_code_fence(result_json), hint]
        if note:
            parts.append(note)
        parts.append(protocol_reminder)
        return "\n".join(parts)

    rendered = render(result)
    if max_payload_chars <= 0 or len(rendered) <= max_payload_chars:
        return rendered, False

    shrunk = dict(result)
    shrunk["payload_trimmed"] = True

    # 1. Przytnij długie listy (files / matches)
    for list_key in ("files", "matches"):
        val = shrunk.get(list_key)
        if isinstance(val, list) and len(val) > 30:
            keep = max(10, min(len(val) // 2, 100))
            shrunk[list_key] = val[:keep] + [f"... [przycięto {len(val) - keep} pozycji dla limitu payloadu]"]

    rendered = render(shrunk)
    if len(rendered) <= max_payload_chars:
        return rendered, True

    # 2. Proporcjonalnie przytnij duże pola tekstowe (zachowując początek i stack trace na końcu)
    str_keys = [k for k in ("stdout", "stderr", "content", "diff", "error") if isinstance(shrunk.get(k), str) and shrunk[k]]
    if str_keys:
        shell_copy = {k: ("" if k in str_keys else v) for k, v in shrunk.items()}
        overhead = len(render(shell_copy)) + 160 * len(str_keys)
        # Rezerwa na escapowanie JSON (\n, \", \\)
        available = max(200, int((max_payload_chars - overhead) * 0.78))
        total_len = sum(len(shrunk[k]) for k in str_keys)
        if total_len > 0:
            for k in str_keys:
                share = max(80, int(available * (len(shrunk[k]) / total_len)))
                shrunk[k] = truncate_output(shrunk[k], share)
        rendered = render(shrunk)
        if len(rendered) <= max_payload_chars:
            return rendered, True

    # 3. Ostateczny twardy limit zachowujący przypomnienie protokołu na końcu
    return enforce_payload_limit(rendered, max_payload_chars, preserve_tail=protocol_reminder)


class TurnPacer:
    """Kontroluje minimalne opóźnienie + losowy jitter między kolejnymi zapytaniami do czatu."""

    def __init__(
        self,
        min_delay_seconds: float = 0.0,
        jitter_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.min_delay_seconds = max(0.0, float(min_delay_seconds))
        self.jitter_seconds = max(0.0, float(jitter_seconds))
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self.last_turn_at: float | None = None
        self.total_wait_seconds: float = 0.0
        self.waits: int = 0

    def update(self, min_delay_seconds: float | None = None, jitter_seconds: float | None = None) -> None:
        if min_delay_seconds is not None:
            self.min_delay_seconds = max(0.0, float(min_delay_seconds))
        if jitter_seconds is not None:
            self.jitter_seconds = max(0.0, float(jitter_seconds))

    def wait_before_turn(self) -> float:
        """Czeka, jeśli od poprzedniego wysłania minęło mniej niż min_delay + jitter."""
        if self.last_turn_at is None:
            return 0.0
        if self.min_delay_seconds <= 0 and self.jitter_seconds <= 0:
            return 0.0
        target = self.min_delay_seconds + (self._rng() * self.jitter_seconds if self.jitter_seconds > 0 else 0.0)
        elapsed = self._clock() - self.last_turn_at
        remaining = target - elapsed
        if remaining <= 0:
            return 0.0
        self._sleep(remaining)
        self.total_wait_seconds += remaining
        self.waits += 1
        return remaining

    def mark_turn_sent(self) -> None:
        self.last_turn_at = self._clock()
