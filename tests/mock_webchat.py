"""Lokalny serwer symulujący DOM web-chatów (DeepSeek, Gemini, Open WebUI, Qwen w iframe) do testów CDP E2E."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _deepseek_html() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Mock DeepSeek</title>
<style>
  /* Celowa pułapka CSS: inner_text() zwinęłoby spacje, text_content() zachowuje wszystko */
  pre { white-space: normal; }
</style></head>
<body>
  <div id="messages">
    <div class="ds-markdown"><p>Poprzednia odpowiedź sprzed uruchomienia harnessa.</p></div>
  </div>
  <textarea id="chat-box" placeholder="Message DeepSeek"></textarea>
  <script>
    const msgs = document.getElementById('messages');
    const box = document.getElementById('chat-box');
    let turn = 0;

    async function submitPrompt() {
      const prompt = box.value;
      if (!prompt.trim()) return;
      box.value = '';
      // Symulacja virtual scroll: usuń najstarszy element i wstaw ponownie zrekonstruowany stary
      if (turn === 1 && msgs.children.length > 0) {
        const oldClone = document.createElement('div');
        oldClone.className = 'ds-markdown';
        oldClone.textContent = 'Zrekonstruowana stara wiadomość bez data-harness-seen (virtual scroll)';
        msgs.insertBefore(oldClone, msgs.firstChild);
      }
      turn++;
      const resp = await fetch('/api/reply?mode=deepseek', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ prompt })
      });
      const data = await resp.json();
      const wrap = document.createElement('div');
      wrap.className = 'ds-markdown';
      msgs.appendChild(wrap);
      // Streamuj w 2 krokach
      wrap.innerHTML = '<p>Analizuję...</p>';
      setTimeout(() => {
        wrap.innerHTML = '';
        if (data.prose) {
          const p = document.createElement('p');
          p.textContent = data.prose;
          wrap.appendChild(p);
        }
        for (const blk of (data.code_blocks || [])) {
          const pre = document.createElement('pre');
          const code = document.createElement('code');
          code.textContent = blk;
          pre.appendChild(code);
          wrap.appendChild(pre);
        }
      }, data.delay_ms || 120);
    }

    box.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        submitPrompt();
      }
    });
  </script>
</body></html>"""


def _gemini_html() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Mock Gemini</title></head>
<body>
  <div id="history">
    <user-query><p>Stare pytanie użytkownika</p></user-query>
    <model-response><message-content><div class="markdown"><p>Stara odpowiedź Gemini</p></div></message-content></model-response>
  </div>
  <rich-textarea>
    <div class="ql-editor" contenteditable="true" role="textbox"></div>
  </rich-textarea>
  <button class="send-button" aria-label="Send message">Send</button>
  <button class="stop" aria-label="Stop response" style="display:none">Stop</button>
  <script>
    const history = document.getElementById('history');
    const editor = document.querySelector('.ql-editor');
    const sendBtn = document.querySelector('button.send-button');
    const stopBtn = document.querySelector('button.stop');

    async function send() {
      const prompt = editor.innerText;
      if (!prompt.trim()) return;
      editor.innerHTML = '<p><br></p>';
      stopBtn.style.display = 'inline-block';

      const resp = await fetch('/api/reply?mode=gemini', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ prompt })
      });
      const data = await resp.json();

      const mr = document.createElement('model-response');
      // Symulacja panelu thinking (musi zostać zignorowany przez :not(model-thoughts *))
      if (data.thinking) {
        const th = document.createElement('model-thoughts');
        const tmc = document.createElement('message-content');
        const tmd = document.createElement('div');
        tmd.className = 'markdown';
        tmd.textContent = data.thinking;
        tmc.appendChild(tmd);
        th.appendChild(tmc);
        mr.appendChild(th);
      }
      history.appendChild(mr);

      setTimeout(() => {
        const mc = document.createElement('message-content');
        const md = document.createElement('div');
        md.className = 'markdown';
        if (data.prose) {
          const p = document.createElement('p');
          p.textContent = data.prose;
          md.appendChild(p);
        }
        for (const blk of (data.code_blocks || [])) {
          const pre = document.createElement('pre');
          const code = document.createElement('code');
          code.textContent = blk;
          pre.appendChild(code);
          md.appendChild(pre);
        }
        mc.appendChild(md);
        mr.appendChild(mc);
        setTimeout(() => { stopBtn.style.display = 'none'; }, 120);
      }, data.delay_ms || 150);
    }

    // Celowo: Enter dodaje nową linię, dopiero przycisk wysyła (testuje fallback chain!)
    sendBtn.addEventListener('click', send);
  </script>
