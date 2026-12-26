"""Transport Playwright / CDP — rozmowa z web-chatem w otwartej przeglądarce.

Odpowiedzialność modułu:
- Połączenie z otwartym Edge/Chrome przez `connect_over_cdp` (bez zamykania okna ani sesji).
- Inteligentny dobór karty (`exact` -> `prefix` -> `host`, `--tab`, `--pick-tabs`, `--tab-mode`).
- Wpisywanie promptu (`textarea` / `contenteditable` + fallback `DataTransfer` paste dla ProseMirror)
  i wysyłanie (`Enter` / `Control+Enter` / przycisk z zapamiętywaniem działającej metody).
- Znakowanie DOM (`data-harness-seen`) odporne na virtual scroll oraz atomowy odczyt
  bloków kodu przez `text_content()` (z pominięciem bloków thinking i przebiciem Shadow DOM).
- Diagnostyka DOM (`inspect_dom` dla `--check`, `run_probe` dla `--probe`) i formatowanie raportów.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from harness.config import DEFAULT_CDP_URL, DEFAULT_PROBE_FILE, SEEN_ATTR, WebChatConfig
from harness.context_guard import validate_target_url
from harness.payload import TurnPacer, enforce_payload_limit, estimate_tokens
from harness.protocol import PROTOCOL_REMINDER

# ==============================================================================
# 1. POMOCNIKI SELEKTORÓW CSS I DOBORU KART CDP
# ==============================================================================

_ATOMIC_READ_MESSAGE_JS = """(root, opts) => {
    const thinkSel = (opts && opts.thinkSel) || "";
    const codeSel = (opts && opts.codeSel) || "pre";
    const inThink = (el) => {
        if (!thinkSel) return false;
        try {
            const m = el.closest(thinkSel);
            return !!(m && root.contains(m) && m !== root);
        } catch (e) { return false; }
    };
    const queryAllDeep = (node, sel) => {
        const found = [];
        const walk = (n) => {
            if (!n || !n.querySelectorAll) return;
            try {
                for (const el of n.querySelectorAll(sel)) found.push(el);
            } catch (e) {}
            const kids = n.querySelectorAll("*");
            for (const k of kids) {
                if (k.shadowRoot) walk(k.shadowRoot);
            }
        };
        walk(node);
        return found;
    };
    const blocks = [];
    for (const el of queryAllDeep(root, codeSel)) {
        if (inThink(el)) continue;
        if (el.classList && el.classList.contains("cm-content")) {
            const lines = Array.from(el.querySelectorAll(".cm-line"));
            if (lines.length) {
                blocks.push(lines.map(ln => ln.textContent || "").join("\\n"));
                continue;
            }
        }
        const directCode = el.querySelector ? el.querySelector(":scope > code") : null;
        blocks.push((directCode ? directCode.textContent : el.textContent) || "");
    }
    let hasThink = false;
    try { hasThink = !!root.querySelector(thinkSel); } catch (e) {}
    let text = "";
    if (hasThink) {
        const clone = root.cloneNode(true);
        try { clone.querySelectorAll(thinkSel).forEach(n => n.remove()); } catch (e) {}
        text = clone.textContent || "";
    } else {
        text = root.innerText || root.textContent || "";
    }
    return { text, blocks };
}"""


def _norm_url(url: str) -> str:
    s = urlsplit(url or "")
    return f"{s.scheme}://{s.netloc.lower()}{s.path.rstrip('/')}"


def split_selector_list(selector: str) -> list[str]:
    """Dzieli listę selektorów CSS po przecinkach najwyższego poziomu (poza (), [] i cudzysłowami)."""
    parts: list[str] = []
    buf: list[str] = []
    paren = 0
    bracket = 0
    quote = ""
    escape = False
    for ch in selector or "":
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\":
            buf.append(ch)
            escape = True
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
        elif ch == "(":
            paren += 1
            buf.append(ch)
        elif ch == ")":
            paren = max(0, paren - 1)
            buf.append(ch)
        elif ch == "[":
            bracket += 1
            buf.append(ch)
        elif ch == "]":
            bracket = max(0, bracket - 1)
            buf.append(ch)
        elif ch == "," and paren == 0 and bracket == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def append_not_seen(selector: str, attr: str = SEEN_ATTR) -> str:
    """Dopisuje :not([data-harness-seen='1']) do każdej gałęzi selektora rozdzielonego przecinkami."""
    suffix = f":not([{attr}='1'])"
    parts = split_selector_list(selector)
    if not parts:
        return f"{selector}{suffix}"
    return ", ".join(f"{part}{suffix}" for part in parts)


def select_page(
    pages: list[Any],
    url: str,
    exclude_pages: Iterable[Any] | None = None,
) -> tuple[Any | None, str | None]:
    """Dobiera kartę: najpierw dokładny URL, potem ten sam prefiks ścieżki na hoście, potem ten sam host."""
    parts = urlsplit(url or "")
    host = parts.netloc.lower()
    if not host:
        return None, None
    excluded_ids = {id(p) for p in (exclude_pages or ())}
    candidates = [p for p in pages if id(p) not in excluded_ids]
    target = _norm_url(url)
    for page in candidates:
        if _norm_url(getattr(page, "url", "")) == target:
            return page, "exact"
    target_path = (parts.path or "").rstrip("/")
    if target_path:
        for page in candidates:
            p_parts = urlsplit(getattr(page, "url", ""))
            if p_parts.netloc.lower() != host:
                continue
            p_path = (p_parts.path or "").rstrip("/")
            if p_path == target_path or p_path.startswith(target_path + "/"):
                return page, "prefix"
    for page in candidates:
        if urlsplit(getattr(page, "url", "")).netloc.lower() == host:
            return page, "host"
    return None, None


def _safe_bool(fn: Callable[[], Any]) -> bool:
    try:
        return bool(fn())
    except Exception:
        return False


# ==============================================================================
# 2. STEROWNIK WEB-CHATU (Playwright CDP)
# ==============================================================================


class WebChatDriver:
    """Obsługuje jedną kartę web-chatu AI połączoną przez Chrome DevTools Protocol (CDP)."""

    def __init__(
        self,
        cfg: WebChatConfig,
        cdp_url: str = DEFAULT_CDP_URL,
        strict_url: bool = False,
        force_new: bool = False,
        shared_browser: Any = None,
        shared_pw: Any = None,
        exclude_pages: Iterable[Any] | None = None,
        tab_index: int | None = None,
        tab_mode: str = "auto",
        role_label: str = "",
        input_func: Callable[[str], str] | None = None,
        playwright_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        echo: Callable[..., None] = print,
    ) -> None:
        self.cfg = cfg
        self.cdp_url = cdp_url
        self.strict_url = strict_url      # True = URL to konkretny wątek, nie przejmuj innej karty hosta
        self.force_new = force_new or (tab_mode == "new")
        self._shared_browser = shared_browser
        self._shared_pw = shared_pw
        self._exclude_pages: list[Any] = list(exclude_pages or ())
        self.tab_index = tab_index        # 1-based indeks konkretnej otwartej karty (opcjonalnie)
        self.tab_mode = tab_mode or "auto"  # auto | new | pick | existing
        self.role_label = role_label
        self._input_func = input_func
        self._playwright_factory = playwright_factory
        self._sleep = sleep
        self._clock = clock
        self.echo = echo
        self._pw: Any = None
        self._browser: Any = None
        self.page: Any = None
        self.pacer = TurnPacer(
            min_delay_seconds=cfg.min_turn_delay_seconds,
            jitter_seconds=cfg.turn_delay_jitter_seconds,
            clock=clock,
            sleep=sleep,
        )
        self.last_delay_waited: float = 0.0
        self.last_retries: int = 0
        self.last_payload_trimmed: bool = False
        self.last_prompt_chars: int = 0
        self._preferred_submit: str | None = None
        self._tab_kind: str = ""

    # --- połączenie i wybór karty --------------------------------------------

    def _connect_cdp_browser(self) -> None:
        if self._shared_browser is not None:
            self._browser = self._shared_browser
            return
        if self._shared_pw is not None:
            self._pw = self._shared_pw
            try:
                self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
            except Exception as exc:
                self._browser = None
                raise RuntimeError(
                    f"Nie można połączyć się z drugim oknem przeglądarki CDP ({self.cdp_url}): {exc}\n"
                    "Uruchom drugie okno Edge/Chrome z tym portem albo użyj --launch-browser."
                ) from exc
            return
        factory = self._playwright_factory
        if factory is None:
            from playwright.sync_api import sync_playwright  # import leniwy: testy nie wymagają przeglądarki
            factory = sync_playwright
        self._pw = factory().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
        except Exception as exc:
            self._pw.stop()
            self._pw = None
            raise RuntimeError(
                f"Nie można połączyć się z przeglądarką przez CDP ({self.cdp_url}): {exc}\n"
                "Uruchom Edge/Chrome z --remote-debugging-port=9222 i osobnym --user-data-dir (patrz README.md)."
            ) from exc

    def _pick_page_interactively(self, pages: list[Any], excluded_ids: set[int]) -> tuple[Any | None, str | None]:
        """Interaktywny wybór karty z otwartego okna przeglądarki (--pick-tabs / --tab-mode pick)."""
        inp = self._input_func or input
        who = self.role_label or self.cfg.name
        self.echo(f"\n[KARTY CDP {self.cdp_url}] Otwarte karty ({len(pages)}):")
        for idx, p in enumerate(pages, 1):
            url = str(getattr(p, "url", "") or "")
            try:
                title = str(p.title() or "").strip()
            except Exception:
                title = ""
            busy = " [ZAJĘTA PRZEZ INNY CZAT]" if id(p) in excluded_ids else ""
            t_str = f" ({title[:45]})" if title else ""
            self.echo(f"  {idx}. {url}{t_str}{busy}")
        self.echo(f"  N. [Otwórz NOWĄ kartę -> {self.cfg.url or '(brak URL)'}]")
        while True:
            try:
                raw = inp(f"Wybierz kartę dla {who} [1-{len(pages)} / N=nowa / Enter=auto]: ").strip()
            except EOFError:
                return None, None
            if not raw:
                return None, None
            if raw.lower() in {"n", "new", "nowa"}:
                return None, "force_new"
            if raw.isdigit():
                num = int(raw)
                if 1 <= num <= len(pages):
                    chosen = pages[num - 1]
                    if id(chosen) in excluded_ids:
                        self.echo(f"  [WARN] Karta #{num} jest już przypisana do drugiego czatu — wybierz inną albo 'N'.")
                        continue
                    return chosen, f"tab#{num}"
            self.echo(f"  [WARN] Podaj numer 1..{len(pages)}, 'N' (nowa karta) albo Enter (auto).")

    def _open_new_tab(self) -> Any:
        if not self.cfg.url:
            self.close()
            raise RuntimeError("Nie znaleziono otwartej karty http(s) ani adresu --url.")
        ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
        page = ctx.new_page()
        try:
            page.goto(self.cfg.url, wait_until="domcontentloaded")
        except Exception as exc:
            try:
                page.close()
            except Exception:
                pass
            self.close()
            raise RuntimeError(
                f"Nie można otworzyć strony {self.cfg.url}: {exc}\n"
                "Sprawdź adres URL, czy serwer docelowy działa oraz połączenie sieciowe."
            ) from exc
        return page

    def start(self, wait_for_user: bool = True, allow_any_tab: bool = False) -> None:
        if self.cfg.url:
            url_err = validate_target_url(self.cfg.url)
            if url_err:
                raise RuntimeError(url_err)
        self._connect_cdp_browser()

        pages = [p for ctx in self._browser.contexts for p in ctx.pages]
        excluded_ids = {id(p) for p in self._exclude_pages}
        page: Any = None
        kind: str | None = None
        want_force_new = self.force_new

        if self.tab_index is not None:
            idx = int(self.tab_index)
            if idx < 1 or idx > len(pages):
                self.close()
                raise RuntimeError(
                    f"Nie ma karty nr {idx} w oknie CDP {self.cdp_url} (otwartych kart: {len(pages)}). "
                    "Sprawdź numery przez `--list-tabs` / `.\\harness.ps1 tabs`."
                )
            chosen = pages[idx - 1]
            if id(chosen) in excluded_ids:
                self.close()
                raise RuntimeError(f"Karta nr {idx} jest już używana przez pierwszy czat — wybierz inny numer karty.")
            page, kind = chosen, f"tab#{idx}"
        elif self.tab_mode == "pick" and pages:
            picked_page, picked_kind = self._pick_page_interactively(pages, excluded_ids)
            if picked_kind == "force_new":
                want_force_new = True
            elif picked_page is not None:
                page, kind = picked_page, picked_kind

        if page is None:
            page, kind = (None, None) if want_force_new else select_page(pages, self.cfg.url, exclude_pages=self._exclude_pages)
        # allow_any_tab (np. --probe bez --url) bierze aktywną kartę TYLKO, gdy nie podano konkretnego URL-a
        if page is None and allow_any_tab and not self.cfg.url:
            http_pages = [
                p for p in pages
                if id(p) not in excluded_ids and urlsplit(getattr(p, "url", "")).scheme in {"http", "https"}
            ]
            if http_pages:
                page, kind = http_pages[-1], "active"
        if page is not None and kind == "host" and not self.strict_url and not allow_any_tab:
            target_path = (urlsplit(self.cfg.url or "").path or "").rstrip("/")
            if target_path and self.cfg.input_selector and not self.cfg.frame_selector:
                try:
                    if int(page.locator(self.cfg.input_selector).count()) == 0:
                        page, kind = None, None
                except Exception:
                    pass
        if page is None or (kind == "host" and self.strict_url):
            if self.tab_mode == "existing":
                self.close()
                raise RuntimeError(
                    f"Tryb --tab-mode existing: nie znaleziono pasującej otwartej karty dla '{self.cfg.url}' "
                    f"w oknie {self.cdp_url}. Otwórz kartę albo użyj --pick-tabs / --tab-mode new."
                )
            page = self._open_new_tab()
            kind = "new"

        self.page = page
        self._tab_kind = kind or ""
        try:
            self.page.bring_to_front()
        except Exception:
            pass
        tag = f"CDP:{self.role_label}" if self.role_label else "CDP"
        self.echo(f"[{tag}] Karta ({kind}): {self.current_url()}")
        # Gdy użytkownik przed chwilą sam wskazał istniejącą kartę w --pick-tabs, nie pytamy drugi raz o ENTER
        if wait_for_user and not (self.tab_mode == "pick" and kind != "new"):
            who = f" ({self.role_label})" if self.role_label else ""
            inp_fn = self._input_func or input
            inp_fn(f"\n>>> Upewnij się, że właściwy wątek czatu{who} jest otwarty i zalogowany, potem naciśnij ENTER...")

    def list_open_tabs(self) -> list[str]:
        if self._browser is None:
            return []
        out: list[str] = []
        for ctx in self._browser.contexts:
            for p in ctx.pages:
                try:
                    out.append(str(p.url))
                except Exception:
                    pass
        return out

    def close(self) -> None:
        # Odpinamy tylko Playwrighta — okno przeglądarki z sesją i wątkiem zostaje otwarte.
        # Przy shared_browser / shared_pw nie zatrzymujemy Playwrighta właściciela.
        if self._shared_browser is not None or self._shared_pw is not None:
            self._browser = None
            self._pw = None
            return
        if self._pw is not None:
            try:
                self._pw.stop()
            finally:
                self._pw = None

    def current_url(self) -> str:
        try:
            return str(self.page.url) if self.page is not None else ""
        except Exception:
            return ""

    # --- odczyt DOM i znakowanie odpowiedzi ----------------------------------

    def _root(self) -> Any:
        assert self.page is not None, "Driver nie jest uruchomiony"
        if self.cfg.frame_selector:
            return self.page.frame_locator(self.cfg.frame_selector)
        return self.page

    def _is_generating(self) -> bool:
        if not self.cfg.stop_button_selector:
            return False
        try:
            loc = self._root().locator(self.cfg.stop_button_selector)
            items = loc.all()
            if isinstance(items, list):
                return any(el.is_visible() for el in items)
            return bool(loc.first.is_visible())
        except Exception:
            return False

    def _wait_until_idle(self, timeout: float = 60.0) -> None:
        deadline = self._clock() + timeout
        while self._is_generating() and self._clock() < deadline:
            self._sleep(0.5)

    def _mark_seen(self) -> None:
        self._root().locator(self.cfg.assistant_msg_selector).evaluate_all(
            f"(els) => els.forEach(e => e.setAttribute('{SEEN_ATTR}', '1'))"
        )

    def _newest_is_unseen(self) -> bool:
        loc = self._root().locator(self.cfg.assistant_msg_selector)
        try:
            n = loc.count()
            if n == 0:
                return False
            return loc.nth(n - 1).get_attribute(SEEN_ATTR, timeout=5000) != "1"
        except Exception:
            return False

    def _unseen_locator(self) -> Any:
        return self._root().locator(append_not_seen(self.cfg.assistant_msg_selector, SEEN_ATTR))

    def _read_code_block(self, el: Any) -> str:
        """Odczytuje blok kodu przez text_content() (nigdy inner_text); wspiera też CodeMirror .cm-line."""
        if ".cm-content" in self.cfg.code_block_selector:
            try:
                lines = el.locator(".cm-line").all()
                if isinstance(lines, list) and lines:
                    return "\n".join((ln.text_content() or "") for ln in lines)
            except Exception:
                pass
        return el.text_content() or ""

    def _read_message(self, target: Any) -> tuple[str, list[str]]:
        """Tekst wiadomości + surowe bloki <pre>/.cm-content przez text_content() z pominięciem bloków thinking."""
        if self.cfg.thinking_selector:
            try:
                ev = target.evaluate(
                    _ATOMIC_READ_MESSAGE_JS,
                    {"codeSel": self.cfg.code_block_selector, "thinkSel": self.cfg.thinking_selector},
                )
                if isinstance(ev, dict) and isinstance(ev.get("text"), str) and isinstance(ev.get("blocks"), list):
                    return ev["text"], [str(b) for b in ev["blocks"]]
            except Exception:
                pass
        try:
            text = target.inner_text(timeout=5000)  # tylko proza/log; kod ZAWSZE z text_content() poniżej
        except Exception:
            try:
                text = target.text_content(timeout=5000) or ""
            except Exception:
                return "", []
        try:
            code_blocks = [self._read_code_block(pre) for pre in target.locator(self.cfg.code_block_selector).all()]
        except Exception:
            code_blocks = []
        return text or "", code_blocks

    # --- wpisywanie i wysyłanie promptu --------------------------------------

    def _find_input_box(self) -> Any:
        loc = self._root().locator(self.cfg.input_selector)
        try:
            items = loc.all()
            if isinstance(items, list) and items:
                for el in reversed(items):
                    if el.is_visible():
                        return el
        except Exception:
            pass
        return loc.last

    def _detect_input_kind(self, box: Any) -> str:
        if self.cfg.input_type in {"textarea", "contenteditable"}:
            return self.cfg.input_type
        try:
            kind = box.evaluate(
                "(el) => { const t = el.tagName.toLowerCase();"
                " if (t === 'textarea' || t === 'input') return 'textarea';"
                " return el.isContentEditable ? 'contenteditable' : 'textarea'; }"
            )
            return "contenteditable" if kind == "contenteditable" else "textarea"
        except Exception:
            return "textarea"

    def _input_text(self, box: Any, kind: str) -> str:
        try:
            if kind == "textarea":
                return box.input_value() or ""
            return box.inner_text() or ""  # tylko sprawdzenie czy pole jest puste
        except Exception:
            return ""

    def _paste_contenteditable(self, box: Any, prompt: str) -> bool:
        """Fallback dla TipTap/ProseMirror/Lexical/Slate: syntetyczny ClipboardEvent('paste') bez schowka OS."""
        try:
            ok = box.evaluate(
                """(el, text) => {
                    el.focus();
                    const dt = new DataTransfer();
                    dt.setData('text/plain', text);
                    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
                    el.dispatchEvent(ev);
                    return true;
                }""",
                prompt,
            )
            return bool(ok)
        except Exception:
            return False

    def _fill_input(self, box: Any, prompt: str, kind: str) -> None:
        if kind == "textarea":
            box.fill(prompt)
        else:
            box.click()
            kb = self.page.keyboard
            kb.press("Control+A")
            kb.press("Backspace")
            kb.insert_text(prompt)
        if self.cfg.typing_delay_ms > 0:
            self._sleep(self.cfg.typing_delay_ms / 1000.0)
        self._sleep(0.3)
        if not self._input_text(box, kind).strip():
            if kind == "contenteditable":
                self._paste_contenteditable(box, prompt)
                self._sleep(0.25)
            if not self._input_text(box, kind).strip():
                box.fill(prompt)
                self._sleep(0.3)
            if not self._input_text(box, kind).strip():
                raise RuntimeError("Nie udało się wpisać promptu do pola tekstowego (sprawdź input_selector).")

    def _wait_cleared(self, box: Any, kind: str, timeout: float = 2.5) -> bool:
        deadline = self._clock() + timeout
        while True:
            if not self._input_text(box, kind).strip() or self._is_generating():
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(0.2)

    def _click_send_button(self) -> None:
        loc = self._root().locator(self.cfg.send_button_selector)
        try:
            items = loc.all()
            if isinstance(items, list):
                for el in reversed(items):
                    if el.is_visible() and el.is_enabled():
                        el.click(timeout=5000)
                        return
                raise RuntimeError("Przycisk wysyłania nie jest widoczny lub aktywny.")
        except RuntimeError:
            raise
        except Exception:
            pass
        loc.last.click()

    def _submit(self, box: Any, kind: str) -> str:
        """Enter -> Control+Enter -> przycisk wysyłania (zapamiętuje działającą metodę)."""
        attempts: list[tuple[str, Callable[[], None]]] = [
            ("Enter", lambda: box.press("Enter")),
            ("Control+Enter", lambda: box.press("Control+Enter")),
        ]
        if self.cfg.send_button_selector:
            attempts.append(("przycisk", self._click_send_button))
        if self._preferred_submit:
            attempts.sort(key=lambda item: 0 if item[0] == self._preferred_submit else 1)
        for name, action in attempts:
            try:
                action()
            except Exception:
                continue
            if self._wait_cleared(box, kind):
                self._preferred_submit = name
                return name
        raise RuntimeError(
            "Nie udało się wysłać promptu (pole się nie wyczyściło). "
            "Sprawdź send_button_selector / input_selector w profilu."
        )

    def _send_once(self, prompt: str) -> tuple[str, list[str]]:
        self._wait_until_idle()
        self._mark_seen()

        box = self._find_input_box()
        box.wait_for(state="visible", timeout=15000)
        box.click()
        kind = self._detect_input_kind(box)
        self._fill_input(box, prompt, kind)
        how = self._submit(box, kind)
        self.pacer.mark_turn_sent()
        est_tok = estimate_tokens(prompt)
        self.echo(f"[INFO] Wysłano prompt ({len(prompt)} zn., ~{est_tok} tok., {how}), czekam na nową odpowiedź...")
        return self._wait_for_reply()

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        assert self.page is not None, "Driver nie jest uruchomiony"
        prompt, trimmed = enforce_payload_limit(prompt, self.cfg.max_payload_chars, preserve_tail=PROTOCOL_REMINDER)
        self.last_payload_trimmed = trimmed
        self.last_prompt_chars = len(prompt)
        if trimmed:
            self.echo(f"[WARN] Prompt przycięty do limitu max_payload_chars={self.cfg.max_payload_chars}.")

        self.pacer.update(self.cfg.min_turn_delay_seconds, self.cfg.turn_delay_jitter_seconds)
        waited = self.pacer.wait_before_turn()
        self.last_delay_waited = waited
        if waited > 0:
            self.echo(
                f"[DELAY] Odczekano {waited:.1f}s (min_delay={self.cfg.min_turn_delay_seconds}s, "
                f"jitter={self.cfg.turn_delay_jitter_seconds}s)."
            )

        max_attempts = max(1, int(self.cfg.transport_retries) + 1)
        self.last_retries = 0
        for attempt in range(max_attempts):
            try:
                return self._send_once(prompt)
            except (TimeoutError, RuntimeError) as exc:
                if attempt + 1 >= max_attempts:
                    raise
                self.last_retries += 1
                backoff = self.cfg.retry_backoff_seconds * (2 ** attempt)
                self.echo(f"[RETRY {attempt + 1}/{max_attempts - 1}] Błąd transportu: {exc}. Ponawiam za {backoff:.1f}s...")
                if backoff > 0:
                    self._sleep(backoff)
        raise RuntimeError("Nieoczekiwane zakończenie pętli wysyłania.")

    def _wait_for_reply(self) -> tuple[str, list[str]]:
        cfg = self.cfg
        unseen = self._unseen_locator()
        deadline = self._clock() + cfg.response_timeout
        poll = max(0.05, float(cfg.poll_interval_seconds))
        logged_thinking = False

        # 1. Czekaj, aż NAJNOWSZA wiadomość asystenta będzie nieoznaczona i niepusta
        while True:
            if not logged_thinking and self._is_generating():
                self.echo("[INFO] Model generuje / myśli (widoczny przycisk Stop)...")
                logged_thinking = True
            if self._newest_is_unseen():
                text, blocks = self._read_message(unseen.last)
                if text.strip() or any(b.strip() for b in blocks):
                    self.echo("[INFO] Wykryto nową odpowiedź, czekam na koniec generowania...")
                    break
            if self._clock() >= deadline:
                raise TimeoutError("Model nie utworzył nowej odpowiedzi (sprawdź okno przeglądarki / selektory).")
            self._sleep(min(poll, 0.3))

        # 2. Czekaj na koniec: priorytet przycisk Stop, potem stabilność treści
        last_snapshot: tuple[str, tuple[str, ...]] | None = None
        stable_since = self._clock()
        saw_stop = logged_thinking
        while self._clock() < deadline:
            generating = self._is_generating()
            saw_stop = saw_stop or generating
            if unseen.count() == 0:
                stable_since = self._clock()
                self._sleep(poll)
                continue
            text, blocks = self._read_message(unseen.last)
            snapshot = (text, tuple(blocks))
            needed = min(1.0, cfg.stability_seconds) if saw_stop else cfg.stability_seconds
            if generating or snapshot != last_snapshot or not (text.strip() or blocks):
                last_snapshot = snapshot
                stable_since = self._clock()
            elif self._clock() - stable_since >= needed:
                return text, blocks
            self._sleep(poll)

        self.echo("[WARN] Przekroczono response_timeout — zwracam bieżący stan odpowiedzi.")
        return self._read_message(unseen.last)

    # --- diagnostyka DOM (--check / --probe) ---------------------------------

    def inspect_dom(self) -> dict[str, Any]:
        """Sprawdza selektory profilu w żywym DOM bez wysyłania wiadomości."""
        assert self.page is not None, "Driver nie jest uruchomiony"
        errors: list[str] = []
        warnings: list[str] = []

        try:
            title = str(self.page.title())
        except Exception:
            title = ""

        frame_ok = True
        if self.cfg.frame_selector:
            try:
                fcount = self.page.locator(self.cfg.frame_selector).count()
                frame_ok = fcount > 0
                if not frame_ok:
                    errors.append(f"frame_selector '{self.cfg.frame_selector}' nie znalazł żadnego <iframe>")
            except Exception as exc:
                frame_ok = False
                errors.append(f"Błąd frame_selector: {exc}")

        root = self._root()
        if self._tab_kind == "new" and self.cfg.input_selector:
            try:
                root.locator(self.cfg.input_selector).first.wait_for(state="visible", timeout=5000)
            except Exception:
                pass

        def probe_loc(sel: str) -> dict[str, Any]:
            if not sel:
                return {"selector": "", "count": 0, "visible": 0, "enabled": 0}
            try:
                items = root.locator(sel).all()
                if not isinstance(items, list):
                    cnt = int(root.locator(sel).count())
                    return {"selector": sel, "count": cnt, "visible": cnt, "enabled": cnt}
                vis = [el for el in items if _safe_bool(el.is_visible)]
                ena = [el for el in vis if _safe_bool(el.is_enabled)]
                return {"selector": sel, "count": len(items), "visible": len(vis), "enabled": len(ena)}
            except Exception as exc:
                errors.append(f"Błąd selektora '{sel}': {exc}")
                return {"selector": sel, "count": 0, "visible": 0, "enabled": 0, "error": str(exc)}

        inp = probe_loc(self.cfg.input_selector)
        detected_type = self.cfg.input_type
        if inp["visible"] > 0:
            detected_type = self._detect_input_kind(self._find_input_box())
        else:
            errors.append(
                f"input_selector '{self.cfg.input_selector}' nie znalazł widocznego pola wejściowego "
                "(czy jesteś zalogowany i otworzyłeś wątek czatu?)"
            )
        inp["detected_type"] = detected_type
        inp["configured_type"] = self.cfg.input_type

        msg = probe_loc(self.cfg.assistant_msg_selector)
        with_pre = 0
        if self.cfg.assistant_msg_selector and msg["count"] > 0:
            try:
                msg_items = root.locator(self.cfg.assistant_msg_selector).all()
                if isinstance(msg_items, list):
                    for m in msg_items:
                        if m.locator(self.cfg.code_block_selector).count() > 0:
                            with_pre += 1
            except Exception:
                pass
        elif not self.cfg.assistant_msg_selector:
            errors.append("assistant_msg_selector jest pusty — użyj --probe lub devtools_probe.js")
        else:
            warnings.append(
                f"assistant_msg_selector '{self.cfg.assistant_msg_selector}' ma 0 dopasowań "
                "(normalne w nowym, pustym wątku; jeśli w wątku są odpowiedzi AI — popraw selektor)"
            )
        msg["with_code_blocks"] = with_pre

        send = probe_loc(self.cfg.send_button_selector)
        if self.cfg.send_button_selector and send["count"] == 0:
            warnings.append(
                f"send_button_selector '{self.cfg.send_button_selector}' nie znalazł przycisku "
                "(czasem pojawia się dopiero po wpisaniu tekstu; działa też Enter / Ctrl+Enter)"
            )

        stop = probe_loc(self.cfg.stop_button_selector)
        if not self.cfg.stop_button_selector:
            warnings.append(
                "Brak stop_button_selector — koniec odpowiedzi opiera się wyłącznie na stability_seconds "
                f"({self.cfg.stability_seconds}s). Dla modeli 'thinking' warto go ustawić."
            )

        code = probe_loc(self.cfg.code_block_selector)

        return {
            "cdp_url": self.cdp_url,
            "page_url": self.current_url(),
            "page_title": title,
            "open_tabs": self.list_open_tabs(),
            "frame_selector": self.cfg.frame_selector,
            "frame_ok": frame_ok,
            "input": inp,
            "messages": msg,
            "send_button": send,
            "stop_button": stop,
            "code_blocks": code,
            "ok": not errors,
            "warnings": warnings,
            "errors": errors,
        }

    def run_probe(self, probe_path: Path = DEFAULT_PROBE_FILE) -> dict[str, Any]:
        """Uruchamia devtools_probe.js na aktywnej stronie przez CDP i zwraca raport DOM."""
        assert self.page is not None, "Driver nie jest uruchomiony"
        if self._tab_kind == "new":
            try:
                self.page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:
                pass
        script = Path(probe_path).read_text(encoding="utf-8")
        suggested = self.page.evaluate(script)
        full = self.page.evaluate("() => window.__harnessProbeResult || null")
        if isinstance(full, dict):
            return full
        return {"suggested": suggested if isinstance(suggested, dict) else {}}


# ==============================================================================
# 3. FORMATOWANIE RAPORTÓW DIAGNOSTYCZNYCH (--check / --probe)
# ==============================================================================


def format_dom_check(cfg: WebChatConfig, report: dict[str, Any]) -> str:
    """Czytelny raport diagnostyczny dla flagi --check."""
    lines = [
        f"[CHECK] Profil: {cfg.name}",
        f"  CDP:       {report.get('cdp_url')}",
        f"  Karta:     {report.get('page_url')} ({report.get('page_title') or 'bez tytułu'})",
    ]
    tabs = report.get("open_tabs") or []
    if tabs:
        lines.append(f"  Otwarte karty ({len(tabs)}):")
        for idx, url in enumerate(tabs, 1):
            lines.append(f"    {idx}. {url}")
    if cfg.frame_selector:
        lines.append(f"  Iframe:    {cfg.frame_selector} -> {'OK' if report.get('frame_ok') else 'BRAK'}")
    inp = report["input"]
    msg = report["messages"]
    send = report["send_button"]
    stop = report["stop_button"]
    code = report["code_blocks"]
    lines.append(
        f"  Input:     {inp['selector']} -> count={inp['count']} visible={inp['visible']} "
        f"(typ: {inp['detected_type']}, konfiguracja: {inp['configured_type']})"
    )
    lines.append(
        f"  Wiadomości:{msg['selector'] or ' (brak)'} -> count={msg['count']} visible={msg['visible']} "
        f"(z blokami kodu: {msg.get('with_code_blocks', 0)})"
    )
    lines.append(
        f"  Send btn:  {send['selector'] or '(Enter / Ctrl+Enter)'} -> "
        f"count={send['count']} visible={send['visible']} enabled={send['enabled']}"
    )
    lines.append(
        f"  Stop btn:  {stop['selector'] or '(brak — tylko stability_seconds)'} -> "
        f"count={stop['count']} visible={stop['visible']}"
    )
    lines.append(f"  Bloki kodu:{code['selector']} -> count={code['count']}")
    for w in report.get("warnings") or []:
        lines.append(f"  [WARN] {w}")
    for e in report.get("errors") or []:
        lines.append(f"  [FAIL] {e}")
    lines.append(f"  WYNIK:     {'OK — gotowe do uruchomienia' if report.get('ok') else 'BŁĄD — popraw selektory lub otwórz wątek'}")
    return "\n".join(lines)


def format_probe_summary(profile_name: str, page_url: str, report: dict[str, Any]) -> str:
    """Formatuje wynik --probe jako gotowy fragment profiles.json + podsumowanie."""
    suggested = dict(report.get("suggested") or {})
    notes = suggested.pop("_notes", [])
    snippet_body = {
        "url": page_url,
        "input_selector": suggested.get("input_selector") or "textarea",
        "send_button_selector": suggested.get("send_button_selector") or "",
        "assistant_msg_selector": suggested.get("assistant_msg_selector") or "",
        "stop_button_selector": suggested.get("stop_button_selector") or "",
        "code_block_selector": suggested.get("code_block_selector") or "pre",
        "thinking_selector": suggested.get("thinking_selector") or "",
        "frame_selector": suggested.get("frame_selector") or "",
        "input_type": suggested.get("input_type") or "auto",
        "stability_seconds": 3.5,
        "response_timeout": 600,
        "max_output_chars": 6000,
        "prompt_style": "compact",
    }
    main = report.get("main") or {}
    engine = report.get("detectedEngine") or suggested.get("engine") or "generic"
    lines = [
        f"[PROBE] Karta: {page_url} (silnik WebUI: {engine})",
        f"  Pola wejściowe: {len(main.get('inputs') or [])} | "
        f"Grupy wiadomości: {len(main.get('messageGroups') or [])} | "
        f"Przyciski: {len(main.get('buttons') or [])} | "
        f"Iframe: {len(report.get('iframes') or [])} | "
        f"Shadow roots: {main.get('shadowRootsCount', 0)}",
    ]
    for n in notes:
        lines.append(f"  [INFO] {n}")
    lines.append(f"\nGotowy wpis do profiles.json (profil '{profile_name}'):")
    lines.append(json.dumps({profile_name: snippet_body}, ensure_ascii=False, indent=2))
    return "\n".join(lines)
