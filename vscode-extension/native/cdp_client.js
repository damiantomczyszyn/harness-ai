'use strict';

/**
 * 100% bez-zależnościowy klient Chrome DevTools Protocol (CDP) w czystym Node.js (stdlib: http, net, crypto).
 * - Zero pakietów npm, zero Pythona, zero Playwrighta, zero dodatkowych .exe.
 * - Twarda blokada sieci: dozwolony WYŁĄCZNIE lokalny loopback (127.0.0.1 / localhost).
 * - Obsługuje WebSocket RFC 6455, Shadow DOM, iframe, <details>/thinking, <pre> textContent,
 *   textarea + contenteditable + ProseMirror paste oraz tryb Dual-Chat (2 osobne karty).
 */

const crypto = require('crypto');
const http = require('http');
const net = require('net');

const SEEN_ATTR = 'data-harness-seen';

const BUILTIN_PROFILES = {
  qwen: {
    url: '',
    input_selector: "textarea, [contenteditable='true'], [role='textbox']",
    send_button_selector: "button[type='submit'], button[aria-label*='Send' i], button[aria-label*='Wyślij' i]",
    assistant_msg_selector: ".markdown-body, .message-content, .prose, #response-content-container, [data-role='assistant']",
    stop_button_selector: "button[aria-label*='Stop' i], button[aria-label*='Zatrzymaj' i]",
    code_block_selector: 'pre',
    thinking_selector: "details, .thinking, .thought, .reasoning, [class*='think']",
    frame_selector: '',
    input_type: 'auto',
    stability_seconds: 3.5,
    response_timeout: 300,
  },
  deepseek: {
    url: 'https://chat.deepseek.com',
    input_selector: 'textarea',
    send_button_selector: '',
    assistant_msg_selector: '.ds-markdown',
    stop_button_selector: '',
    code_block_selector: 'pre',
    thinking_selector: ".ds-think-content, [class*='think']",
    frame_selector: '',
    input_type: 'textarea',
    stability_seconds: 3.0,
    response_timeout: 300,
  },
  gemini: {
    url: 'https://gemini.google.com/app',
    input_selector: "div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], [role='textbox']",
    send_button_selector: "button[aria-label*='Send' i], button[aria-label*='Wyślij' i]",
    assistant_msg_selector: 'message-content .markdown, .model-response-text',
    stop_button_selector: "button[aria-label*='Stop' i], button[aria-label*='Zatrzymaj' i]",
    code_block_selector: 'pre',
    thinking_selector: 'model-thoughts, .thoughts-container, details',
    frame_selector: '',
    input_type: 'contenteditable',
    stability_seconds: 3.0,
    response_timeout: 300,
  },
  openwebui: {
    url: 'http://127.0.0.1:3000',
    input_selector: "#chat-input, div[contenteditable='true'], textarea",
    send_button_selector: "#send-message-button, button[type='submit']",
    assistant_msg_selector: '#response-content-container, .markdown-prose, .prose',
    stop_button_selector: "button[aria-label*='Stop' i]",
    code_block_selector: 'pre',
    thinking_selector: "details, .thinking, [class*='thought']",
    frame_selector: '',
    input_type: 'auto',
    stability_seconds: 3.0,
    response_timeout: 300,
  },
  webui: {
    url: 'http://127.0.0.1:7860',
    input_selector: "textarea, [contenteditable='true'], [role='textbox']",
    send_button_selector: "button[type='submit'], button[aria-label*='Send' i]",
    assistant_msg_selector: '.prose, .markdown-body, .message-content, [data-testid="bot"]',
    stop_button_selector: "button[aria-label*='Stop' i]",
    code_block_selector: 'pre',
    thinking_selector: "details, .thinking, .thought, [class*='think']",
    frame_selector: '',
    input_type: 'auto',
    stability_seconds: 3.5,
    response_timeout: 300,
  },
};

