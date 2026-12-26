"""Testy jednostkowe i opcjonalny realny test Edge CDP dla gałęzi minimal-qwen (`qwen_harness.py`)."""

from __future__ import annotations

import ast
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import qwen_harness as qh


class _FakePage:
    def __init__(self, url: str, title: str = "", visible_score: int = 0) -> None:
        self.url = url
        self._title = title
        self._score = visible_score

    def title(self) -> str:
        return self._title

    def evaluate(self, _expr: str) -> int:
        return self._score


class _ScriptedDriver:
    def __init__(self, replies: list[tuple[str, list[str]]]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.page = _FakePage("https://chat.local/chat/1")

    def send_and_receive(self, prompt: str) -> tuple[str, list[str]]:
        self.prompts.append(prompt)
        if not self._replies:
            raise AssertionError("Brak zakolejkowanych odpowiedzi")
        return self._replies.pop(0)

    def list_tabs(self) -> list[dict[str, str]]:
        return [{"index": "1", "url": self.page.url, "title": "Qwen 3.8"}]


class TestMinimalQwenPurePython(unittest.TestCase):
    def test_single_file_ast_compliance_zero_bloat(self) -> None:
        """Jedyny import zewnętrzny to playwright; 0 eval/exec/pickle; plik prosty i zwięzły."""
        src = (REPO_ROOT / "qwen_harness.py").read_text(encoding="utf-8")
        self.assertLess(len(src.splitlines()), 820, "Wersja minimalna powinna pozostać zwięzła (<820 linii) do szybkiego audytu!")
        report, ok = qh.run_self_audit(REPO_ROOT / "qwen_harness.py")
        self.assertTrue(ok, report)
        self.assertIn("WERDYKT:         PASS", report)
        self.assertIn("playwright", report)
        tree = ast.parse(src)
        stdlib = set(sys.stdlib_module_names)
        third_party: set[str] = set()
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module.split(".")[0]]
            for m in mods:
                if m not in stdlib:
                    third_party.add(m)
        self.assertEqual(third_party, {"playwright"})
        for bad in ("eval(", "exec(", "pickle.load"):
            self.assertNotIn(bad, src)

    def test_loopback_cdp_and_tab_selection_modes(self) -> None:
        qh.assert_loopback_cdp("http://127.0.0.1:9222")
        qh.assert_loopback_cdp("http://localhost:9222")
        with self.assertRaises(PermissionError):
            qh.assert_loopback_cdp("http://10.0.0.5:9222")

        p_other = _FakePage("https://intranet.local/home", "Intranet", visible_score=0)
        p_qwen1 = _FakePage("https://chat.local/chat/111", "Qwen Old", visible_score=0)
        p_qwen2 = _FakePage("https://sub.chat.local/chat/222", "Qwen Active", visible_score=3)
        p_internal = _FakePage("devtools://devtools/bundled/inspector.html", "DevTools", visible_score=3)
        pages = [p_internal, p_other, p_qwen1, p_qwen2]

        # 1) Dopasowanie po domenie wybiera najbardziej aktywną kartę tej domeny (w tym subdomenę!)
        self.assertIs(qh.select_open_page(pages, domain="chat.local", echo=lambda *_: None), p_qwen2)
        # 2) Dopasowanie po dokładnym URL wątku
        self.assertIs(qh.select_open_page(pages, url="https://chat.local/chat/111", echo=lambda *_: None), p_qwen1)
        # 3) Jawny numer karty --tab 1 (pomija devtools://)
        self.assertIs(qh.select_open_page(pages, tab_index=1, echo=lambda *_: None), p_other)
        # 4) Interaktywne --pick-tab
        picked = qh.select_open_page(pages, domain="chat.local", pick_tab=True, input_func=lambda _p: "1", echo=lambda *_: None)
        self.assertIs(picked, p_qwen1)
        # 5) Tryb --active (aktualnie aktywna karta)
        self.assertIs(qh.select_open_page(pages, active_only=True, echo=lambda *_: None), p_qwen2)

    def test_sandbox_security_strict_pwsh_only_file_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_bytes(b"x = 1\r\n")
            (root / "other.py").write_text("y = 2\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=123456789012345\n", encoding="utf-8")
            (root / "check.ps1").write_text("Write-Output 'OK'\n", encoding="utf-8")

            asks: list[str] = []
            sb = qh.WorkspaceSandbox(
                root, mode="turbo", strict=True, allow_pwsh=True, only_file="app.py",
                backup_dir=root / ".bak",
                input_func=lambda p: (asks.append(p) or "n"),
                echo=lambda *_: None,
            )
            # Blokady ścieżek
            for bad in ("../out.txt", "C:\\Windows\\win.ini", "/etc/passwd", "CON.txt", "app.py:ads", ".env", "priv.key"):
                with self.assertRaises(PermissionError):
                    sb.safe_path(bad)
            # Blokady komend
            for bad_cmd in ("python a.py & calc", "cd ..", "echo %USERPROFILE%", "curl https://x", "git push origin main", "powershell -NoProfile -NonInteractive -EncodedCommand AAAA"):
                with self.assertRaises(PermissionError):
                    sb.validate_command(bad_cmd)

            # Twarda reguła: PowerShell w --strict ZAWSZE pyta ręcznie mimo trybu TURBO!
            res_ps = sb.run_command("powershell -NoProfile -NonInteractive -File check.ps1")
            self.assertFalse(res_ps["ok"])
            self.assertEqual(len(asks), 1)
            self.assertIn("STRICT", asks[0])

            # --only-file blokuje zapis w other.py, ale pozwala edytować app.py (z CRLF + /undo!)
            self.assertFalse(sb.write_file("other.py", "blocked")["ok"])
            ok_edit = sb.replace_in_file("app.py", "   1 | x = 1", "x = 99")
            self.assertTrue(ok_edit["ok"])
            self.assertEqual((root / "app.py").read_bytes(), b"x = 99\r\n")

            msg_undo = sb.undo_last()
            self.assertIn("Przywrócono", msg_undo)
            self.assertEqual((root / "app.py").read_bytes(), b"x = 1\r\n")

            # Redakcja sekretów (token składany dynamicznie)
            tok = "ghp_" + ("123456" * 5)
            self.assertIn("[REDACTED", qh.redact_secrets(f"token={tok}"))

    def test_extract_action_qwen_tool_call_and_think_strip(self) -> None:
        raw = (
            '<think>{"tool": "write_file", "args": {"path": "bad.py", "content": "x"}}</think>\n'
            '<tool_call>\n{"name": "replace_in_file", "arguments": {"path": "a.py", "old_str": "x = 1", "new_str": "x = 2",}}\n</tool_call>'
        )
        act = qh.extract_action(raw, [])
        self.assertIsNotNone(act)
        self.assertEqual(act["tool"], "replace_in_file")
        self.assertEqual(act["args"]["new_str"], "x = 2")

    def test_continuous_improvement_loop_runs_multiple_rounds_until_no_more_improvements(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                encoding="utf-8",
            )
            sb = qh.WorkspaceSandbox(root, mode="turbo", strict=True, python_exe=sys.executable, backup_dir=root / ".bak", echo=lambda *_: None)
            drv = _ScriptedDriver([
                # Runda 1: naprawia błąd i zwraca done (no_more_improvements=False -> przechodzi do rundy 2!)
                ("", [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "return a * b", "new_str": "return a ** b"}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "Naprawiono power.", "no_more_improvements": False}})]),
                # Runda 2 (ulepszanie): dodaje docstring i testuje -> ustawia no_more_improvements=True -> koniec!
                ("", [json.dumps({"tool": "replace_in_file", "args": {"path": "calc.py", "old_str": "def power(a, b):", "new_str": 'def power(a: int, b: int) -> int:\n    """Podnosi a do potęgi b."""'}})]),
                ("", [json.dumps({"tool": "run_command", "args": {"command": "python -m unittest discover -v"}})]),
                ("", [json.dumps({"tool": "done", "args": {"summary": "Dodano typy i docstring; testy OK.", "no_more_improvements": True}})]),
            ])
            res = qh.run_task_with_continuous_loop(
                drv, sb, "Napraw power w calc.py",
                first_turn_in_chat=True, continuous_loop=True, max_improve_rounds=4,
                max_steps=8, delay=0.0, test_cmd="python -m unittest discover -v", echo=lambda *_: None,
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["rounds"], 2)
            self.assertTrue(res["no_more"])
            txt = (root / "calc.py").read_text(encoding="utf-8")
            self.assertIn("return a ** b", txt)
            self.assertIn("Podnosi a do potęgi b", txt)

    def test_config_roundtrip_and_slash_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "config.json"
            cfg = qh.load_config(REPO_ROOT / "config.json")
            self.assertEqual(cfg.domain, "chat.local")
            cfg.domain = "ai.local"
            qh.save_config(cfg_p, cfg)
            reloaded = qh.load_config(cfg_p)
            self.assertEqual(reloaded.domain, "ai.local")

            sb = qh.WorkspaceSandbox(root, mode="approve", strict=True, backup_dir=root / ".bak", echo=lambda *_: None)
            drv = _ScriptedDriver([])
            test_box = [""]
            out: list[str] = []
            self.assertTrue(qh.handle_slash("/turbo", sb, reloaded, drv, test_box, out.append))
            self.assertEqual(sb.mode, "turbo")
            self.assertTrue(qh.handle_slash("/loop 5", sb, reloaded, drv, test_box, out.append))
            self.assertTrue(reloaded.continuous_loop)
            self.assertEqual(reloaded.max_improve_rounds, 5)
            self.assertTrue(qh.handle_slash("/test pytest -q", sb, reloaded, drv, test_box, out.append))
            self.assertEqual(test_box[0], "pytest -q")


