"""Testy limitów payloadu, opóźnień (TurnPacer) i ponowień transportu."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402
from harness.payload import (  # noqa: E402
    TurnPacer,
    enforce_payload_limit,
    estimate_tokens,
    fit_tool_result_payload,
)


def quiet(*_a, **_kw) -> None:
    pass


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.t += dt


class TestPayloadBudget(unittest.TestCase):
    def test_estimate_tokens(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens(None), 0)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertEqual(estimate_tokens("a" * 400), 100)

    def test_enforce_payload_limit_preserves_protocol_tail(self):
        tail = h.PROTOCOL_REMINDER
        prompt = "START\n" + ("x" * 5000) + "\nERROR_END\n" + tail
        out, trimmed = enforce_payload_limit(prompt, max_payload_chars=1200, preserve_tail=tail)
        self.assertTrue(trimmed)
        self.assertLessEqual(len(out), 1200)
        self.assertTrue(out.startswith("START"))
        self.assertTrue(out.endswith(tail))
        self.assertIn("ERROR_END", out)

        same, trimmed2 = enforce_payload_limit("krótki", max_payload_chars=0)
        self.assertFalse(trimmed2)
        self.assertEqual(same, "krótki")

    def test_fit_tool_result_payload_trims_stdout_and_preserves_tail(self):
        res = {
            "ok": False,
            "exit_code": 1,
            "stdout": "HEADER\n" + ("ok line\n" * 2000),
            "stderr": ("noise\n" * 1000) + "ZeroDivisionError: division by zero\n",
        }
        out, trimmed = fit_tool_result_payload(
            tool="run_command",
            result=res,
            hint="Popraw kod.",
            protocol_reminder=h.PROTOCOL_REMINDER,
            max_payload_chars=1800,
        )
        self.assertTrue(trimmed)
        self.assertLessEqual(len(out), 1800)
        self.assertIn("payload_trimmed", out)
        self.assertIn("ZeroDivisionError", out)
        self.assertTrue(out.endswith(h.PROTOCOL_REMINDER))

    def test_fit_tool_result_payload_trims_long_file_list(self):
        res = {"ok": True, "path": ".", "files": [f"src/module_{i:03d}/file_{i:03d}.py" for i in range(250)]}
        out, trimmed = fit_tool_result_payload(
            tool="list_files",
            result=res,
            hint="Przeanalizuj.",
            protocol_reminder=h.PROTOCOL_REMINDER,
            max_payload_chars=1500,
        )
        self.assertTrue(trimmed)
        self.assertLessEqual(len(out), 1500)
        self.assertIn("payload_trimmed", out)


class TestTurnPacerAndDriverRetries(unittest.TestCase):
    def test_turn_pacer_waits_between_turns_and_supports_jitter(self):
        clock = FakeClock()
        pacer = TurnPacer(min_delay_seconds=2.0, jitter_seconds=1.0, clock=clock, sleep=clock.sleep, rng=lambda: 0.5)
        # Pierwsza tura nie czeka
        self.assertEqual(pacer.wait_before_turn(), 0.0)
        pacer.mark_turn_sent()

        # Po 0.5s od wysłania target=2.5s -> czeka 2.0s
        clock.t += 0.5
        waited = pacer.wait_before_turn()
        self.assertAlmostEqual(waited, 2.0)
        self.assertEqual(pacer.waits, 1)
        pacer.mark_turn_sent()

        # Po 10s nie czeka wcale
        clock.t += 10.0
        self.assertEqual(pacer.wait_before_turn(), 0.0)

        # Dynamiczna zmiana w trakcie sesji
        pacer.update(min_delay_seconds=5.0, jitter_seconds=0.0)
        pacer.mark_turn_sent()
        self.assertAlmostEqual(pacer.wait_before_turn(), 5.0)

    def test_driver_enforces_payload_delay_and_retries(self):
        clock = FakeClock()
        cfg = h.WebChatConfig(
            url="https://chat.deepseek.com",
            assistant_msg_selector=".ds-markdown",
            max_payload_chars=1200,
            min_turn_delay_seconds=3.0,
            turn_delay_jitter_seconds=0.0,
            typing_delay_ms=200,
            transport_retries=2,
            retry_backoff_seconds=1.5,
        )
        drv = h.WebChatDriver(cfg, sleep=clock.sleep, clock=clock, echo=quiet)
        drv.page = mock.MagicMock()

        calls: list[str] = []
        outcomes = [TimeoutError("blip 1"), RuntimeError("blip 2"), ("ok", ['{"tool": "done"}'])]

        def fake_send_once(prompt: str):
            calls.append(prompt)
            drv.pacer.mark_turn_sent()
            nxt = outcomes.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        with mock.patch.object(drv, "_send_once", side_effect=fake_send_once):
            big_prompt = "A" * 4000 + "\n" + h.PROTOCOL_REMINDER
            text, blocks = drv.send_and_receive(big_prompt)
            self.assertEqual(text, "ok")
            self.assertEqual(blocks, ['{"tool": "done"}'])
            self.assertTrue(drv.last_payload_trimmed)
            self.assertEqual(drv.last_retries, 2)
            self.assertEqual(len(calls), 3)
            self.assertLessEqual(len(calls[0]), 1200)
            # Exponential backoff: 1.5s, 3.0s
            self.assertIn(1.5, clock.sleeps)
            self.assertIn(3.0, clock.sleeps)

            # Druga tura natychmiast po pierwszej musi odczekać min_turn_delay_seconds=3.0s
            outcomes.append(("ok2", []))
            drv.send_and_receive("kolejny")
            self.assertAlmostEqual(drv.last_delay_waited, 3.0)

    def test_cli_overrides_for_delay_payload_and_retries(self):
        args = h.build_arg_parser().parse_args([
            "sandbox", "--profile", "qwen",
            "--url", "https://qwen.local/chat", "--msg-sel", ".bot",
            "--max-payload-chars", "9500", "--min-delay", "2.5", "--jitter", "1.0",
            "--poll-interval", "0.2", "--typing-delay-ms", "150",
            "--transport-retries", "3", "--retry-backoff", "5.0",
        ])
        cfg = h.config_from_profile(args.profile, h.load_profiles(None), h.cli_overrides(args))
        self.assertEqual(cfg.validate(), [])
        self.assertEqual(cfg.max_payload_chars, 9500)
        self.assertEqual(cfg.min_turn_delay_seconds, 2.5)
        self.assertEqual(cfg.turn_delay_jitter_seconds, 1.0)
        self.assertEqual(cfg.poll_interval_seconds, 0.2)
        self.assertEqual(cfg.typing_delay_ms, 150)
        self.assertEqual(cfg.transport_retries, 3)
        self.assertEqual(cfg.retry_backoff_seconds, 5.0)

    def test_config_validation_rejects_bad_limits(self):
        cfg = h.WebChatConfig(
            url="https://a.local", assistant_msg_selector=".bot",
            max_payload_chars=500, min_turn_delay_seconds=-1, poll_interval_seconds=0.01,
            typing_delay_ms=-5, transport_retries=-1,
        )
        probs = " | ".join(cfg.validate())
        self.assertIn("max_payload_chars", probs)
        self.assertIn("min_turn_delay_seconds", probs)
        self.assertIn("poll_interval_seconds", probs)
        self.assertIn("typing_delay_ms", probs)
        self.assertIn("transport_retries", probs)

    def test_transient_chat_error_detection_and_auto_retry_in_loop(self):
        import tempfile
        from harness.payload import detect_transient_chat_error
        from harness.stats import TaskMetrics

        self.assertEqual(detect_transient_chat_error("The server is busy. Please try again later.", []), "server is busy")
        self.assertEqual(detect_transient_chat_error("504 Gateway Timeout", []), "gateway/service error")
        self.assertEqual(detect_transient_chat_error("Serwer jest przeciążony, spróbuj ponownie później", []), "limit/przeciążenie serwera")
        # Nie myli prawdziwej odpowiedzi z JSON-em ani bloku kodu
        self.assertIsNone(detect_transient_chat_error('{"tool": "done", "args": {"summary": "server is busy test"}}', []))
        self.assertIsNone(detect_transient_chat_error("The server is busy", ['{"tool": "done"}']))

        class BusyOnceDriver:
            def __init__(self) -> None:
                self.cfg = h.WebChatConfig(
                    url="https://chat.deepseek.com",
                    assistant_msg_selector=".ds-markdown",
                    transport_retries=2,
                    retry_backoff_seconds=0.0,
                )
                self._sleep = lambda _s: None
                self.prompts: list[str] = []
                self._replies = [
                    ("The server is busy. Please try again later.", []),
                    ("", ['{"tool": "done", "args": {"summary": "OK po ponowieniu"}}']),
                ]

            def send_and_receive(self, prompt: str):
                self.prompts.append(prompt)
                return self._replies.pop(0)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "proj"
            root.mkdir()
            sb = h.WorkspaceSandbox(root, echo=quiet)
            logger = h.RunLogger(base / "r.log")
            drv = BusyOnceDriver()
            m = TaskMetrics(session_id="s1", profile="deepseek", workspace=str(root))
            status = h.run_agent_task(drv, sb, "zadanie", False, 5, logger, echo=quiet, metrics=m)
            self.assertEqual(status, "done")
            self.assertEqual(m.protocol_errors, 0)
            self.assertEqual(m.transport_retries, 1)
            # Wysłano dokładnie ten sam prompt ponownie, bez komunikatu BŁĄD PROTOKOŁU
            self.assertEqual(drv.prompts[0], drv.prompts[1])
            self.assertNotIn("BŁĄD PROTOKOŁU", drv.prompts[1])


if __name__ == "__main__":
    unittest.main()