function assertLoopbackUrl(rawUrl) {
  let u;
  try {
    u = new URL(rawUrl || 'http://127.0.0.1:9222');
  } catch (_) {
    throw new Error(`Niepoprawny adres CDP: ${rawUrl}`);
  }
  const host = (u.hostname || '').toLowerCase();
  if (host !== '127.0.0.1' && host !== 'localhost') {
    throw new Error(`CDP jest ograniczony wyłącznie do lokalnego hosta 127.0.0.1 (podano: ${host}).`);
  }
  return u;
}

function httpJsonRequest(urlStr, method = 'GET', timeoutMs = 4000) {
  const u = assertLoopbackUrl(urlStr);
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        hostname: u.hostname,
        port: Number(u.port) || 9222,
        path: u.pathname + u.search,
        method,
        timeout: timeoutMs,
      },
      (res) => {
        let body = '';
        res.on('data', (c) => { body += c; });
        res.on('end', () => {
          if (res.statusCode >= 400) {
            reject(new Error(`HTTP ${res.statusCode}: ${body.slice(0, 160)}`));
            return;
          }
          try {
            resolve(JSON.parse(body));
          } catch (err) {
            reject(new Error(`Niepoprawny JSON z CDP: ${err.message}`));
          }
        });
      }
    );
    req.on('timeout', () => {
      req.destroy();
      reject(new Error(`Timeout połączenia z CDP (${urlStr})`));
    });
    req.on('error', (err) => reject(err));
    req.end();
  });
}

async function listCdpTabs(cdpUrl) {
  const base = assertLoopbackUrl(cdpUrl);
  const targets = await httpJsonRequest(`${base.origin}/json/list`, 'GET', 4000);
  if (!Array.isArray(targets)) return [];
  return targets
    .filter((t) => t && t.type === 'page' && t.webSocketDebuggerUrl)
    .map((t, i) => ({
      index: i + 1,
      id: t.id,
      title: String(t.title || ''),
      url: String(t.url || ''),
      wsUrl: String(t.webSocketDebuggerUrl),
    }));
}

async function openNewCdpTab(cdpUrl, targetUrl) {
  const base = assertLoopbackUrl(cdpUrl);
  const encoded = targetUrl ? `?${encodeURIComponent(targetUrl)}` : '';
  // Nowsze Edge/Chrome wymagają PUT dla /json/new, starsze akceptują GET
  let created;
  try {
    created = await httpJsonRequest(`${base.origin}/json/new${encoded}`, 'PUT', 5000);
  } catch (_) {
    created = await httpJsonRequest(`${base.origin}/json/new${encoded}`, 'GET', 5000);
  }
  return {
    id: created.id,
    title: String(created.title || ''),
    url: String(created.url || targetUrl || 'about:blank'),
    wsUrl: String(created.webSocketDebuggerUrl || ''),
  };
}

/**
 * Lekki, w 100% standardowy klient WebSocket (RFC 6455) po lokalnym gnieździe TCP (net.Socket).
 */
class LoopbackWebSocket {
  constructor(wsUrl) {
    const u = assertLoopbackUrl(wsUrl);
    this.host = u.hostname;
    this.port = Number(u.port) || 9222;
    this.path = u.pathname + u.search;
    this.socket = null;
    this._buf = Buffer.alloc(0);
    this._fragOpcode = 0;
    this._fragChunks = [];
    this.onMessage = null;
    this.onClose = null;
    this.closed = false;
  }