</body></html>"""


def _openwebui_html() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Mock Open WebUI</title></head>
<body>
  <div id="messages-container">
    <div class="chat-user"><div class="user-message">Hej</div></div>
    <div class="chat-assistant"><div class="markdown-prose"><p>Cześć, w czym pomóc?</p></div></div>
  </div>
  <div id="chat-input" contenteditable="true" role="textbox"></div>
  <button id="send-message-button" type="submit" aria-label="Send">Send</button>
  <button id="stop-response-button" aria-label="Stop" style="display:none">Stop</button>
  <script>
    const container = document.getElementById('messages-container');
    const input = document.getElementById('chat-input');
    const sendBtn = document.getElementById('send-message-button');
    const stopBtn = document.getElementById('stop-response-button');

    async function send() {
      const prompt = input.innerText;
      if (!prompt.trim()) return;
      input.textContent = '';
      stopBtn.style.display = 'inline-block';

      const resp = await fetch('/api/reply?mode=openwebui', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ prompt })
      });
      const data = await resp.json();

      setTimeout(() => {
        const msg = document.createElement('div');
        msg.className = 'chat-assistant';
        const prose = document.createElement('div');
        prose.className = 'markdown-prose';
        if (data.prose) {
          const p = document.createElement('p');
          p.textContent = data.prose;
          prose.appendChild(p);
        }
        // Symulacja bloków kodu CodeMirror (.cm-content -> .cm-line)
        for (const blk of (data.code_blocks || [])) {
          const cm = document.createElement('div');
          cm.className = 'cm-content';
          for (const line of blk.split('\\n')) {
            const div = document.createElement('div');
            div.className = 'cm-line';
            div.textContent = line;
            cm.appendChild(div);
          }
          prose.appendChild(cm);
        }
        msg.appendChild(prose);
        container.appendChild(msg);
        setTimeout(() => { stopBtn.style.display = 'none'; }, 100);
      }, data.delay_ms || 120);
    }

    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && e.ctrlKey) {
        e.preventDefault();
        send();
      }
    });
    sendBtn.addEventListener('click', send);
  </script>
</body></html>"""


def _qwen_outer_html() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Corp Portal (Qwen 3.8)</title></head>
<body>
  <header>Internal AI Portal</header>
  <iframe id="qwen-frame" src="/qwen-inner" width="900" height="700"></iframe>
</body></html>"""


def _qwen_inner_html() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Qwen 3.8 Inner</title></head>
<body>
  <div id="qwen-chat">
    <div class="qwen-msg-user">Witaj</div>
    <div class="qwen-msg-assistant"><div class="qwen-markdown"><p>Gotowy!</p><pre><code>print(1)</code></pre></div></div>
  </div>
  <textarea id="qwen-input" placeholder="Zapytaj Qwen 3.8"></textarea>
  <button id="qwen-send" aria-label="Wyślij">Wyślij</button>
  <button id="qwen-stop" aria-label="Zatrzymaj" style="display:none">Zatrzymaj</button>
  <script>
    const chat = document.getElementById('qwen-chat');
    const inp = document.getElementById('qwen-input');
    const sendBtn = document.getElementById('qwen-send');
    const stopBtn = document.getElementById('qwen-stop');

    async function send() {
      const prompt = inp.value;
      if (!prompt.trim()) return;
      inp.value = '';
      stopBtn.style.display = 'inline-block';
      const resp = await fetch('/api/reply?mode=qwen', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ prompt })
      });
      const data = await resp.json();
      setTimeout(() => {
        const box = document.createElement('div');
        box.className = 'qwen-msg-assistant';
        const md = document.createElement('div');
        md.className = 'qwen-markdown';
        for (const blk of (data.code_blocks || [])) {
          const pre = document.createElement('pre');
          pre.textContent = blk;
          md.appendChild(pre);
        }
        box.appendChild(md);
        chat.appendChild(box);
        setTimeout(() => { stopBtn.style.display = 'none'; }, 100);
      }, data.delay_ms || 120);
    }

    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        send();
      }
    });
    sendBtn.addEventListener('click', send);
  </script>
</body></html>"""


def _qwen_webui_shadow_html() -> str:
    """Symulator hostowanego WebUI Qwena (Shadow DOM + ProseMirror paste + <details> thinking + <tool_call>)."""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Mock Qwen Hosted WebUI (Shadow DOM)</title></head>
