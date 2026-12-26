"""Prawdziwe testy E2E przez CDP na lokalnym bezgłowym Edge/Chrome i MockWebChatServer (offline)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import smoke_live  # noqa: E402
import web_agent_harness as h  # noqa: E402
from mock_webchat import MockWebChatServer  # noqa: E402


def _find_chromium_binary() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge"),
        shutil.which("chrome"),
        shutil.which("chromium"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def quiet(*_a, **_kw) -> None:
    pass


class TestMockWebChatServerHTTP(unittest.TestCase):
    """Zawsze działające testy lokalnego symulatora web-chatów (bez uruchamiania przeglądarki)."""

    def test_serves_all_four_chat_doms_and_reply_api(self):
        srv = MockWebChatServer()
        base = srv.start()
        try:
            for route, needle in [
                ("/deepseek", "ds-markdown"),
                ("/gemini", "model-thoughts"),
                ("/openwebui", "cm-content"),
                ("/qwen-iframe", "qwen-frame"),
                ("/qwen-inner", "qwen-markdown"),
            ]:
                with urllib.request.urlopen(f"{base}{route}", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = resp.read().decode("utf-8")
                    self.assertIn(needle, body)

            srv.queue_replies([{"prose": "hej", "code_blocks": ['{"tool": "list_files", "args": {}}']}])
            req = urllib.request.Request(
                f"{base}/api/reply?mode=deepseek",
                data=json.dumps({"prompt": "test prompt"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["prose"], "hej")
            self.assertEqual(srv.received_prompts, ["test prompt"])
        finally:
            srv.stop()


@unittest.skipUnless(
    os.environ.get("HARNESS_REAL_CDP_TESTS") == "1",
    "Opt-in: ustaw HARNESS_REAL_CDP_TESTS=1 w terminalu VS Code, aby uruchomić prawdziwy test Edge CDP",
)
class TestRealBrowserCDPE2E(unittest.TestCase):
    server: MockWebChatServer
    base_url: str
    cdp_url: str
    _browser_proc: subprocess.Popen | None = None
    _profile_dir: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        browser_bin = _find_chromium_binary()
        if not browser_bin:
            raise unittest.SkipTest("Brak lokalnej przeglądarki Edge/Chrome do testu CDP E2E")

        cls.server = MockWebChatServer()
        cls.base_url = cls.server.start()

        cdp_port = _free_port()
        cls.cdp_url = f"http://127.0.0.1:{cdp_port}"
        cls._profile_dir = Path(tempfile.mkdtemp(prefix="harness_cdp_test_"))
        cls._browser_proc = subprocess.Popen(
            [
                browser_bin,
                "--headless=new",
                "--disable-gpu",
                f"--remote-debugging-port={cdp_port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={cls._profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ready = False
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{cls.cdp_url}/json/version", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.2)
        if not ready:
            cls.tearDownClass()
            raise unittest.SkipTest("Nie udało się uruchomić bezgłowego Edge/Chrome z CDP")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._browser_proc is not None:
            try:
                cls._browser_proc.terminate()
                cls._browser_proc.wait(timeout=5)
            except Exception:
                try:
                    cls._browser_proc.kill()
                except Exception:
                    pass
            cls._browser_proc = None
        if getattr(cls, "server", None) is not None:
            cls.server.stop()
        if cls._profile_dir is not None:
            shutil.rmtree(cls._profile_dir, ignore_errors=True)
            cls._profile_dir = None

    def test_deepseek_real_cdp_preserves_indentation_dunder_and_virtual_scroll(self):
        code_payload = 'def main():\n    return 42\n\n\nif __name__ == "__main__":\n    main()\n'
        action_json = json.dumps({"tool": "write_file", "args": {"path": "x.py", "content": code_payload}})
        self.server.queue_replies([
            {"prose": "Krok 1", "code_blocks": [action_json]},
            {"prose": "Krok 2 po virtual scroll", "code_blocks": ['{"tool": "done", "args": {"summary": "OK"}}']},
        ])
        cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        drv = h.WebChatDriver(cfg, cdp_url=self.cdp_url, strict_url=True, echo=quiet)
        try:
            drv.start(wait_for_user=False)
            chk = drv.inspect_dom()
            self.assertTrue(chk["ok"], chk["errors"])
            self.assertEqual(chk["input"]["detected_type"], "textarea")

            # Tura 1: zachowanie 4-spacjowych wcięć i __name__ == "__main__" mimo CSS white-space: normal
            raw1, blocks1 = drv.send_and_receive("Test 1")
            act1 = h.extract_action(raw1, blocks1)
            self.assertIsNotNone(act1)
            self.assertEqual(act1["args"]["content"], code_payload)

            # Tura 2: virtual scroll wstawił starą wiadomość bez data-harness-seen na początku listy
            raw2, blocks2 = drv.send_and_receive("Test 2")
            act2 = h.extract_action(raw2, blocks2)
            self.assertEqual(act2["tool"], "done")
            self.assertEqual(act2["args"]["summary"], "OK")
        finally:
            drv.close()

    def test_gemini_real_cdp_contenteditable_stop_button_and_thoughts_exclusion(self):
        self.server.queue_replies([
            {
                "thinking": 'Myślę o {"tool": "delete_file", "args": {"path": "calc.py"}}',
                "prose": "Właściwa odpowiedź Gemini",
                "code_blocks": ['{"tool": "read_file", "args": {"path": "calc.py"}}'],
                "delay_ms": 250,
            }
        ])
        cfg = h.config_from_profile(
            "gemini", h.load_profiles(None),
            {"url": f"{self.base_url}/gemini", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        drv = h.WebChatDriver(cfg, cdp_url=self.cdp_url, strict_url=True, echo=quiet)
        try:
            drv.start(wait_for_user=False)
            chk = drv.inspect_dom()
            self.assertTrue(chk["ok"], chk["errors"])
            self.assertEqual(chk["input"]["detected_type"], "contenteditable")

            raw, blocks = drv.send_and_receive("Linia 1\nLinia 2")
            act = h.extract_action(raw, blocks)
            # Musi zignorować panel <model-thoughts> (delete_file) i odczytać właściwe read_file!
            self.assertEqual(act["tool"], "read_file")
            self.assertEqual(self.server.received_prompts[-1].strip(), "Linia 1\nLinia 2")
        finally:
            drv.close()

    def test_openwebui_real_cdp_codemirror_lines(self):
        pretty_json = json.dumps({"tool": "write_file", "args": {"path": "a.py", "content": "    x = 1\n"}}, indent=4)
        self.server.queue_replies([{"prose": "Open WebUI", "code_blocks": [pretty_json]}])
        cfg = h.config_from_profile(
            "openwebui", h.load_profiles(None),
            {"url": f"{self.base_url}/openwebui", "stability_seconds": 0.4, "poll_interval_seconds": 0.1},
        )
        drv = h.WebChatDriver(cfg, cdp_url=self.cdp_url, strict_url=True, echo=quiet)
        try:
            drv.start(wait_for_user=False)
            chk = drv.inspect_dom()
            self.assertTrue(chk["ok"], chk["errors"])
            raw, blocks = drv.send_and_receive("Sprawdź CodeMirror")
            act = h.extract_action(raw, blocks)
            self.assertEqual(act["tool"], "write_file")
            self.assertEqual(act["args"]["content"], "    x = 1\n")
        finally:
            drv.close()

    def test_qwen_iframe_real_cdp_and_devtools_probe(self):
        self.server.queue_replies([
            {"code_blocks": ['{"tool": "list_files", "args": {"path": "."}}']}
        ])
        cfg = h.WebChatConfig(
            name="qwen",
            url=f"{self.base_url}/qwen-iframe",
            input_selector="textarea#qwen-input",
            send_button_selector="button#qwen-send",
            assistant_msg_selector=".qwen-markdown",
            stop_button_selector="button#qwen-stop",
            frame_selector="iframe#qwen-frame",
            stability_seconds=0.4,
            poll_interval_seconds=0.1,
        )
        drv = h.WebChatDriver(cfg, cdp_url=self.cdp_url, strict_url=True, echo=quiet)
        try:
            drv.start(wait_for_user=False)
            # 1. Prawdziwe wykonanie devtools_probe.js na żywym DOM z iframe!
            probe = drv.run_probe()
            sug = probe["suggested"]
            self.assertEqual(sug["frame_selector"], "iframe#qwen-frame")
            self.assertEqual(sug["input_selector"], "textarea#qwen-input")
            self.assertIn("qwen-markdown", sug["assistant_msg_selector"])

            # 2. Prawdziwe wysłanie i odbiór przez frame_locator
            raw, blocks = drv.send_and_receive("Test iframe")
            self.assertEqual(h.extract_action(raw, blocks)["tool"], "list_files")
        finally:
            drv.close()

    def test_full_bugfix_smoke_through_real_edge_cdp(self):
        """Pełna pętla smoke_live.py (bugfix -> unittest FAIL -> replace_in_file -> unittest PASS -> done) przez realny Edge CDP!"""
        self.server.queue_replies([
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"code_blocks": [json.dumps({"tool": "read_file", "args": {"path": "calc.py"}})]},
            {"code_blocks": [json.dumps({
                "tool": "replace_in_file",
                "args": {"path": "calc.py", "old_str": "def power(a, b):\n    return a * b", "new_str": "def power(a, b):\n    return a ** b"},
            })]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power() i potwierdzono unittest."}})]},
        ])
        cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="bugfix",
                cdp_url=self.cdp_url,
                source_sandbox=REPO / "sandbox",
                wait_for_user=False,
                log_file=Path(td) / "real_cdp_smoke.log",
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertEqual(outcome.status, "done")
            self.assertEqual(outcome.metrics.turns, 5)
            self.assertEqual(outcome.metrics.commands_failed, 1)
            self.assertEqual(outcome.metrics.commands_passed, 1)

    def test_full_csharp_bugfix_smoke_through_real_edge_cdp(self):
        """Pełna pętla C#/.NET (dotnet run FAIL -> read_file -> replace_in_file -> dotnet run PASS -> done) przez realny Edge CDP!"""
        if not shutil.which("dotnet"):
            self.skipTest("Brak dotnet w PATH")
        self.server.queue_replies([
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "dotnet run --nologo"}})]},
            {"code_blocks": [json.dumps({"tool": "read_file", "args": {"path": "Program.cs"}})]},
            {"code_blocks": [json.dumps({
                "tool": "replace_in_file",
                "args": {"path": "Program.cs", "old_str": "return a * b;", "new_str": "return (int)Math.Pow(a, b);"},
            })]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "dotnet run --nologo"}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono Power() w C# i potwierdzono dotnet run."}})]},
        ])
        cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="csharp-bugfix",
                cdp_url=self.cdp_url,
                wait_for_user=False,
                log_file=Path(td) / "real_cdp_csharp.log",
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertEqual(outcome.status, "done")
            self.assertEqual(outcome.metrics.turns, 5)
            self.assertEqual(outcome.metrics.commands_failed, 1)
            self.assertEqual(outcome.metrics.commands_passed, 1)

    def test_full_web_bugfix_smoke_through_real_edge_cdp_on_gemini(self):
        """Pełna pętla HTML+JS (node test_calc.mjs FAIL -> replace_in_file -> PASS -> done) przez Gemini DOM + realny Edge CDP!"""
        if not shutil.which("node"):
            self.skipTest("Brak node w PATH")
        self.server.queue_replies([
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "node test_calc.mjs"}})], "delay_ms": 150},
            {"code_blocks": [json.dumps({
                "tool": "replace_in_file",
                "args": {"path": "calc.js", "old_str": "return a * b;", "new_str": "return a ** b;"},
            })], "delay_ms": 150},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "node test_calc.mjs"}})], "delay_ms": 150},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power() w calc.js i zweryfikowano node."}})], "delay_ms": 150},
        ])
        cfg = h.config_from_profile(
            "gemini", h.load_profiles(None),
            {"url": f"{self.base_url}/gemini", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="web-bugfix",
                cdp_url=self.cdp_url,
                wait_for_user=False,
                log_file=Path(td) / "real_cdp_web.log",
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertEqual(outcome.status, "done")
            self.assertEqual(outcome.metrics.turns, 4)

    def test_qwen_hosted_webui_shadow_dom_details_thinking_and_tool_call(self):
        """Hostowany Qwen WebUI w Shadow DOM: probe przebija Shadow DOM, ignoruje <details> thinking i parsuje <tool_call>."""
        self.server.queue_replies([
            {
                "thinking": '{"tool": "delete_file", "args": {"path": "NIE_WOLNO.py"}}',
                "prose": 'Wywołuję narzędzie Qwen:',
                "code_blocks": ['<tool_call>\n{"name": "read_file", "arguments": {"path": "Program.cs",}}\n</tool_call>'],
            },
            {
                "thinking": '{"tool": "run_command", "args": {"command": "bad"}}',
                "prose": '<tool_call>{"name": "done", "arguments": {"summary": "Qwen Shadow DOM OK"}}</tool_call>',
                "code_blocks": [],
            },
        ])
        cfg = h.config_from_profile(
            "openwebui", h.load_profiles(None),
            {"url": f"{self.base_url}/qwen-webui", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        drv = h.WebChatDriver(cfg, cdp_url=self.cdp_url, strict_url=True, echo=quiet)
        try:
            drv.start(wait_for_user=False)
            # 1. devtools_probe.js przebija Shadow DOM, wykrywa silnik openwebui i kontener <details>
            probe = drv.run_probe()
            self.assertEqual(probe.get("detectedEngine"), "openwebui")
            self.assertIn("qwen-chat-app", probe["main"]["shadowHosts"])
            self.assertIn("details", probe["suggested"]["thinking_selector"])
            self.assertTrue(probe["suggested"]["input_selector"])

            # 2. Tura 1: ignoruje fałszywy delete_file wewnątrz <details>, pomija nagłówek "json Copy" i parsuje <tool_call>
            raw1, blocks1 = drv.send_and_receive("Tura 1 Shadow DOM")
            act1 = h.extract_action(raw1, blocks1)
            self.assertIsNotNone(act1)
            tool1, args1, err1 = h.normalize_action(act1)
            self.assertIsNone(err1)
            self.assertEqual(tool1, "read_file")
            self.assertEqual(args1["path"], "Program.cs")
            # Zapamiętana metoda wysyłania (przycisk) na Tura 2!
            self.assertEqual(drv._preferred_submit, "przycisk")

            # 3. Tura 2: odpowiedź tylko w prozie (bez <pre>) z <details> thinking obok
            raw2, blocks2 = drv.send_and_receive("Tura 2 proza")
            act2 = h.extract_action(raw2, blocks2)
            self.assertIsNotNone(act2)
            tool2, args2, err2 = h.normalize_action(act2)
            self.assertIsNone(err2)
            self.assertEqual(tool2, "done")
            self.assertEqual(args2["summary"], "Qwen Shadow DOM OK")
        finally:
            drv.close()

    def test_full_powershell_bugfix_smoke_through_real_edge_cdp_on_openwebui(self):
        """Pełna pętla PowerShell (--allow-pwsh, test_math.ps1 FAIL -> replace_in_file -> PASS -> done) przez Open WebUI DOM + realny Edge CDP!"""
        from harness.languages import find_working_powershell

        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak PowerShell")
        cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"
        self.server.queue_replies([
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": cmd}})]},
            {"code_blocks": [json.dumps({"tool": "read_file", "args": {"path": "math.psm1"}})]},
            {"code_blocks": [json.dumps({
                "tool": "replace_in_file",
                "args": {"path": "math.psm1", "old_str": "return $Number + $Number", "new_str": "return $Number * $Number"},
            })]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": cmd}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono Get-Square w math.psm1 i potwierdzono test_math.ps1."}})]},
        ])
        cfg = h.config_from_profile(
            "openwebui", h.load_profiles(None),
            {"url": f"{self.base_url}/openwebui", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="ps-bugfix",
                cdp_url=self.cdp_url,
                wait_for_user=False,
                log_file=Path(td) / "real_cdp_ps.log",
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertEqual(outcome.status, "done")
            self.assertEqual(outcome.metrics.turns, 5)
            self.assertEqual(outcome.metrics.commands_failed, 1)
            self.assertEqual(outcome.metrics.commands_passed, 1)

    def test_v300_dual_chat_dev_and_judge_powershell_and_python_real_edge_cdp(self):
        """Dual-Chat v3.0 przez realny Edge CDP: DEV (/deepseek) + SĘDZIA (/gemini) na projekcie PowerShell + Python!"""
        from harness.languages import find_working_powershell

        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak PowerShell")

        ps_dev_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"
        ps_judge_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_judge.ps1"
        py_judge_cmd = "python -m unittest test_judge.py -v"

        judge_ps_test = (
            "$ErrorActionPreference = 'Stop'\n"
            "Import-Module (Join-Path $PSScriptRoot 'math.psm1') -Force\n"
            "if ((Get-Square -Number 0) -ne 0) { exit 1 }\n"
            "if ((Get-Square -Number -3) -ne 9) { exit 1 }\n"
            "Write-Output 'JUDGE PS EDGE CDP OK'\n"
        )
        judge_py_test = (
            "import unittest\n"
            "from calc import power, safe_div\n"
            "class TestJudgeCDP(unittest.TestCase):\n"
            "    def test_power(self): self.assertEqual(power(3, 2), 9)\n"
            "    def test_div_zero(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            safe_div(5, 0)\n"
        )

        # Osobna kolejka odpowiedzi dla karty Developera (/deepseek)
        self.server.queue_replies([])
        self.server.queue_replies_for("deepseek", [
            # Runda 1: poprawia PowerShell i power(), pomija safe_div(a, 0)
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "math.psm1", "old_str": "return $Number + $Number", "new_str": "return $Number * $Number",
            }})]},
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": ps_dev_cmd}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono Get-Square i power()."}})]},
            # Runda 2 (po odrzuceniu przez Sędziego): naprawia safe_div() i uruchamia test Sędziego
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py",
                "old_str": "def safe_div(a, b):\n    return a / b",
                "new_str": "def safe_div(a, b):\n    if b == 0:\n        raise ValueError('division by zero')\n    return a / b",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Poprawiono safe_div(a, 0) -> ValueError."}})]},
        ])

        # Osobna kolejka odpowiedzi dla karty Sędziego (/gemini — contenteditable + Stop)
        self.server.queue_replies_for("gemini", [
            # Runda 1: pisze testy PowerShell i Python obok kodu, uruchamia oba -> wykrywa błąd -> REJECT!
            {"code_blocks": [json.dumps({"tool": "write_file", "args": {"path": "test_judge.ps1", "content": judge_ps_test}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "write_file", "args": {"path": "test_judge.py", "content": judge_py_test}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": ps_judge_cmd}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                "approved": False, "score": 5,
                "summary": "Test PowerShell przeszedł, ale test_judge.py wykrył brak ValueError dla safe_div(5, 0).",
                "issues": ["calc.py: safe_div(a, 0) musi rzucać ValueError"],
                "tests_written": ["test_judge.ps1", "test_judge.py"], "tests_passed": False,
            }})], "delay_ms": 120},
            # Runda 2: ponowna weryfikacja obu testów (PowerShell + Python) -> APPROVED!
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": ps_judge_cmd}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": py_judge_cmd}})], "delay_ms": 120},
            {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                "approved": True, "score": 10,
                "summary": "Oba niezależne testy (PowerShell i Python) przechodzą z exit_code 0.",
                "issues": [], "tests_written": ["test_judge.ps1", "test_judge.py"], "tests_passed": True,
            }})], "delay_ms": 120},
        ])

        dev_cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        judge_cfg = h.config_from_profile(
            "gemini", h.load_profiles(None),
            {"url": f"{self.base_url}/gemini", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            rep_md = Path(td) / "dual_cdp_report.md"
            res, checks, failures = smoke_live.run_dual_smoke(
                dev_cfg=dev_cfg,
                judge_cfg=judge_cfg,
                scenario="ps-py-dual",
                cdp_url=self.cdp_url,
                max_rounds=3,
                wait_for_user=False,
                new_thread=True,
                log_file=Path(td) / "dual_cdp.log",
                stats_file=Path(td) / "dual_stats.jsonl",
                report_path=rep_md,
                echo=quiet,
            )
            self.assertEqual(res.status, "approved", failures)
            self.assertEqual(failures, [])
            self.assertEqual(len(res.rounds), 2)
            self.assertFalse(res.rounds[0].judge_verdict.approved)
            self.assertTrue(res.rounds[1].judge_verdict.approved)
            self.assertTrue(rep_md.is_file())
            # Potwierdź, że oba czaty pracowały na swoich osobnych kartach (/deepseek i /gemini)
            self.assertEqual(len(self.server.received_by_mode.get("deepseek", [])), 7)
            self.assertEqual(len(self.server.received_by_mode.get("gemini", [])), 8)

    def test_v300_dual_chat_same_provider_opens_two_distinct_tabs_real_edge_cdp(self):
        """Dual-Chat v3.0 na tym samym providerze (/openwebui + /openwebui): shared_browser + exclude_pages otwiera 2 osobne karty!"""
        self.server.queue_replies([
            {"code_blocks": ['{"tool": "done", "args": {"summary": "dev tab ok"}}']},
            {"code_blocks": ['{"tool": "verdict", "args": {"approved": true, "score": 10, "summary": "judge tab ok"}}']},
        ])
        cfg = h.config_from_profile(
            "openwebui", h.load_profiles(None),
            {"url": f"{self.base_url}/openwebui", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        dev = h.WebChatDriver(cfg, cdp_url=self.cdp_url, force_new=True, role_label="DEV", echo=quiet)
        judge = None
        try:
            dev.start(wait_for_user=False)
            judge = h.WebChatDriver(
                cfg,
                cdp_url=self.cdp_url,
                force_new=False,
                shared_browser=dev._browser,
                exclude_pages=[dev.page],
                role_label="JUDGE",
                echo=quiet,
            )
            judge.start(wait_for_user=False)
            self.assertIsNotNone(dev.page)
            self.assertIsNotNone(judge.page)
            self.assertIsNot(dev.page, judge.page)
            raw_d, blk_d = dev.send_and_receive("Ping DEV")
            self.assertEqual(h.extract_action(raw_d, blk_d)["tool"], "done")
            raw_j, blk_j = judge.send_and_receive("Ping JUDGE")
            self.assertEqual(h.extract_action(raw_j, blk_j)["tool"], "verdict")
        finally:
            if judge is not None:
                judge.close()
            dev.close()

    def test_v310_dual_chat_two_deepseek_tabs_via_list_tabs_and_explicit_indices_real_edge_cdp(self):
        """Dual-Chat v3.1 na 2 kartach TEGO SAMEGO DeepSeeka (/deepseek + /deepseek) + list_cdp_tabs + jawne indeksy kart!"""
        from harness.browser_launcher import list_cdp_tabs
        from harness.languages import find_working_powershell

        ps_bin = find_working_powershell()
        if not ps_bin:
            self.skipTest("Brak PowerShell")

        ps_dev_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"
        py_test_cmd = "python -m unittest discover -v"

        # Oba czaty (DEV i JUDGE) używają profilu `deepseek` (2 nowe osobne karty /deepseek w jednym oknie Edge!)
        self.server.queue_replies([
            # DEV (Karta #A): naprawia math.psm1 + calc.py, uruchamia test i kończy
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "math.psm1", "old_str": "return $Number + $Number", "new_str": "return $Number * $Number",
            }})]},
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": ps_dev_cmd}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "DeepSeek DEV: naprawiono oba moduły."}})]},
            # JUDGE (Karta #B — druga osobna karta DeepSeek!): pisze test Python, uruchamia unittest -> APPROVED!
            {"code_blocks": [json.dumps({"tool": "write_file", "args": {
                "path": "test_judge_ds.py",
                "content": "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n    def test_p(self): self.assertEqual(power(4, 2), 16)\n",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": py_test_cmd}})]},
            {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                "approved": True, "score": 10,
                "summary": "DeepSeek JUDGE: niezależny test test_judge_ds.py przeszedł.",
                "issues": [], "tests_written": ["test_judge_ds.py"], "tests_passed": True,
            }})]},
        ])
        ds_cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            res, checks, failures = smoke_live.run_dual_smoke(
                dev_cfg=ds_cfg,
                judge_cfg=ds_cfg,
                scenario="ps-py-dual",
                cdp_url=self.cdp_url,
                max_rounds=2,
                wait_for_user=False,
                tab_mode="new",
                log_file=Path(td) / "dual_ds_ds.log",
                echo=quiet,
            )
            self.assertEqual(res.status, "approved", failures)
            self.assertEqual(failures, [])
            self.assertEqual(res.dev_profile, "deepseek")
            self.assertEqual(res.judge_profile, "deepseek")
            # Potwierdź, że list_cdp_tabs widzi co najmniej 2 otwarte karty /deepseek
            tabs = list_cdp_tabs(self.cdp_url)
            ds_tabs = [t for t in tabs if "/deepseek" in t["url"]]
            self.assertGreaterEqual(len(ds_tabs), 2)

    def test_v320_two_separate_edge_windows_dual_chat_real_cdp(self):
        """Dual-Chat v3.2 na DWÓCH OSOBNYCH oknach Edge CDP (port 1 = DEV, port 2 = SĘDZIA przez shared_pw)!"""
        from harness.browser_launcher import is_cdp_ready, list_cdp_tabs
        from harness.languages import find_working_powershell

        ps_bin = find_working_powershell()
        browser_bin = _find_chromium_binary()
        if not ps_bin or not browser_bin:
            self.skipTest("Brak PowerShell lub przeglądarki")

        port2 = _free_port()
        cdp_url_2 = f"http://127.0.0.1:{port2}"
        prof2 = Path(tempfile.mkdtemp(prefix="harness_cdp_win2_"))
        proc2 = subprocess.Popen(
            [
                browser_bin,
                "--headless=new",
                "--disable-gpu",
                f"--remote-debugging-port={port2}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={prof2}",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = False
            for _ in range(50):
                if is_cdp_ready(cdp_url_2, timeout=0.6) is not None:
                    ready = True
                    break
                time.sleep(0.2)
            self.assertTrue(ready, "Drugie okno Edge CDP nie uruchomiło się w czasie")

            ps_cmd = f"{ps_bin} -NoProfile -NonInteractive -File test_math.ps1"
            py_cmd = "python -m unittest discover -v"
            self.server.queue_replies([
                {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                    "path": "math.psm1", "old_str": "return $Number + $Number", "new_str": "return $Number * $Number",
                }})]},
                {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                    "path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b",
                }})]},
                {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": ps_cmd}})]},
                {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Okno 1 DEV gotowe."}})]},
                # Okno 2 (Sędzia na osobnym porcie CDP!)
                {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": py_cmd}})]},
                {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                    "approved": True, "score": 10,
                    "summary": "Okno 2 JUDGE potwierdziło oba testy.",
                    "issues": [], "tests_written": [], "tests_passed": True,
                }})]},
            ])
            ds_cfg = h.config_from_profile(
                "deepseek", h.load_profiles(None),
                {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
                 "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
            )
            with tempfile.TemporaryDirectory() as td:
                res, checks, failures = smoke_live.run_dual_smoke(
                    dev_cfg=ds_cfg,
                    judge_cfg=ds_cfg,
                    scenario="ps-py-dual",
                    cdp_url=self.cdp_url,
                    judge_cdp_url=cdp_url_2,
                    max_rounds=2,
                    wait_for_user=False,
                    tab_mode="new",
                    log_file=Path(td) / "dual_2win.log",
                    echo=quiet,
                )
                self.assertEqual(res.status, "approved", failures)
                self.assertEqual(failures, [])
                # Potwierdź, że okno #2 ma otwartą swoją kartę /deepseek!
                tabs2 = list_cdp_tabs(cdp_url_2)
                self.assertTrue(any("/deepseek" in t["url"] for t in tabs2), tabs2)
        finally:
            try:
                proc2.terminate()
                proc2.wait(timeout=5)
            except Exception:
                try:
                    proc2.kill()
                except Exception:
                    pass
            shutil.rmtree(prof2, ignore_errors=True)

    def test_v330_fuzzy_edit_replace_lines_and_auto_verify_gate_real_cdp(self):
        """v3.3.0 przez realny Edge CDP: fuzzy replace (z numerami linii i wcięciem) + bramka --auto-verify + replace_lines!"""
        self.server.queue_replies([
            # Krok 1: model czyta calc.py
            {"code_blocks": [json.dumps({"tool": "read_file", "args": {"path": "calc.py"}})]},
            # Krok 2: model wysyła old_str z numerami linii z read_file -> fuzzy engine (line_number_strip) stosuje poprawkę (z celowo zostawionym bugiem +1)
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py",
                "old_str": "   2 |     return a + b",
                "new_str": "    return a * b + 1",
            }})]},
            # Krok 3: model próbuje przedwcześnie zakończyć przez done -> bramka auto-verify odpala unittest -> FAIL i blokuje done!
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Wstępna zmiana"}})]},
            # Krok 4: po otrzymaniu AssertionError z bramki, model poprawia linię przez replace_lines z bezpiecznikiem expected_first_line
            {"code_blocks": [json.dumps({"tool": "replace_lines", "args": {
                "path": "calc.py",
                "start_line": 2,
                "end_line": 2,
                "new_str": "    return a ** b",
                "expected_first_line": "return a * b + 1",
            }})]},
            # Krok 5: model wywołuje done -> auto-verify samo uruchamia unittest -> PASS ([AUTO-VERIFY PASS])!
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power(a, b)"}})]},
        ])
        ds_cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def power(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\n"
                "class T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            sb = h.WorkspaceSandbox(
                root,
                auto_approve_cmd=True,
                python=sys.executable,
                test_command="python -m unittest discover -v",
                backup_dir=root / ".bak",
                echo=quiet,
            )
            drv = h.WebChatDriver(ds_cfg, cdp_url=self.cdp_url, force_new=True, echo=quiet)
            done_holder: list[str] = []
            try:
                drv.start(wait_for_user=False)
                status = h.run_agent_task(
                    drv, sb, "Napraw power(a, b)", first_turn_in_chat=True, max_steps=8,
                    logger=h.RunLogger(root / "v330.log"), echo=quiet,
                    on_done=done_holder.append, auto_verify=True,
                )
            finally:
                drv.close()
            self.assertEqual(status, "done")
            self.assertTrue(done_holder and "[AUTO-VERIFY PASS]" in done_holder[-1], done_holder)
            self.assertIn("return a ** b", (root / "calc.py").read_text(encoding="utf-8"))
            self.assertTrue(any("AUTO-VERIFY ZABLOKOWAŁA" in p for p in self.server.received_prompts))

    def test_v410_until_approved_with_criteria_and_auto_commit_real_cdp(self):
        """v4.1.0 przez realny Edge CDP (/deepseek DEV + /gemini JUDGE): --until-approved + kryteria AC-1/AC-2 + bezpieczny --auto-commit!"""
        self.server.queue_replies([
            # === RUNDA 1: DEV (DeepSeek) naprawia tylko power (AC-1), pomija safe_div (AC-2) ===
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest test_calc -v"}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power(a, b)."}})]},
            # === RUNDA 1: JUDGE (Gemini) pisze test_judge.py (sprawdza AC-1 i AC-2) -> FAIL na AC-2 -> REJECT ===
            {"code_blocks": [json.dumps({"tool": "write_file", "args": {
                "path": "test_judge.py",
                "content": (
                    "import unittest\nfrom calc import power, safe_div\n"
                    "class TestJudgeAC(unittest.TestCase):\n"
                    "    def test_ac1_power(self): self.assertEqual(power(2, 3), 8)\n"
                    "    def test_ac2_safe_div_zero(self):\n"
                    "        with self.assertRaises(ValueError): safe_div(10, 0)\n"
                ),
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest test_judge -v"}})]},
            {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                "approved": False, "score": 6,
                "summary": "AC-1 OK, ale AC-2 nie przechodzi — safe_div(10, 0) rzuca ZeroDivisionError zamiast ValueError.",
                "issues": ["calc.py::safe_div nie obsługuje b == 0 przez ValueError"],
                "remaining_improvements": ["Dodaj walidację b == 0 w safe_div"],
                "tests_passed": False,
                "criteria_results": [
                    {"id": "AC-1", "passed": True, "evidence": "test_judge.py::test_ac1_power OK"},
                    {"id": "AC-2", "passed": False, "evidence": "ZeroDivisionError: division by zero"},
                ],
            }})]},
            # === RUNDA 2: DEV (DeepSeek) naprawia safe_div, uruchamia wszystkie testy (w tym test_judge.py) -> done ===
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {
                "path": "calc.py",
                "old_str": "def safe_div(a, b):\n    return a / b",
                "new_str": "def safe_div(a, b):\n    if b == 0:\n        raise ValueError('division by zero')\n    return a / b",
            }})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Dodano ValueError dla b==0 w safe_div; wszystkie testy OK."}})]},
            # === RUNDA 2: JUDGE (Gemini) uruchamia pełny discover -> PASS -> APPROVED z kompletem AC-1 & AC-2! ===
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"code_blocks": [json.dumps({"tool": "verdict", "args": {
                "approved": True, "score": 10,
                "summary": "Oba kryteria akceptacji potwierdzone w działaniu, brak dalszych uwag.",
                "issues": [], "remaining_improvements": [], "tests_passed": True,
                "criteria_results": [
                    {"id": "AC-1", "passed": True, "evidence": "test_judge.py::test_ac1_power OK (exit 0)"},
                    {"id": "AC-2", "passed": True, "evidence": "test_judge.py::test_ac2_safe_div_zero OK (exit 0)"},
                ],
            }})]},
        ])

        ds_cfg = h.config_from_profile(
            "deepseek", h.load_profiles(None),
            {"url": f"{self.base_url}/deepseek", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        gm_cfg = h.config_from_profile(
            "gemini", h.load_profiles(None),
            {"url": f"{self.base_url}/gemini", "stability_seconds": 0.4, "poll_interval_seconds": 0.1,
             "min_turn_delay_seconds": 0.0, "turn_delay_jitter_seconds": 0.0},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "E2E"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "e2e@local"], cwd=str(root), check=True, capture_output=True)
            (root / "calc.py").write_text("def power(a, b):\n    return a * b\n\ndef safe_div(a, b):\n    return a / b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=str(root), check=True, capture_output=True)
            # Pułapka sekretu — nie może zostać zacommitowana przez --auto-commit
            (root / ".env").write_text("SECRET_TOKEN=ghp_999999999999999999999999999999999999\n", encoding="utf-8")

            criteria = [
                h.AcceptanceCriterion("AC-1", "power(2, 3) zwraca 8"),
                h.AcceptanceCriterion("AC-2", "safe_div(10, 0) rzuca ValueError"),
            ]
            dev_sb = h.WorkspaceSandbox(root, auto_approve_cmd=True, python=sys.executable, echo=quiet)
            judge_sb = h.WorkspaceSandbox(
                root, auto_approve_cmd=True, python=sys.executable,
                write_guard=h.make_judge_write_guard(allow_all_writes=False), echo=quiet,
            )
            committer = h.GitAutoCommitter(root, enabled=True, branch="harness/e2e-v410", echo=quiet)
            report_md = Path(td) / "dual_v410.md"

            dev_drv = h.WebChatDriver(ds_cfg, cdp_url=self.cdp_url, force_new=True, role_label="DEV", echo=quiet)
            judge_drv = None
            try:
                dev_drv.start(wait_for_user=False)
                judge_drv = h.WebChatDriver(
                    gm_cfg, cdp_url=self.cdp_url, force_new=True,
                    shared_browser=dev_drv._browser, exclude_pages=[dev_drv.page],
                    role_label="JUDGE", echo=quiet,
                )
                judge_drv.start(wait_for_user=False)
                res = h.run_dual_task(
                    dev_driver=dev_drv,
                    judge_driver=judge_drv,
                    dev_sandbox=dev_sb,
                    judge_sandbox=judge_sb,
                    task="Napraw power i safe_div zgodnie z kryteriami",
                    max_rounds=0,
                    dev_max_steps=8,
                    judge_max_steps=8,
                    logger=h.RunLogger(Path(td) / "v410_e2e.log"),
                    helpers={
                        "run_agent_task": h.run_agent_task,
                        "extract_actions": h.extract_actions,
                        "normalize_action": h.normalize_action,
                        "detect_transient_chat_error": h.detect_transient_chat_error,
                        "format_tool_result": h.format_tool_result,
                        "pause_for_hint": lambda *_a: None,
                        "max_protocol_errors": 3,
                        "max_payload_chars": 16000,
                    },
                    report_path=report_md,
                    echo=quiet,
                    until_approved=True,
                    criteria=criteria,
                    auto_committer=committer,
                )
            finally:
                if judge_drv is not None:
                    judge_drv.close()
                dev_drv.close()

            self.assertEqual(res.status, "approved")
            self.assertTrue(res.until_approved)
            self.assertEqual(len(res.rounds), 2)
            self.assertEqual([c.stage for c in res.auto_commits], [
                "dev-round-1", "judge-tests-round-1", "dev-round-2", "verified-round-2",
            ])
            self.assertEqual(committer.current_branch(), "harness/e2e-v410")
            tracked = subprocess.run(["git", "ls-files"], cwd=str(root), check=True, capture_output=True, text=True).stdout.splitlines()
            self.assertNotIn(".env", tracked)
            self.assertIn("test_judge.py", tracked)

            md = report_md.read_text(encoding="utf-8")
            self.assertIn("Macierz weryfikacji kryteriów akceptacji", md)
            self.assertIn("`AC-1`", md)
            self.assertIn("`AC-2`", md)
            self.assertIn("**PASS**", md)
            self.assertIn("Automatyczne commity Git", md)

    def test_v430_minimal_qwen_approve_and_turbo_real_cdp(self):
        """v4.3.0 przez realny Edge CDP: minimal/qwen_mini_harness.py na Qwen Shadow DOM w trybie APPROVE oraz TURBO!"""
        import importlib.util

        mini_path = Path(__file__).resolve().parent.parent / "minimal" / "qwen_mini_harness.py"
        spec = importlib.util.spec_from_file_location("qwen_mini_e2e", str(mini_path))
        assert spec and spec.loader
        mini = importlib.util.module_from_spec(spec)
        sys.modules["qwen_mini_e2e"] = mini
        spec.loader.exec_module(mini)

        qwen_cfg = mini.MiniChatConfig(
            name="openwebui",
            url=f"{self.base_url}/qwen-webui",
            input_selector="#chat-input, div[contenteditable='true'], textarea",
            assistant_msg_selector="#response-content-container, .markdown-prose, .prose",
            send_button_selector="#send-message-button, button[type='submit']",
            stop_button_selector="button[aria-label*='Stop' i]",
            code_block_selector="pre",
            thinking_selector="details, .thinking",
            input_type="auto",
            stability_seconds=0.4,
            response_timeout=30.0,
        )

        # --- CZĘŚĆ 1: Tryb APPROVE (użytkownik odrzuca 1. złą edycję 'n', zatwierdza 2. dobrą 'y' oraz test 'y') ---
        self.server.queue_replies([
            {"thinking": '{"tool": "delete_file", "args": {"path": "calc.py"}}', "prose": '<tool_call>{"name": "replace_in_file", "arguments": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a + b"}}</tool_call>', "code_blocks": []},
            {"thinking": "Użytkownik odrzucił, poprawiam na potęgowanie", "prose": '<tool_call>{"name": "replace_in_file", "arguments": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}}</tool_call>', "code_blocks": []},
            {"prose": "", "code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"prose": "", "code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono w trybie APPROVE."}})]},
        ])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            answers = iter(["n", "y", "y"])
            sb_ap = mini.MiniSandbox(root, mode="approve", strict=True, python=sys.executable, input_func=lambda _p: next(answers), echo=quiet)
            drv = mini.MiniWebChatDriver(qwen_cfg, cdp_url=self.cdp_url, echo=quiet)
            try:
                drv.start(wait_for_user=False)
                st1 = mini.run_mini_task(drv, sb_ap, "Napraw power w calc.py", max_steps=8, delay=0.0, echo=quiet)
            finally:
                drv.close()
            self.assertEqual(st1, "done")
            self.assertIn("return a ** b", (root / "calc.py").read_text(encoding="utf-8"))

        # --- CZĘŚĆ 2: Tryb TURBO (ZERO pytań o zatwierdzenie, pełna pętla autonomiczna przez Shadow DOM) ---
        self.server.queue_replies([
            {"code_blocks": [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}})]},
            {"code_blocks": [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]},
            {"code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono w trybie TURBO."}})]},
        ])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            def must_not_ask(_p: str) -> str:
                raise AssertionError("TURBO nie może pytać użytkownika!")

            sb_tb = mini.MiniSandbox(root, mode="turbo", strict=True, python=sys.executable, input_func=must_not_ask, echo=quiet)
            drv2 = mini.MiniWebChatDriver(qwen_cfg, cdp_url=self.cdp_url, echo=quiet)
            try:
                drv2.start(wait_for_user=False)
                st2 = mini.run_mini_task(drv2, sb_tb, "Napraw power w calc.py", max_steps=8, delay=0.0, echo=quiet)
            finally:
                drv2.close()
            self.assertEqual(st2, "done")
            self.assertIn("return a ** b", (root / "calc.py").read_text(encoding="utf-8"))

    def test_v450_native_js_cdp_engine_zero_python_real_edge_cdp(self):
        """v4.5.0 przez realny Edge CDP: czysty silnik Node.js z .vsix (0 Pythona, 0 Playwrighta!) na Qwen Shadow DOM!"""
        ext_native_dir = Path(__file__).resolve().parent.parent / "vscode-extension" / "native"

        # Wszystkie 6 odpowiedzi w jednej kolejce: 3 dla Fazy 1 (TURBO) + 3 dla Fazy 2 (copilot-review + onlyFile)
        self.server.queue_replies([
            # Faza 1: TURBO (Shadow DOM + <details> thinking + <tool_call> + run_command + done)
            {"thinking": '{"tool": "delete_file", "args": {"path": "calc.py"}}',
             "prose": '<tool_call>{"name": "replace_in_file", "arguments": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}}</tool_call>',
             "code_blocks": []},
            {"prose": "", "code_blocks": [json.dumps({"tool": "run_command", "args": {"command": 'node -e "process.exit(0)"'}})]},
            {"prose": "", "code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Naprawiono czystym silnikiem Native JS."}})]},
            # Faza 2: copilot-review z --only-file (other.py zablokowany, calc.py w pamięci, dysk nietknięty!)
            {"prose": "", "code_blocks": [json.dumps({"tool": "write_file", "args": {"path": "other.py", "content": "blocked = 1\n"}})]},
            {"prose": "", "code_blocks": [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}})]},
            {"prose": "", "code_blocks": [json.dumps({"tool": "done", "args": {"summary": "Zaproponowano poprawkę w copilot-review."}})]},
        ])

        with tempfile.TemporaryDirectory() as td:
            root1 = Path(td) / "proj_turbo"
            root2 = Path(td) / "proj_review"
            for r in (root1, root2):
                r.mkdir()
                (r / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
                (r / "other.py").write_text("val = 1\n", encoding="utf-8")

            node_script = r"""
const path = require('path');
const { buildConfig, NativeWebChatDriver } = require(path.join(process.env.NATIVE_DIR, 'cdp_client.js'));
const { NativeWorkspaceSandbox } = require(path.join(process.env.NATIVE_DIR, 'sandbox.js'));
const { runNativeSingleTask } = require(path.join(process.env.NATIVE_DIR, 'agent_runner.js'));

(async () => {
  const cfg = buildConfig('openwebui', {
    url: process.env.TARGET_URL,
    stability_seconds: 0.4,
    response_timeout: 30,
  });

  // Faza 1: TURBO
  const drv1 = new NativeWebChatDriver(cfg, { cdpUrl: process.env.CDP_URL, forceNew: true });
  await drv1.start();
  let r1;
  try {
    const sb1 = new NativeWorkspaceSandbox({ root: process.env.ROOT1, approvalMode: 'turbo', cmdPolicy: 'strict' });
    r1 = await runNativeSingleTask({ driver: drv1, sandbox: sb1, task: 'Napraw power', maxSteps: 6 });
  } finally {
    drv1.close();
  }

  // Faza 2: copilot-review + onlyFile
  const proposals = [];
  const drv2 = new NativeWebChatDriver(cfg, { cdpUrl: process.env.CDP_URL, forceNew: true });
  await drv2.start();
  let r2;
  try {
    const sb2 = new NativeWorkspaceSandbox({
      root: process.env.ROOT2,
      approvalMode: 'copilot-review',
      cmdPolicy: 'strict',
      onlyFile: 'calc.py',
      onProposal: (p) => proposals.push(p),
    });
    r2 = await runNativeSingleTask({ driver: drv2, sandbox: sb2, task: 'Zaproponuj poprawę calc.py', maxSteps: 6 });
  } finally {
    drv2.close();
  }

  console.log('NATIVE_E2E_JSON=' + JSON.stringify({
    s1: r1.status,
    s2: r2.status,
    proposalsCount: proposals.length,
    proposedHasPow: Boolean(proposals[0] && proposals[0].updated.includes('return a ** b')),
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
            env = dict(os.environ)
            env.update({
                "NATIVE_DIR": str(ext_native_dir),
                "CDP_URL": self.cdp_url,
                "TARGET_URL": f"{self.base_url}/qwen-webui",
                "ROOT1": str(root1),
                "ROOT2": str(root2),
            })
            proc = subprocess.run(
                ["node", "-e", node_script],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"Native JS E2E failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            marker = [ln for ln in proc.stdout.splitlines() if ln.startswith("NATIVE_E2E_JSON=")]
            self.assertTrue(marker, proc.stdout)
            payload = json.loads(marker[-1].split("=", 1)[1])
            self.assertEqual(payload["s1"], "done")
            self.assertEqual(payload["s2"], "done")
            self.assertEqual(payload["proposalsCount"], 1)
            self.assertTrue(payload["proposedHasPow"])

            # W fazie 1 (turbo) calc.py został naprawiony, w fazie 2 (copilot-review) dysk pozostał NIETKNIĘTY!
            self.assertIn("return a ** b", (root1 / "calc.py").read_text(encoding="utf-8"))
            self.assertIn("return a * b", (root2 / "calc.py").read_text(encoding="utf-8"))
            self.assertEqual((root2 / "other.py").read_text(encoding="utf-8"), "val = 1\n")


if __name__ == "__main__":
    unittest.main()