  connect(timeoutMs = 6000) {
    return new Promise((resolve, reject) => {
      const key = crypto.randomBytes(16).toString('base64');
      const sock = net.createConnection({ host: this.host, port: this.port });
      this.socket = sock;
      let handshakeDone = false;
      let headerBuf = Buffer.alloc(0);

      const timer = setTimeout(() => {
        if (!handshakeDone) {
          sock.destroy();
          reject(new Error('Timeout handshake WebSocket CDP'));
        }
      }, timeoutMs);

      sock.on('connect', () => {
        const req =
          `GET ${this.path} HTTP/1.1\r\n` +
          `Host: ${this.host}:${this.port}\r\n` +
          `Upgrade: websocket\r\n` +
          `Connection: Upgrade\r\n` +
          `Sec-WebSocket-Key: ${key}\r\n` +
          `Sec-WebSocket-Version: 13\r\n\r\n`;
        sock.write(req);
      });

      sock.on('data', (chunk) => {
        if (!handshakeDone) {
          headerBuf = Buffer.concat([headerBuf, chunk]);
          const sep = headerBuf.indexOf('\r\n\r\n');
          if (sep === -1) return;
          const headStr = headerBuf.slice(0, sep).toString('utf8');
          if (!headStr.startsWith('HTTP/1.1 101')) {
            clearTimeout(timer);
            sock.destroy();
            reject(new Error(`Nieudany handshake WebSocket CDP: ${headStr.split('\r\n')[0]}`));
            return;
          }
          handshakeDone = true;
          clearTimeout(timer);
          const rest = headerBuf.slice(sep + 4);
          if (rest.length > 0) this._feedFrames(rest);
          resolve();
          return;
        }
        this._feedFrames(chunk);
      });

      sock.on('error', (err) => {
        clearTimeout(timer);
        if (!handshakeDone) reject(err);
      });

      sock.on('close', () => {
        clearTimeout(timer);
        this.closed = true;
        if (this.onClose) this.onClose();
      });
    });
  }

  _sendFrame(opcode, payloadBuf) {
    if (this.closed || !this.socket || this.socket.destroyed) {
      throw new Error('Połączenie WebSocket CDP zostało zamknięte.');
    }
    const len = payloadBuf.length;
    const mask = crypto.randomBytes(4);
    let header;
    if (len < 126) {
      header = Buffer.alloc(2);
      header[0] = 0x80 | opcode;
      header[1] = 0x80 | len;
    } else if (len < 65536) {
      header = Buffer.alloc(4);
      header[0] = 0x80 | opcode;
      header[1] = 0x80 | 126;
      header.writeUInt16BE(len, 2);
    } else {
      header = Buffer.alloc(10);
      header[0] = 0x80 | opcode;
      header[1] = 0x80 | 127;
      header.writeBigUInt64BE(BigInt(len), 2);
    }
    const masked = Buffer.allocUnsafe(len);
    for (let i = 0; i < len; i++) {
      masked[i] = payloadBuf[i] ^ mask[i & 3];
    }
    this.socket.write(Buffer.concat([header, mask, masked]));
  }

  sendText(text) {
    this._sendFrame(0x1, Buffer.from(String(text), 'utf8'));
  }

  _feedFrames(chunk) {
    this._buf = Buffer.concat([this._buf, chunk]);
    while (this._buf.length >= 2) {
      const b0 = this._buf[0];
      const b1 = this._buf[1];
      const fin = (b0 & 0x80) !== 0;
      const opcode = b0 & 0x0f;
      const isMasked = (b1 & 0x80) !== 0;
      let payloadLen = b1 & 0x7f;
      let offset = 2;

      if (payloadLen === 126) {
        if (this._buf.length < 4) return;
        payloadLen = this._buf.readUInt16BE(2);
        offset = 4;
      } else if (payloadLen === 127) {
        if (this._buf.length < 10) return;
        payloadLen = Number(this._buf.readBigUInt64BE(2));
        offset = 10;
      }
      const maskLen = isMasked ? 4 : 0;
      if (this._buf.length < offset + maskLen + payloadLen) return;

      let payload = this._buf.slice(offset + maskLen, offset + maskLen + payloadLen);
      if (isMasked) {
        const mk = this._buf.slice(offset, offset + 4);
        payload = Buffer.from(payload);
        for (let i = 0; i < payload.length; i++) payload[i] ^= mk[i & 3];
      }
      this._buf = this._buf.slice(offset + maskLen + payloadLen);

      if (opcode === 0x8) {
        this.close();
        return;
      }
      if (opcode === 0x9) {
        // Ping -> Pong
        try { this._sendFrame(0xA, payload); } catch (_) {}
        continue;
      }
      if (opcode === 0xA) continue; // Pong

      if (opcode !== 0x0) {
        this._fragOpcode = opcode;
        this._fragChunks = [payload];
      } else {
        this._fragChunks.push(payload);
      }

      if (fin && this._fragOpcode === 0x1) {
        const full = Buffer.concat(this._fragChunks).toString('utf8');
        this._fragChunks = [];
        this._fragOpcode = 0;
        if (this.onMessage) this.onMessage(full);
      }
    }
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    try {
      if (this.socket && !this.socket.destroyed) {
        this.socket.end();
        this.socket.destroy();
      }
    } catch (_) {}
  }
}