<body>
  <qwen-chat-app id="app"></qwen-chat-app>
  <script>
    const host = document.getElementById('app');
    const shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `
      <div id="messages-container">
        <div class="chat-user"><div class="user-message">Start</div></div>
        <div class="chat-assistant">
          <div class="markdown-prose">
            <details><summary>Thought for 2s</summary><pre><code>{"tool": "delete_file", "args": {"path": "old.py"}}</code></pre></details>
            <p>Gotowy do pracy z Qwen 3.8</p>
            <pre><code>print("hi")</code></pre>
          </div>
        </div>
      </div>
      <div id="chat-input" class="ProseMirror" contenteditable="true" role="textbox"></div>
      <button id="send-message-button" type="submit" aria-label="Send">Send</button>
      <button id="stop-response-button" aria-label="Stop" style="display:none">Stop</button>
    `;
    const list = shadow.getElementById('messages-container');
    const editor = shadow.getElementById('chat-input');
    const sendBtn = shadow.getElementById('send-message-button');
    const stopBtn = shadow.getElementById('stop-response-button');

    editor.addEventListener('paste', (e) => {
      const txt = e.clipboardData && e.clipboardData.getData('text/plain');
      if (txt) {
        e.preventDefault();
        editor.textContent = txt;
      }
    });

    async function send() {
      const prompt = editor.innerText;
      if (!prompt.trim()) return;
      editor.innerHTML = '<p><br></p>';
      stopBtn.style.display = 'inline-block';
      const resp = await fetch('/api/reply?mode=qwen-webui', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ prompt })
      });
      const data = await resp.json();
      setTimeout(() => {
        const wrap = document.createElement('div');
        wrap.className = 'chat-assistant';
        const md = document.createElement('div');
        md.className = 'markdown-prose';
        if (data.thinking) {
          const det = document.createElement('details');
          const sum = document.createElement('summary');
          sum.textContent = 'Thought for 4s';
          const preT = document.createElement('pre');
          const codeT = document.createElement('code');
          codeT.textContent = data.thinking;
          preT.appendChild(codeT);
          det.appendChild(sum);
          det.appendChild(preT);
          md.appendChild(det);
        }
        if (data.prose) {
          const p = document.createElement('p');
          p.textContent = data.prose;
          md.appendChild(p);
        }
        for (const blk of (data.code_blocks || [])) {
          const pre = document.createElement('pre');
          const hdr = document.createElement('div');
          hdr.className = 'code-header';
          hdr.textContent = 'json Copy';
          const code = document.createElement('code');
          code.textContent = blk;
          pre.appendChild(hdr);
          pre.appendChild(code);
          md.appendChild(pre);
        }
        wrap.appendChild(md);
        list.appendChild(wrap);
        setTimeout(() => { stopBtn.style.display = 'none'; }, 100);
      }, data.delay_ms || 120);
    }

    sendBtn.addEventListener('click', send);
  </script>
</body></html>"""


class MockWebChatServer:
    """Wątkowy lokalny serwer HTTP dla 4 profili web-chatu z programowalną kolejką odpowiedzi."""

    def __init__(self) -> None:
        self.received_prompts: list[str] = []
        self.received_by_mode: dict[str, list[str]] = {}
        self._queue: list[dict[str, Any]] = []
        self._queues_by_mode: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def queue_replies(self, replies: list[dict[str, Any]]) -> None:
        with self._lock:
            self._queue = list(replies)
            self._queues_by_mode.clear()
            self.received_prompts.clear()
            self.received_by_mode.clear()

    def queue_replies_for(self, mode: str, replies: list[dict[str, Any]]) -> None:
        """Osobna kolejka odpowiedzi dla danego trybu (/api/reply?mode=...) — np. dla testów Dual-Chat."""
        with self._lock:
            self._queues_by_mode[mode] = list(replies)
            self.received_by_mode.setdefault(mode, [])

    def _next_reply(self, prompt: str, mode: str = "") -> dict[str, Any]:
        with self._lock:
            self.received_prompts.append(prompt)
            if mode:
                self.received_by_mode.setdefault(mode, []).append(prompt)
                mq = self._queues_by_mode.get(mode)
                if mq:
                    return mq.pop(0)
            if self._queue:
                return self._queue.pop(0)
        return {"prose": "Domyślna odpowiedź", "code_blocks": ['{"tool": "done", "args": {"summary": "default"}}']}

    def start(self, port: int = 0) -> str:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                pages = {
                    "/deepseek": _deepseek_html(),
                    "/gemini": _gemini_html(),
                    "/openwebui": _openwebui_html(),
                    "/qwen-iframe": _qwen_outer_html(),
                    "/qwen-inner": _qwen_inner_html(),
                    "/qwen-webui": _qwen_webui_shadow_html(),
                }
                body = pages.get(self.path.split("?")[0])
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                from urllib.parse import parse_qs, urlsplit

                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                qs = parse_qs(urlsplit(self.path).query)
                mode = (qs.get("mode") or [""])[0]
                reply = outer._next_reply(str(payload.get("prompt") or ""), mode=mode)
                raw = json.dumps(reply, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def main() -> None:
    import argparse

    p = argparse.ArgumentParser(description="Lokalny serwer symulujący web-chaty (DeepSeek/Gemini/Open WebUI/Qwen iframe).")
    p.add_argument("--port", type=int, default=8765, help="Port lokalny HTTP (0 = losowy)")
    args = p.parse_args()
    srv = MockWebChatServer()
    # Wystartuj na wskazanym porcie
    url = srv.start(port=args.port)
    print(f"MockWebChatServer działa pod {url}:")
    for path in ("/deepseek", "/gemini", "/openwebui", "/qwen-iframe"):
        print(f"  {url}{path}")
    print("Ctrl+C aby zatrzymać.")
    try:
        while True:
            threading.Event().wait(1.0)
    except KeyboardInterrupt:
        srv.stop()


if __name__ == "__main__":
    main()
