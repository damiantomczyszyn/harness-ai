"""Zunifikowany system konfiguracji harness-ai (v4.0).

Hierarchia warstw (każda kolejna nadpisuje poprzednią):
  1. Wartości domyślne (CONFIG_SCHEMA / WebChatConfig)
  2. Profil web-chatu (profiles.json)
  3. Konfiguracja globalna użytkownika (~/.web_agent_harness/config.json)
  4. Konfiguracja projektu (<workspace>/.harness.json)
  5. Preset Dual-Chat (dual_presets.json, gdy użyto --dual-preset)
  6. Flagi CLI (zawsze najwyższy priorytet)

Dzięki temu każdy parametr można ustawić raz globalnie, nadpisać dla konkretnego
projektu albo chwilowo z CLI — i zawsze sprawdzić jego źródło przez `harness.ps1 config show`.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from harness.context_guard import validate_target_url
from harness.languages import EXTRA_IGNORED_DIRS, SUPPORTED_LANGS
from harness.payload import DEFAULT_MAX_OUTPUT_CHARS, DEFAULT_MAX_PAYLOAD_CHARS

# ==============================================================================
# 1. STAŁE GLOBALNE
# ==============================================================================

HARNESS_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PROFILES_FILE = HARNESS_DIR / "profiles.json"
DEFAULT_PROBE_FILE = HARNESS_DIR / "devtools_probe.js"
DEFAULT_STATE_DIR = Path.home() / ".web_agent_harness"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_PROFILE = "deepseek"
GLOBAL_CONFIG_NAME = "config.json"
PROJECT_CONFIG_NAME = ".harness.json"

MAX_OUTPUT_CHARS = DEFAULT_MAX_OUTPUT_CHARS      # domyślny limit logów/plików wysyłanych do modelu
MAX_PAYLOAD_CHARS = DEFAULT_MAX_PAYLOAD_CHARS    # domyślny twardy limit całego promptu (tura)
DEFAULT_CMD_TIMEOUT = 60                         # s, gdy model nie poda timeout
MAX_CMD_TIMEOUT = 300                            # s, twardy limit dla run_command
MAX_COMMAND_LENGTH = 4000                        # znaków
MAX_FILE_BYTES = 2_000_000                       # maks. rozmiar przeszukiwanego pliku (search_text)
MAX_WRITE_BYTES = 512 * 1024                     # maks. rozmiar pojedynczego write_file / replace_in_file
MAX_LIST_ITEMS = 300                             # maks. pozycji zwracanych przez list_files
MAX_SEARCH_HITS = 80                             # maks. trafień zwracanych przez search_text
MAX_PROTOCOL_ERRORS = 3                          # kolejne odpowiedzi bez poprawnego JSON-a -> pauza
SEEN_ATTR = "data-harness-seen"
IS_WINDOWS = os.name == "nt"

IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build", "bin", "obj",
    ".idea", ".vscode",
} | EXTRA_IGNORED_DIRS

# ==============================================================================
# 2. PROFILE WEB-CHATÓW (WebChatConfig + profiles.json)
# ==============================================================================


@dataclass
class WebChatConfig:
    """Konfiguracja selektorów DOM, limitów payloadu i tempa dla jednego profilu web-chatu."""

    name: str = "custom"
    url: str = ""
    input_selector: str = "textarea"
    send_button_selector: str = ""
    assistant_msg_selector: str = ""
    stop_button_selector: str = ""
    code_block_selector: str = "pre"
    thinking_selector: str = ""       # selektor bloków rozumowania do pominięcia (np. details, model-thoughts)
    frame_selector: str = ""          # gdy chat siedzi w <iframe>
    input_type: str = "auto"          # auto | textarea | contenteditable
    stability_seconds: float = 2.5
    response_timeout: float = 300.0
    max_output_chars: int = MAX_OUTPUT_CHARS
    max_payload_chars: int = MAX_PAYLOAD_CHARS
    context_window_tokens: int = 32000
    prompt_style: str = "standard"    # standard | compact
    min_turn_delay_seconds: float = 0.0
    turn_delay_jitter_seconds: float = 0.0
    poll_interval_seconds: float = 0.4
    typing_delay_ms: int = 0
    transport_retries: int = 1
    retry_backoff_seconds: float = 3.0

    def validate(self) -> list[str]:
        problems: list[str] = []
        if not self.url:
            problems.append("brak 'url' (uzupełnij profiles.json albo podaj --url)")
        elif urlsplit(self.url).scheme not in {"http", "https"}:
            problems.append(f"'url' musi zaczynać się od http:// lub https:// (jest: {self.url})")
        if not self.input_selector:
            problems.append("brak 'input_selector' (--input-sel)")
        if not self.assistant_msg_selector:
            problems.append("brak 'assistant_msg_selector' (--msg-sel) — użyj devtools_probe.js")
        if self.input_type not in {"auto", "textarea", "contenteditable"}:
            problems.append("'input_type' musi być: auto | textarea | contenteditable")
        if self.prompt_style not in {"standard", "compact"}:
            problems.append("'prompt_style' musi być: standard | compact")
        if self.stability_seconds <= 0 or self.response_timeout <= 0:
            problems.append("'stability_seconds' i 'response_timeout' muszą być > 0")
        if self.max_output_chars < 500:
            problems.append("'max_output_chars' powinno wynosić co najmniej 500")
        if self.max_payload_chars != 0 and self.max_payload_chars < 1000:
            problems.append("'max_payload_chars' musi wynosić 0 (bez limitu) albo co najmniej 1000")
        if self.min_turn_delay_seconds < 0 or self.turn_delay_jitter_seconds < 0:
            problems.append("'min_turn_delay_seconds' i 'turn_delay_jitter_seconds' muszą być >= 0")
        if not (0.05 <= self.poll_interval_seconds <= 10.0):
            problems.append("'poll_interval_seconds' musi być w zakresie 0.05..10.0")
        if self.typing_delay_ms < 0:
            problems.append("'typing_delay_ms' musi być >= 0")
        if self.transport_retries < 0 or self.retry_backoff_seconds < 0:
            problems.append("'transport_retries' i 'retry_backoff_seconds' muszą być >= 0")
        return problems


DEFAULT_PROFILES: dict[str, dict[str, Any]] = {
    "deepseek": {
        "url": "https://chat.deepseek.com",
        "input_selector": "textarea",
        "send_button_selector": "",
        "assistant_msg_selector": ".ds-markdown",
        "stop_button_selector": "",
        "code_block_selector": "pre",
        "thinking_selector": ".ds-think-content, [class*='think-content']",
        "frame_selector": "",
        "input_type": "textarea",
        "stability_seconds": 3.0,
        "response_timeout": 300.0,
        "max_output_chars": 8000,
        "max_payload_chars": 16000,
        "context_window_tokens": 64000,
        "min_turn_delay_seconds": 0.5,
        "turn_delay_jitter_seconds": 0.5,
        "poll_interval_seconds": 0.4,
        "typing_delay_ms": 0,
        "transport_retries": 1,
        "retry_backoff_seconds": 3.0,
    },
    "gemini": {
        "url": "https://gemini.google.com/app",
        "input_selector": "rich-textarea div.ql-editor[contenteditable='true'], div.ql-editor[contenteditable='true']",
        "send_button_selector": "button.send-button, button[aria-label*='Send'], button[aria-label*='Wyślij']",
        "assistant_msg_selector": "message-content .markdown:not(model-thoughts *)",
        "stop_button_selector": "button.stop, button[aria-label*='Stop'], button[aria-label*='Zatrzymaj']",
        "code_block_selector": "pre",
        "thinking_selector": "model-thoughts",
        "frame_selector": "",
        "input_type": "contenteditable",
        "stability_seconds": 2.5,
        "response_timeout": 300.0,
        "max_output_chars": 12000,
        "max_payload_chars": 24000,
        "context_window_tokens": 128000,
        "min_turn_delay_seconds": 0.5,
        "turn_delay_jitter_seconds": 0.5,
        "poll_interval_seconds": 0.4,
        "typing_delay_ms": 0,
        "transport_retries": 1,
        "retry_backoff_seconds": 3.0,
    },
    "openwebui": {
        "url": "http://127.0.0.1:3000",
        "input_selector": "#chat-input, #chat-input .ProseMirror, div.ProseMirror[contenteditable='true'], div[contenteditable='true']#chat-input, textarea#chat-input",
        "send_button_selector": "#send-message-button, button[type='submit'][aria-label*='Send'], button[aria-label*='Wyślij']",
        "assistant_msg_selector": ".chat-assistant .markdown-prose:not(details *)",
        "stop_button_selector": "#stop-response-button, button[aria-label*='Stop'], button[aria-label*='Zatrzymaj']",
        "code_block_selector": "pre, .cm-content",
        "thinking_selector": "details, .thinking, .thought, .reasoning, [class*='thought'], [class*='thinking']",
        "frame_selector": "",
        "input_type": "auto",
        "stability_seconds": 3.0,
        "response_timeout": 600.0,
        "max_output_chars": 6000,
        "max_payload_chars": 12000,
        "context_window_tokens": 16000,
        "min_turn_delay_seconds": 0.0,
        "turn_delay_jitter_seconds": 0.0,
        "poll_interval_seconds": 0.3,
        "typing_delay_ms": 0,
        "transport_retries": 1,
        "retry_backoff_seconds": 2.0,
    },
    "qwen": {
        "url": "",
        "input_selector": "textarea",
        "send_button_selector": "",
        "assistant_msg_selector": "",
        "stop_button_selector": "",
        "code_block_selector": "pre, .cm-content",
        "thinking_selector": "details, .thinking, .thought, .reasoning, [class*='think'], [class*='reason']",
        "frame_selector": "",
        "input_type": "auto",
        "stability_seconds": 4.0,
        "response_timeout": 600.0,
        "max_output_chars": 6000,
        "max_payload_chars": 12000,
        "context_window_tokens": 16000,
        "prompt_style": "compact",
        "min_turn_delay_seconds": 1.0,
        "turn_delay_jitter_seconds": 0.5,
        "poll_interval_seconds": 0.4,
        "typing_delay_ms": 0,
        "transport_retries": 2,
        "retry_backoff_seconds": 4.0,
    },
}

# Mapowanie: nazwa atrybutu argparse -> pole WebChatConfig
CLI_OVERRIDE_FIELDS: dict[str, str] = {
    "url": "url",
    "input_sel": "input_selector",
    "msg_sel": "assistant_msg_selector",
    "send_sel": "send_button_selector",
    "stop_sel": "stop_button_selector",
    "code_sel": "code_block_selector",
    "thinking_sel": "thinking_selector",
    "frame_sel": "frame_selector",
    "input_type": "input_type",
    "stability": "stability_seconds",
    "timeout": "response_timeout",
    "max_output_chars": "max_output_chars",
    "max_payload_chars": "max_payload_chars",
    "context_window": "context_window_tokens",
    "prompt_style": "prompt_style",
    "min_delay": "min_turn_delay_seconds",
    "jitter": "turn_delay_jitter_seconds",
    "poll_interval": "poll_interval_seconds",
    "typing_delay_ms": "typing_delay_ms",
    "transport_retries": "transport_retries",
    "retry_backoff": "retry_backoff_seconds",
}

CHAT_CONFIG_KEYS: set[str] = {
    "max_output_chars",
    "max_payload_chars",
    "prompt_style",
    "context_window_tokens",
    "min_turn_delay_seconds",
    "turn_delay_jitter_seconds",
    "poll_interval_seconds",
    "transport_retries",
    "retry_backoff_seconds",
}


def load_profiles(path: Path | None = DEFAULT_PROFILES_FILE) -> dict[str, dict[str, Any]]:
    """Zwraca profile: wbudowane domyślne nadpisane wpisami z profiles.json (klucze '_' są ignorowane)."""
    profiles = copy.deepcopy(DEFAULT_PROFILES)
    if path is None or not Path(path).is_file():
        return profiles
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Niepoprawny JSON w {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f'{path}: oczekiwano obiektu JSON {{"nazwa_profilu": {{...}}}}')
    for name, prof in data.items():
        if name.startswith("_"):
            continue
        if not isinstance(prof, dict):
            raise ValueError(f"{path}: profil '{name}' musi być obiektem JSON")
        merged = dict(profiles.get(name, {}))
        merged.update({k: v for k, v in prof.items() if not k.startswith("_")})
        profiles[name] = merged
    return profiles


def _coerce_field(profile: str, key: str, value: Any, default: Any) -> Any:
    try:
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int):
            if isinstance(value, bool):
                raise TypeError
            return int(value)
        if isinstance(default, float):
            if isinstance(value, bool):
                raise TypeError
            return float(value)
        return "" if value is None else str(value)
    except (TypeError, ValueError):
        raise ValueError(f"Profil '{profile}': pole '{key}' ma niepoprawną wartość {value!r}") from None


def config_from_profile(
    name: str,
    profiles: dict[str, dict[str, Any]],
    overrides: dict[str, Any] | None = None,
    warn: Callable[[str], None] | None = None,
) -> WebChatConfig:
    """Buduje WebChatConfig z profilu i nadpisań (None = brak nadpisania)."""
    if name not in profiles:
        raise ValueError(f"Nieznany profil '{name}'. Dostępne: {', '.join(sorted(profiles))}")
    data = dict(profiles[name])
    for key, value in (overrides or {}).items():
        if value is not None:
            data[key] = value
    defaults = {f.name: f.default for f in fields(WebChatConfig)}
    kwargs: dict[str, Any] = {"name": name}
    for key, value in data.items():
        if key.startswith("_") or key == "name":
            continue
        if key not in defaults:
            if warn:
                warn(f"[WARN] Profil '{name}': nieznany klucz '{key}' — pomijam.")
            continue
        kwargs[key] = _coerce_field(name, key, value, defaults[key])
    return WebChatConfig(**kwargs)


def cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    return {fld: getattr(args, attr, None) for attr, fld in CLI_OVERRIDE_FIELDS.items()}


# ==============================================================================
# 3. TYPOWANY SCHEMAT USTAWIEŃ (GLOBAL config.json + PROJEKT .harness.json)
# ==============================================================================


@dataclass(frozen=True)
class SettingSpec:
    """Opis jednego ustawienia w globalnym config.json oraz projektowym .harness.json."""

    key: str
    kind: str  # "str" | "bool" | "int" | "float" | "list" | "url"
    default: Any
    group: str
    description: str
    choices: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None


CONFIG_SCHEMA: dict[str, SettingSpec] = {
    s.key: s
    for s in [
        # --- Czat i profil ---
        SettingSpec("profile", "str", DEFAULT_PROFILE, "czat", "Domyślny profil web-chatu (deepseek, gemini, openwebui, qwen, webui)"),
        SettingSpec("cdp", "url", DEFAULT_CDP_URL, "czat", "Adres portu CDP głównego okna przeglądarki (np. http://127.0.0.1:9222)"),
        SettingSpec("prompt_style", "str", "standard", "czat", "Styl promptu systemowego (compact oszczędza ~45% tokenów pod Qwena)", choices=("standard", "compact")),
        SettingSpec("max_output_chars", "int", MAX_OUTPUT_CHARS, "czat", "Limit znaków wyniku jednego narzędzia", min_value=500),
        SettingSpec("max_payload_chars", "int", MAX_PAYLOAD_CHARS, "czat", "Limit znaków całego promptu na turę (0 = bez limitu)", min_value=0),
        SettingSpec("context_window_tokens", "int", 32000, "czat", "Rozmiar okna kontekstowego modelu w tokenach (ostrzeżenia przy 70%/85%)", min_value=0),
        # --- Tempo i odporność transportu ---
        SettingSpec("min_turn_delay_seconds", "float", 0.5, "tempo", "Minimalna przerwa (s) między kolejnymi turami", min_value=0.0),
        SettingSpec("turn_delay_jitter_seconds", "float", 0.5, "tempo", "Losowe opóźnienie 0..N s dodawane do min_turn_delay", min_value=0.0),
        SettingSpec("poll_interval_seconds", "float", 0.4, "tempo", "Interwał sprawdzania DOM podczas generowania odpowiedzi (s)", min_value=0.05, max_value=10.0),
        SettingSpec("transport_retries", "int", 1, "tempo", "Liczba ponowień przy przejściowym błędzie web-chatu", min_value=0, max_value=10),
        SettingSpec("retry_backoff_seconds", "float", 3.0, "tempo", "Bazowe opóźnienie przed ponowieniem transportu (s)", min_value=0.0),
        # --- Sandbox i bezpieczeństwo ---
        SettingSpec("lang", "str", "auto", "sandbox", "Wymuszenie stosu językowego projektu", choices=tuple(SUPPORTED_LANGS)),
        SettingSpec("cmd_policy", "str", "default", "sandbox", "Polityka komend run_command", choices=("default", "strict", "readonly")),
        SettingSpec("allow_pwsh", "bool", False, "sandbox", "Zezwól na kontrolowany PowerShell (-NoProfile -NonInteractive)"),
        SettingSpec("read_only", "bool", False, "sandbox", "Tryb tylko do odczytu (blokuje zapis i edycję plików)"),
        SettingSpec("dry_run", "bool", False, "sandbox", "Tryb podglądu diffów bez zapisu zmian na dysk"),
        SettingSpec("approve_writes", "bool", False, "sandbox", "Pytaj o zgodę przed każdą edycją pliku"),
        SettingSpec("auto_cmd", "bool", False, "sandbox", "Automatycznie zatwierdzaj run_command (walidacja sandboxa nadal działa)"),
        SettingSpec("allow_fuzzy_edit", "bool", True, "sandbox", "Elastyczne dopasowanie wcięć/numerów linii w replace_in_file"),
        SettingSpec("python", "str", "", "sandbox", "Jawna ścieżka interpretera Python dla run_command"),
        SettingSpec("ignored_dirs", "list", [], "sandbox", "Dodatkowe katalogi pomijane w list_files / search_text / repo_map"),
        # --- Pętla, testy i kontekst ---
        SettingSpec("max_steps", "int", 20, "pętla", "Maks. liczba kroków agenta w jednym zadaniu", min_value=1, max_value=200),
        SettingSpec("max_tokens", "int", 0, "pętla", "Budżet szacowanych tokenów na zadanie (0 = bez limitu)", min_value=0),
        SettingSpec("max_duration_s", "float", 0.0, "pętla", "Limit czasu zadania w sekundach (0 = bez limitu)", min_value=0.0),
        SettingSpec("test_command", "str", "", "pętla", "Domyślna komenda testów (dla promptu, /verify i --auto-verify)"),
        SettingSpec("build_command", "str", "", "pętla", "Domyślna komenda budowania projektu (np. dotnet build --nologo)"),
        SettingSpec("lint_command", "str", "", "pętla", "Opcjonalny hook post-edit: komenda lintera uruchamiana automatycznie po zapisie pliku (np. ruff check / node --check)"),
        SettingSpec("plan_mode", "bool", False, "sandbox", "Tryb planowania (jak /plan w Claude Code): tylko odczyt i plan, blokuje wszystkie zapisy do zatwierdzenia"),
        SettingSpec("auto_verify", "bool", False, "pętla", "Bramka pre-done: automatycznie uruchamiaj test_command przed done"),
        SettingSpec("context_files", "list", [], "pętla", "Lista plików przypinanych na stałe do SYSTEM_PROMPT (maks. 5)"),
        # --- Tryb Dual-Chat i karty ---
        SettingSpec("dual", "bool", False, "dual", "Domyślnie uruchamiaj tryb Dual-Chat (Developer + Sędzia/Tester)"),
        SettingSpec("dual_preset", "str", "", "dual", "Domyślny preset z dual_presets.json (np. deepseek-dual, qwen-dual)"),
        SettingSpec("judge_profile", "str", "gemini", "dual", "Profil drugiego czatu (Sędzia/Tester)"),
        SettingSpec("judge_url", "url", "", "dual", "Opcjonalny jawny URL dla czatu Sędziego/Testera"),
        SettingSpec("judge_cdp", "url", "", "dual", "Opcjonalny drugi port CDP (osobne okno przeglądarki dla Sędziego)"),
        SettingSpec("judge_python", "str", "", "dual", "Opcjonalne drugie środowisko Python dla Sędziego/Testera"),
        SettingSpec("max_rounds", "int", 3, "dual", "Maks. liczba rund poprawkowych Developer <-> Sędzia (0 = bez limitu / --until-approved)", min_value=0, max_value=100),
        SettingSpec("until_approved", "bool", False, "dual", "Wieczna pętla Dual-Chat: powtarzaj rundy aż Sędzia potwierdzi wszystkie założenia i brak uwag"),
        SettingSpec("max_stagnation_rounds", "int", 3, "dual", "Bezpiecznik stagnacji w --until-approved: pauza po N rundach z identycznymi błędami", min_value=1, max_value=20),
        SettingSpec("loop_cooldown_seconds", "float", 1.5, "dual", "Krótka pauza (s) między kolejnymi rundami w trybie --until-approved", min_value=0.0),
        SettingSpec("acceptance_criteria", "list", [], "pętla", "Lista założeń (AC-1..AC-N), które testy Sędziego muszą potwierdzić w działaniu"),
        SettingSpec("auto_commit", "bool", False, "pętla", "Automatyczne commity Git w kluczowych etapach (runda DEV, testy Sędziego, finalne zatwierdzenie)"),
        SettingSpec("auto_commit_branch", "str", "", "pętla", "Opcjonalna bezpieczna gałąź robocza dla --auto-commit (np. harness/feature-x)"),
        SettingSpec("tab_mode", "str", "auto", "dual", "Tryb doboru kart CDP", choices=("auto", "new", "pick", "existing")),
        SettingSpec("dev_tab", "int", 0, "dual", "Domyślny numer karty (1..N) dla Developera / czatu (0 = auto)", min_value=0),
        SettingSpec("judge_tab", "int", 0, "dual", "Domyślny numer karty (1..N) dla Sędziego (0 = auto)", min_value=0),
    ]
}

ALLOWED_CONFIG_KEYS: set[str] = set(CONFIG_SCHEMA.keys())


def parse_setting_value(key: str, raw: Any) -> Any:
    """Waliduje i konwertuje wartość ustawienia (z JSON albo z CLI string)."""
    if key not in CONFIG_SCHEMA:
        avail = ", ".join(sorted(CONFIG_SCHEMA))
        raise ValueError(f"Nieznany klucz konfiguracji '{key}'. Dostępne klucze: {avail}")
    spec = CONFIG_SCHEMA[key]

    if spec.kind == "bool":
        if isinstance(raw, bool):
            return raw
        low = str(raw).strip().lower()
        if low in {"1", "true", "yes", "on", "tak", "y", "t"}:
            return True
        if low in {"0", "false", "no", "off", "nie", "n"}:
            return False
        raise ValueError(f"Klucz '{key}' wymaga wartości logicznej (true/false/on/off), otrzymano: {raw!r}")

    if spec.kind == "int":
        if isinstance(raw, bool):
            raise ValueError(f"Klucz '{key}' wymaga liczby całkowitej, otrzymano: {raw!r}")
        try:
            val = int(str(raw).strip())
        except ValueError:
            raise ValueError(f"Klucz '{key}' wymaga liczby całkowitej, otrzymano: {raw!r}") from None
        if key == "max_payload_chars" and val != 0 and val < 1000:
            raise ValueError("Klucz 'max_payload_chars' wymaga 0 (bez limitu) albo >= 1000.")
        if spec.min_value is not None and val < spec.min_value:
            raise ValueError(f"Klucz '{key}' musi być >= {int(spec.min_value)} (otrzymano: {val}).")
        if spec.max_value is not None and val > spec.max_value:
            raise ValueError(f"Klucz '{key}' musi być <= {int(spec.max_value)} (otrzymano: {val}).")
        return val

    if spec.kind == "float":
        if isinstance(raw, bool):
            raise ValueError(f"Klucz '{key}' wymaga liczby, otrzymano: {raw!r}")
        try:
            val_f = float(str(raw).strip().replace(",", "."))
        except ValueError:
            raise ValueError(f"Klucz '{key}' wymaga liczby (np. 1.5), otrzymano: {raw!r}") from None
        if spec.min_value is not None and val_f < spec.min_value:
            raise ValueError(f"Klucz '{key}' musi być >= {spec.min_value} (otrzymano: {val_f}).")
        if spec.max_value is not None and val_f > spec.max_value:
            raise ValueError(f"Klucz '{key}' musi być <= {spec.max_value} (otrzymano: {val_f}).")
        return val_f

    if spec.kind == "list":
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        txt = str(raw).strip()
        if not txt or txt == "[]":
            return []
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [item.strip() for item in txt.split(",") if item.strip()]

    val_s = "" if raw is None else str(raw).strip()
    if spec.kind == "url" and val_s:
        err = validate_target_url(val_s)
        if err:
            raise ValueError(f"Klucz '{key}': {err}")
    if spec.choices and val_s not in spec.choices:
        raise ValueError(
            f"Klucz '{key}' ma niedozwoloną wartość {val_s!r}. Dozwolone: {', '.join(spec.choices)}"
        )
    return val_s


# ==============================================================================
# 4. PRZECHOWYWANIE KONFIGURACJI (GLOBAL config.json + PROJEKT .harness.json)
# ==============================================================================


class JsonConfigStore:
    """Bezpieczny odczyt i zapis pliku konfiguracji JSON (globalnego albo projektowego)."""

    def __init__(self, path: Path, comment: str = "") -> None:
        self.path = Path(path)
        self.comment = comment

    def load_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Niepoprawny plik konfiguracji {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{self.path}: oczekiwano obiektu JSON")
        return data

    def load(self, warn: Callable[[str], None] | None = None) -> dict[str, Any]:
        raw = self.load_raw()
        cleaned: dict[str, Any] = {}
        for k, v in raw.items():
            if k.startswith("_"):
                continue
            if k not in ALLOWED_CONFIG_KEYS:
                if warn:
                    warn(f"[WARN] {self.path.name}: nieznany klucz '{k}' — pomijam.")
                continue
            cleaned[k] = v
        return cleaned

    def save_raw(self, data: dict[str, Any]) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        if self.comment and "_comment" not in payload:
            payload = {"_comment": self.comment, **payload}
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return self.path

    def set_value(self, key: str, raw_value: Any) -> Any:
        val = parse_setting_value(key, raw_value)
        data = self.load_raw()
        data[key] = val
        self.save_raw(data)
        return val

    def unset(self, key: str) -> bool:
        if key not in ALLOWED_CONFIG_KEYS:
            raise ValueError(f"Nieznany klucz konfiguracji '{key}'.")
        data = self.load_raw()
        if key not in data:
            return False
        del data[key]
        self.save_raw(data)
        return True

    def reset(self) -> bool:
        if self.path.is_file():
            self.path.unlink()
            return True
        return False


def global_config_store(state_dir: Path = DEFAULT_STATE_DIR) -> JsonConfigStore:
    return JsonConfigStore(
        Path(state_dir) / GLOBAL_CONFIG_NAME,
        comment="Globalna konfiguracja użytkownika harness-ai (nadpisywana przez .harness.json projektu i flagi CLI).",
    )


def project_config_store(workspace: Path) -> JsonConfigStore:
    return JsonConfigStore(
        Path(workspace).resolve() / PROJECT_CONFIG_NAME,
        comment="Lokalna konfiguracja harness-ai dla tego projektu (flagi CLI mają pierwszeństwo). Chroniona przed edycją agenta.",
    )


# ==============================================================================
# 5. EDYCJA PROFILI (profiles.json) I PRESETÓW (dual_presets.json) Z CLI
# ==============================================================================


def set_profile_field(
    profiles_file: Path,
    profile_name: str,
    key: str,
    raw_value: Any,
) -> tuple[Path, Any]:
    """Ustawia pojedyncze pole profilu w profiles.json z pełną walidacją i kopią .bak."""
    clean_name = profile_name.strip()
    if not clean_name or clean_name.startswith("_"):
        raise ValueError(f"Niepoprawna nazwa profilu: {profile_name!r}")
    defaults = {f.name: f.default for f in fields(WebChatConfig) if f.name != "name"}
    if key not in defaults:
        raise ValueError(f"Nieznane pole profilu '{key}'. Dostępne: {', '.join(sorted(defaults))}")
    if key == "url" and str(raw_value or "").strip():
        err = validate_target_url(str(raw_value))
        if err:
            raise ValueError(err)
    coerced = _coerce_field(clean_name, key, raw_value, defaults[key])

    dest = Path(profiles_file)
    data: dict[str, Any] = {}
    if dest.is_file():
        data = json.loads(dest.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"{dest}: oczekiwano obiektu JSON")
        shutil.copy2(dest, dest.with_suffix(dest.suffix + ".bak"))
    else:
        data = copy.deepcopy(DEFAULT_PROFILES)

    entry = dict(data.get(clean_name) or DEFAULT_PROFILES.get(clean_name) or {})
    entry[key] = coerced
    data[clean_name] = entry
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest, coerced


def save_dual_preset(
    presets_file: Path,
    name: str,
    dev_profile: str,
    judge_profile: str,
    tab_mode: str = "new",
    prompt_style: str = "standard",
    max_rounds: int = 3,
    description: str = "",
    judge_cdp: str = "",
) -> Path:
    """Dodaje lub aktualizuje preset Dual-Chat w dual_presets.json (z kopią .bak)."""
    clean_name = name.strip()
    if not clean_name or clean_name.startswith("_"):
        raise ValueError(f"Niepoprawna nazwa presetu: {name!r}")
    tab_mode_v = parse_setting_value("tab_mode", tab_mode)
    prompt_style_v = parse_setting_value("prompt_style", prompt_style)
    max_rounds_v = parse_setting_value("max_rounds", max_rounds)
    judge_cdp_v = parse_setting_value("judge_cdp", judge_cdp) if judge_cdp else ""

    dest = Path(presets_file)
    data: dict[str, Any] = {}
    if dest.is_file():
        data = json.loads(dest.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"{dest}: oczekiwano obiektu JSON")
        shutil.copy2(dest, dest.with_suffix(dest.suffix + ".bak"))
    preset_obj: dict[str, Any] = {
        "description": description or f"Developer={dev_profile} + Sędzia/Tester={judge_profile}",
        "dev_profile": dev_profile,
        "judge_profile": judge_profile,
        "tab_mode": tab_mode_v,
        "prompt_style": prompt_style_v,
        "max_rounds": max_rounds_v,
    }
    if judge_cdp_v:
        preset_obj["judge_cdp"] = judge_cdp_v
    data[clean_name] = preset_obj
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest


# ==============================================================================
# 6. ROZWIĄZYWANIE WARSTW I RAPORTOWANIE ŹRÓDEŁ (PROVENANCE)
# ==============================================================================


@dataclass
class ResolvedConfig:
    """Efektywne ustawienia z dokładnym wskazaniem źródła każdej wartości."""

    values: dict[str, Any]
    origins: dict[str, str]


def resolve_effective_settings(
    global_cfg: dict[str, Any] | None = None,
    project_cfg: dict[str, Any] | None = None,
    preset_cfg: dict[str, Any] | None = None,
    preset_name: str = "",
    profile_data: dict[str, Any] | None = None,
    profile_name: str = "",
    cli_values: dict[str, Any] | None = None,
) -> ResolvedConfig:
    """Oblicza efektywne ustawienia według kaskady: default -> profile -> global -> project -> preset -> cli."""
    values: dict[str, Any] = {k: copy.deepcopy(spec.default) for k, spec in CONFIG_SCHEMA.items()}
    origins: dict[str, str] = {k: "default" for k in CONFIG_SCHEMA}

    if profile_data:
        tag = f"profile:{profile_name}" if profile_name else "profile"
        for k in CHAT_CONFIG_KEYS:
            if k in profile_data and profile_data[k] is not None:
                values[k] = profile_data[k]
                origins[k] = tag

    for k, v in (global_cfg or {}).items():
        if k in CONFIG_SCHEMA and v is not None:
            values[k] = v
            origins[k] = "global:config.json"

    for k, v in (project_cfg or {}).items():
        if k in CONFIG_SCHEMA and v is not None:
            values[k] = v
            origins[k] = "project:.harness.json"

    if preset_cfg:
        ptag = f"preset:{preset_name}" if preset_name else "preset"
        preset_map = {
            "dev_profile": "profile",
            "judge_profile": "judge_profile",
            "judge_url": "judge_url",
            "judge_cdp": "judge_cdp",
            "tab_mode": "tab_mode",
            "prompt_style": "prompt_style",
            "max_rounds": "max_rounds",
        }
        values["dual"] = True
        origins["dual"] = ptag
        if preset_name:
            values["dual_preset"] = preset_name
            origins["dual_preset"] = ptag
        for src_k, dst_k in preset_map.items():
            if preset_cfg.get(src_k) not in (None, ""):
                values[dst_k] = preset_cfg[src_k]
                origins[dst_k] = ptag

    for k, v in (cli_values or {}).items():
        if k in CONFIG_SCHEMA and v is not None:
            values[k] = v
            origins[k] = "cli"

    return ResolvedConfig(values=values, origins=origins)


def format_config_table(
    resolved: ResolvedConfig,
    global_path: Path | None = None,
    project_path: Path | None = None,
) -> str:
    """Formatuje czytelną tabelę efektywnych ustawień pogrupowaną tematycznie z kolumną źródła."""
    lines = ["================ EFEKTYWNA KONFIGURACJA HARNESS-AI ================"]
    if global_path is not None:
        st_g = "istnieje" if global_path.is_file() else "brak (domyślne)"
        lines.append(f"  Globalna:  {global_path} ({st_g})")
    if project_path is not None:
        st_p = "istnieje" if project_path.is_file() else "brak"
        lines.append(f"  Projekt:   {project_path} ({st_p})")

    groups = [("czat", "Czat i profil"), ("tempo", "Tempo i transport"), ("sandbox", "Sandbox i bezpieczeństwo"),
              ("pętla", "Pętla i weryfikacja"), ("dual", "Dual-Chat i karty")]
    for g_id, g_title in groups:
        lines.append(f"\n[{g_title}]")
        for key, spec in CONFIG_SCHEMA.items():
            if spec.group != g_id:
                continue
            val = resolved.values.get(key)
            orig = resolved.origins.get(key, "default")
            val_s = json.dumps(val, ensure_ascii=False) if isinstance(val, (bool, list)) else (str(val) if val != "" else "(brak)")
            lines.append(f"  {key:26} = {val_s:26} [{orig}]")
    lines.append("===================================================================")
    return "\n".join(lines)


def format_schema_keys() -> str:
    """Wypisuje pełny słownik dostępnych kluczy konfiguracyjnych do ustawienia przez `config set`."""
    lines = ["=== DOSTĘPNE KLUCZE KONFIGURACJI (`harness.ps1 config set <klucz> <wartość>`) ==="]
    last_group = ""
    for key, spec in CONFIG_SCHEMA.items():
        if spec.group != last_group:
            last_group = spec.group
            lines.append(f"\n[{last_group.upper()}]")
        ch = f" ({'|'.join(spec.choices)})" if spec.choices else ""
        lines.append(f"  {key:26} [{spec.kind}{ch}] domyślnie={spec.default!r}")
        lines.append(f"      {spec.description}")
    return "\n".join(lines)


def validate_all_configs(
    profiles_file: Path,
    presets_file: Path,
    state_dir: Path,
    workspace: Path | None = None,
) -> tuple[str, bool]:
    """Waliduje wszystkie pliki konfiguracji w jednym przebiegu (profiles, dual_presets, global, project)."""
    from harness.dual import load_dual_presets

    lines = ["================ WALIDACJA CAŁEJ KONFIGURACJI ================"]
    all_ok = True

    # 1. profiles.json
    try:
        profiles = load_profiles(profiles_file)
        lines.append(f"[OK]   profiles.json ({profiles_file}): załadowano {len(profiles)} profili")
        for pname in sorted(profiles):
            cfg = config_from_profile(pname, profiles)
            probs = cfg.validate()
            if probs:
                # qwen bez URL przed pierwszym --probe to ostrzeżenie, nie awaria
                lvl = "WARN" if pname == "qwen" else "FAIL"
                if lvl == "FAIL":
                    all_ok = False
                lines.append(f"  [{lvl}] profil '{pname}': {'; '.join(probs)}")
            else:
                lines.append(f"  [OK]   profil '{pname}': {cfg.url}")
    except ValueError as exc:
        all_ok = False
        lines.append(f"[FAIL] profiles.json: {exc}")
        profiles = {}

    # 2. dual_presets.json
    try:
        presets = load_dual_presets(presets_file)
        lines.append(f"[OK]   dual_presets.json ({presets_file}): {len(presets)} presetów")
        for pr_name, pr in sorted(presets.items()):
            for role_k in ("dev_profile", "judge_profile"):
                ref = str(pr.get(role_k) or "")
                if profiles and ref and ref not in profiles:
                    all_ok = False
                    lines.append(f"  [FAIL] preset '{pr_name}': {role_k}='{ref}' nie istnieje w profiles.json")
    except ValueError as exc:
        all_ok = False
        lines.append(f"[FAIL] dual_presets.json: {exc}")

    # 3. Global ~/.web_agent_harness/config.json
    g_store = global_config_store(state_dir)
    if g_store.path.is_file():
        warns: list[str] = []
        try:
            g_data = g_store.load(warn=warns.append)
            for k, v in g_data.items():
                parse_setting_value(k, v)
            lines.append(f"[OK]   Globalna konfiguracja ({g_store.path}): {len(g_data)} ustawień")
            for w in warns:
                lines.append(f"  {w}")
        except ValueError as exc:
            all_ok = False
            lines.append(f"[FAIL] Globalna konfiguracja ({g_store.path}): {exc}")
    else:
        lines.append(f"[INFO] Globalna konfiguracja ({g_store.path}): nieutworzona (używane domyślne)")

    # 4. Project <workspace>/.harness.json
    if workspace is not None:
        p_store = project_config_store(workspace)
        if p_store.path.is_file():
            warns = []
            try:
                p_data = p_store.load(warn=warns.append)
                for k, v in p_data.items():
                    parse_setting_value(k, v)
                lines.append(f"[OK]   Konfiguracja projektu ({p_store.path}): {len(p_data)} ustawień")
                for w in warns:
                    lines.append(f"  {w}")
            except ValueError as exc:
                all_ok = False
                lines.append(f"[FAIL] Konfiguracja projektu ({p_store.path}): {exc}")
        else:
            lines.append(f"[INFO] Konfiguracja projektu ({p_store.path}): brak pliku .harness.json")

    lines.append("==============================================================")
    lines.append(f"WYNIK: {'OK' if all_ok else 'WYKRYTO BŁĘDY KONFIGURACJI'}")
    return "\n".join(lines), all_ok