class CdpSession {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = new LoopbackWebSocket(wsUrl);
    this._nextId = 1;
    this._pending = new Map();
  }

  async connect() {
    this.ws.onMessage = (raw) => {
      let msg;
      try { msg = JSON.parse(raw); } catch (_) { return; }
      if (msg.id && this._pending.has(msg.id)) {
        const { resolve, reject, timer } = this._pending.get(msg.id);
        this._pending.delete(msg.id);
        clearTimeout(timer);
        if (msg.error) {
          reject(new Error(`CDP ${msg.error.code || ''}: ${msg.error.message || 'błąd'}`));
        } else {
          resolve(msg.result || {});
        }
      }
    };
    this.ws.onClose = () => {
      for (const { reject, timer } of this._pending.values()) {
        clearTimeout(timer);
        reject(new Error('Sesja CDP została zamknięta.'));
      }
      this._pending.clear();
    };
    await this.ws.connect();
  }

  send(method, params = {}, timeoutMs = 15000) {
    const id = this._nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(id);
        reject(new Error(`Timeout polecenia CDP: ${method}`));
      }, timeoutMs);
      this._pending.set(id, { resolve, reject, timer });
      try {
        this.ws.sendText(JSON.stringify({ id, method, params }));
      } catch (err) {
        clearTimeout(timer);
        this._pending.delete(id);
        reject(err);
      }
    });
  }

  async evalJson(expression, timeoutMs = 15000) {
    const res = await this.send(
      'Runtime.evaluate',
      { expression, returnByValue: true, awaitPromise: true },
      timeoutMs
    );
    if (res.exceptionDetails) {
      const desc =
        (res.exceptionDetails.exception && res.exceptionDetails.exception.description) ||
        res.exceptionDetails.text ||
        'JS exception';
      throw new Error(`Błąd JS w DOM: ${desc}`);
    }
    return res.result ? res.result.value : undefined;
  }

  close() {
    this.ws.close();
  }
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function buildConfig(profileName, overrides = {}) {
  const base = Object.assign({}, BUILTIN_PROFILES[profileName] || BUILTIN_PROFILES.qwen);
  for (const [k, v] of Object.entries(overrides || {})) {
    if (v !== undefined && v !== null && v !== '') base[k] = v;
  }
  return Object.assign({ name: profileName || 'qwen' }, base);
}

/**
 * Natywny sterownik przeglądarkowego czatu AI działający wyłącznie po CDP (bez Pythona i bez Playwrighta).
 */
class NativeWebChatDriver {
  constructor(cfg, { cdpUrl = 'http://127.0.0.1:9222', forceNew = false, tabId = '', excludeIds = [], log = () => {} } = {}) {
    this.cfg = cfg;
    this.cdpUrl = cdpUrl;
    this.forceNew = Boolean(forceNew);
    this.tabId = String(tabId || '');
    this.excludeIds = new Set(excludeIds || []);
    this.log = log;
    this.tab = null;
    this.session = null;
  }