def _find_edge() -> str | None:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(p).is_file():
            return p
    return None


@unittest.skipUnless(os.environ.get("HARNESS_REAL_CDP_TESTS") == "1", "Ustaw HARNESS_REAL_CDP_TESTS=1 dla realnego testu Edge CDP")
class TestMinimalQwenRealEdgeCDP(unittest.TestCase):
    def test_real_edge_cdp_shadow_dom_probe_and_continuous_loop(self) -> None:
        edge = _find_edge()
        if not edge:
            self.skipTest("Brak Microsoft Edge")

        replies = [
            '<think>{"tool":"write_file","args":{"path":"bad.py","content":"x"}}</think><tool_call>{"name":"replace_in_file","arguments":{"path":"calc.py","old_str":"return a * b","new_str":"return a ** b"}}</tool_call>',
            '```json\n{"tool":"run_command","args":{"command":"python -m unittest discover -v"}}\n```',
            '```json\n{"tool":"done","args":{"summary":"Naprawiono power.","no_more_improvements":true}}\n```',
        ]
        html = """<!doctype html><html><head><title>Qwen 3.8 WebUI</title></head><body>
        <div id="host"></div>
        <script>
          const root = document.getElementById('host').attachShadow({mode:'open'});
          root.innerHTML = `<div id="msgs"></div><textarea id="chat-input"></textarea><button id="send-btn" type="submit">Send</button>`;
          const msgs = root.getElementById('msgs');
          const inp = root.getElementById('chat-input');
          async function send() {
            const txt = inp.value.trim();
            if (!txt) return;
            inp.value = '';
            const r = await fetch('/api/reply', {method:'POST', body: txt});
            const j = await r.json();
            const d = document.createElement('div');
            d.className = 'markdown-body';
            const pre = document.createElement('pre');
            pre.textContent = j.reply;
            d.appendChild(pre);
            msgs.appendChild(d);
          }
          inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
          root.getElementById('send-btn').addEventListener('click', send);
        </script></body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a): pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(n)
                ans = replies.pop(0) if replies else '{"tool":"done","args":{"summary":"OK","no_more_improvements":true}}'
                body = json.dumps({"reply": ans}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port_http = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port_cdp = s.getsockname()[1]

        prof_dir = Path(tempfile.mkdtemp(prefix="qwen_min_cdp_"))
        proc = subprocess.Popen(
            [
                edge, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                f"--remote-debugging-port={port_cdp}", "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={prof_dir}", f"http://127.0.0.1:{port_http}/chat/session-1",
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            # Poczekaj na otwarcie portu CDP
            for _ in range(40):
                try:
                    with socket.create_connection(("127.0.0.1", port_cdp), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.25)
            time.sleep(1.0)

            with tempfile.TemporaryDirectory() as ws:
                wroot = Path(ws)
                (wroot / "calc.py").write_text("def power(a, b):\n    return a * b\n", encoding="utf-8")
                (wroot / "test_calc.py").write_text(
                    "import unittest\nfrom calc import power\nclass T(unittest.TestCase):\n"
                    "    def test_p(self): self.assertEqual(power(2, 3), 8)\n",
                    encoding="utf-8",
                )
                cfg = qh.HarnessConfig(
                    domain="127.0.0.1",
                    cdp_url=f"http://127.0.0.1:{port_cdp}",
                    mode="turbo",
                    strict=True,
                    continuous_loop=True,
                    stability_seconds=0.4,
                    response_timeout=30.0,
                    turn_delay=0.0,
                )
                drv = qh.QwenWebChatDriver(cfg, echo=lambda *_: None)
                try:
                    drv.start()
                    probe = drv.probe_dom()
                    self.assertTrue(probe["has_shadow_dom"])
                    chk = drv.check_dom()
                    self.assertTrue(chk["ok"])
                    sb = qh.WorkspaceSandbox(wroot, mode="turbo", strict=True, python_exe=sys.executable, backup_dir=wroot / ".bak", echo=lambda *_: None)
                    res = qh.run_task_with_continuous_loop(
                        drv, sb, "Napraw power w calc.py",
                        first_turn_in_chat=True, continuous_loop=True, max_improve_rounds=3,
                        max_steps=6, delay=0.0, echo=lambda *_: None,
                    )
                finally:
                    drv.close()

                self.assertEqual(res["status"], "done")
                self.assertIn("return a ** b", (wroot / "calc.py").read_text(encoding="utf-8"))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            srv.shutdown()
            srv.server_close()
            shutil.rmtree(prof_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