  async start() {
    let tabs;
    try {
      tabs = await listCdpTabs(this.cdpUrl);
    } catch (err) {
      throw new Error(
        `Brak połączenia z przeglądarką Edge CDP (${this.cdpUrl}): ${err.message}. ` +
          `Uruchom Edge przyciskiem 'Edge CDP' albo z --remote-debugging-port=9222.`
      );
    }

    const avail = tabs.filter((t) => !this.excludeIds.has(t.id));
    let chosen = null;

    if (this.tabId) {
      chosen = avail.find((t) => t.id === this.tabId) || null;
      if (!chosen) {
        throw new Error(`Wybrana karta CDP (${this.tabId}) nie jest już otwarta.`);
      }
    } else if (!this.forceNew) {
      if (this.cfg.url) {
        let tp;
        try { tp = new URL(this.cfg.url); } catch (_) { tp = null; }
        const tHost = tp ? tp.host.toLowerCase() : '';
        const tPath = tp ? (tp.pathname || '').replace(/\/+$/, '') : '';
        chosen = avail.find((t) => {
          try {
            const pp = new URL(t.url);
            if (pp.host.toLowerCase() !== tHost) return false;
            const pPath = (pp.pathname || '').replace(/\/+$/, '');
            return !tPath || pPath === tPath || pPath.startsWith(tPath + '/');
          } catch (_) {
            return false;
          }
        }) || null;
      } else if (avail.length > 0) {
        chosen = avail[avail.length - 1];
      }
    }

    if (!chosen) {
      if (!this.cfg.url) {
        throw new Error(`Brak pasującej otwartej karty oraz brak URL dla profilu '${this.cfg.name}' (ustaw harnessAi.qwenUrl lub włącz --pick-tabs).`);
      }
      chosen = await openNewCdpTab(this.cdpUrl, this.cfg.url);
      if (!chosen.wsUrl) {
        const refreshed = await listCdpTabs(this.cdpUrl);
        const found = refreshed.find((t) => t.id === chosen.id);
        if (found) chosen = found;
      }
      // Krótkie oczekiwanie na załadowanie DOM/SPA
      await sleep(900);
    }

    this.tab = chosen;
    this.session = new CdpSession(chosen.wsUrl);
    await this.session.connect();
    await this.session.send('Runtime.enable').catch(() => {});
    await this.session.send('Page.enable').catch(() => {});
    await this.session.send('Page.bringToFront').catch(() => {});

    // Jeśli nowa karta zatrzymała się na about:blank mimo docelowego URL — nawiguj jawnie
    const initialHref = await this.session.evalJson('location.href').catch(() => '');
    if (this.cfg.url && (!initialHref || initialHref === 'about:blank')) {
      await this.session.send('Page.navigate', { url: this.cfg.url }).catch(() => {});
      await sleep(900);
    }

    // Upewnij się, że strona zakończyła wstępne ładowanie
    for (let i = 0; i < 20; i++) {
      const rs = await this.session.evalJson('document.readyState').catch(() => '');
      if (rs === 'complete' || rs === 'interactive') break;
      await sleep(200);
    }
    const curUrl = await this.currentUrl();
    this.log(`[CDP NATIVE] Połączono z kartą: ${curUrl}`);
  }

  async currentUrl() {
    if (!this.session) return this.tab ? this.tab.url : '';
    return String((await this.session.evalJson('location.href').catch(() => '')) || (this.tab && this.tab.url) || '');
  }

  _domHelpersJs() {
    return `
      function queryDeep(root, sel) {
        const out = [];
        if (!sel || !root) return out;
        const visit = (n) => {
          try { n.querySelectorAll(sel).forEach((el) => out.push(el)); } catch (_) {}
          const all = n.querySelectorAll ? n.querySelectorAll('*') : [];
          for (const el of all) {
            if (el.shadowRoot) visit(el.shadowRoot);
          }
        };
        visit(root);
        return out;
      }
      function getDocRoot(frameSel) {
        if (!frameSel) return document;
        const fr = queryDeep(document, frameSel)[0];
        return (fr && fr.contentDocument) ? fr.contentDocument : document;
      }
    `;
  }

  async checkDom() {
    const js = `(() => {
      ${this._domHelpersJs()}
      const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
      const inputs = queryDeep(root, ${JSON.stringify(this.cfg.input_selector)});
      const msgs = queryDeep(root, ${JSON.stringify(this.cfg.assistant_msg_selector)});
      return { url: location.href, input_count: inputs.length, msg_count: msgs.length, ok: inputs.length > 0 };
    })()`;
    return this.session.evalJson(js);
  }

  async _markSeen() {
    const js = `(() => {
      ${this._domHelpersJs()}
      const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
      queryDeep(root, ${JSON.stringify(this.cfg.assistant_msg_selector)}).forEach((el) => el.setAttribute(${JSON.stringify(SEEN_ATTR)}, '1'));
      return true;
    })()`;
    await this.session.evalJson(js);
  }

  async _fillAndSubmit(prompt) {
    // 1. Zlokalizuj i skup pole wpisywania (z obsługą Shadow DOM, textarea React/Vue oraz contenteditable)
    const fillJs = `((promptText) => {
      ${this._domHelpersJs()}
      const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
      const candidates = queryDeep(root, ${JSON.stringify(this.cfg.input_selector)});
      const box = candidates.find((el) => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      }) || candidates[0];
      if (!box) return { ok: false, error: 'Nie znaleziono pola tekstowego: ' + ${JSON.stringify(this.cfg.input_selector)} };

      box.focus();
      const tag = (box.tagName || '').toLowerCase();
      const isTextarea = (tag === 'textarea' || tag === 'input') && ${JSON.stringify(this.cfg.input_type)} !== 'contenteditable';
      if (isTextarea) {
        const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) setter.call(box, promptText);
        else box.value = promptText;
        box.dispatchEvent(new Event('input', { bubbles: true }));
        box.dispatchEvent(new Event('change', { bubbles: true }));
        return { ok: true, isTextarea: true };
      }

      // contenteditable: wyczyść i wstaw treść + paste fallback dla ProseMirror/TipTap
      try {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(box);
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (_) {}
      box.textContent = '';
      try {
        const dt = new DataTransfer();
        dt.setData('text/plain', promptText);
        box.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
      } catch (_) {}
      if (!(box.textContent || '').trim()) {
        box.textContent = promptText;
        box.dispatchEvent(new InputEvent('input', { bubbles: true, data: promptText, inputType: 'insertText' }));
      }
      return { ok: true, isTextarea: false };
    })(${JSON.stringify(prompt)})`;

    const fillRes = await this.session.evalJson(fillJs);
    if (!fillRes || !fillRes.ok) {
      throw new Error((fillRes && fillRes.error) || 'Nie udało się wpisać promptu do czatu.');
    }

    const isInputEmpty = async () => {
      const checkJs = `(() => {
        ${this._domHelpersJs()}
        const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
        const cands = queryDeep(root, ${JSON.stringify(this.cfg.input_selector)});
        const box = cands.find((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        }) || cands[0];
        if (!box) return true;
        const tag = (box.tagName || '').toLowerCase();
        const val = (tag === 'textarea' || tag === 'input') ? (box.value || '') : (box.textContent || '');
        return !val.trim();
      })()`;
      return Boolean(await this.session.evalJson(checkJs).catch(() => false));
    };

    // 2. Wyślij: Enter -> Ctrl+Enter -> przycisk Send
    await this.session.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await this.session.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await sleep(320);

    if (!(await isInputEmpty())) {
      await this.session.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 2 });
      await this.session.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 2 });
      await sleep(320);
    }

    if (!(await isInputEmpty()) && this.cfg.send_button_selector) {
      const clickJs = `(() => {
        ${this._domHelpersJs()}
        const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
        const btns = queryDeep(root, ${JSON.stringify(this.cfg.send_button_selector)});
        const btn = btns.find((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && !el.disabled;
        }) || btns[0];
        if (btn && !btn.disabled) { btn.click(); return true; }
        return false;
      })()`;
      await this.session.evalJson(clickJs).catch(() => false);
      await sleep(250);
    }
  }

  async sendAndReceive(prompt, isCancelled = () => false) {
    await this._markSeen();
    await this._fillAndSubmit(prompt);
    this.log(`[CHAT NATIVE] Wysłano prompt (${prompt.length} zn.), czekam na odpowiedź...`);

    const timeoutMs = Math.max(10, Number(this.cfg.response_timeout || 300)) * 1000;
    const stabilityMs = Math.max(0.2, Number(this.cfg.stability_seconds || 3.0)) * 1000;
    const deadline = Date.now() + timeoutMs;

    const extractJs = `(() => {
      ${this._domHelpersJs()}
      const root = getDocRoot(${JSON.stringify(this.cfg.frame_selector || '')});
      const all = queryDeep(root, ${JSON.stringify(this.cfg.assistant_msg_selector)});
      const unseen = all.filter((el) => el.getAttribute(${JSON.stringify(SEEN_ATTR)}) !== '1');
      let generating = false;
      const stopSel = ${JSON.stringify(this.cfg.stop_button_selector || '')};
      if (stopSel) {
        const sb = queryDeep(root, stopSel).find((el) => {
          const r = el.getBoundingClientRect();
          const st = window.getComputedStyle(el);
          return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
        });
        generating = Boolean(sb);
      }
      if (!unseen.length) return { found: false, generating, text: '', blocks: [] };
      const target = unseen[unseen.length - 1];
      const clone = target.cloneNode(true);
      const thinkSel = ${JSON.stringify(this.cfg.thinking_selector || '')};
      if (thinkSel) {
        try { clone.querySelectorAll(thinkSel).forEach((n) => n.remove()); } catch (_) {}
      }
      const blocks = [];
      const codeSel = ${JSON.stringify(this.cfg.code_block_selector || 'pre')};
      if (codeSel) {
        try {
          clone.querySelectorAll(codeSel).forEach((pre) => {
            const t = (pre.textContent || '').trim();
            if (t) blocks.push(t);
          });
        } catch (_) {}
      }
      return { found: true, generating, text: (clone.textContent || '').trim(), blocks };
    })()`;

    let lastSig = '';
    let stableSince = null;
    while (Date.now() < deadline) {
      if (isCancelled()) throw new Error('Zadanie przerwane przez użytkownika.');
      const res = await this.session.evalJson(extractJs);
      if (res && res.found) {
        const sig = `${res.text}\n---\n${(res.blocks || []).join('\n')}`;
        if (res.generating || sig !== lastSig) {
          lastSig = sig;
          stableSince = null;
        } else if (sig.trim()) {
          if (stableSince === null) stableSince = Date.now();
          if (Date.now() - stableSince >= stabilityMs) {
            await this._markSeen();
            return { text: res.text || '', codeBlocks: res.blocks || [] };
          }
        }
      }
      await sleep(300);
    }
    throw new Error(`Timeout oczekiwania na odpowiedź modelu (${this.cfg.response_timeout}s).`);
  }

  close() {
    if (this.session) {
      this.session.close();
      this.session = null;
    }
  }
}

module.exports = {
  BUILTIN_PROFILES,
  SEEN_ATTR,
  assertLoopbackUrl,
  listCdpTabs,
  openNewCdpTab,
  LoopbackWebSocket,
  CdpSession,
  buildConfig,
  NativeWebChatDriver,
};
