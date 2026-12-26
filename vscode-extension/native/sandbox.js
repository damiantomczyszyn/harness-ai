'use strict';

/**
 * Twardy sandbox katalogu projektu w czystym Node.js (0 paczek npm, 0 Pythona).
 * Zapewnia pełną zgodność polityk z wersją Pythonową:
 * - safePath (jail katalogu, symlinki, NTFS ADS, nazwy urządzeń Windows, .env/*.key, --only-file),
 * - validateCommand (default / strict / readonly + kontrolowany PowerShell),
 * - Zasada strict dla PowerShell: w polityce `strict` KAŻDE polecenie PowerShell wymaga ręcznej zgody (nawet w TURBO!),
 * - 3 tryby akceptacji: `approve`, `turbo` oraz `copilot-review` (propozycje w pamięci dla Diff + CodeLens),
 * - bezpieczny auto-commit Git (`execFileSync('git', ..., { shell: false })`, bez sekretów i bez `git push`).
 */

const { execFileSync, spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const IS_WINDOWS = process.platform === 'win32';

const IGNORED_DIRS = new Set([
  '.git', '.venv', 'venv', 'env', '__pycache__', 'node_modules',
  '.mypy_cache', '.pytest_cache', 'dist', 'build', 'bin', 'obj', '.vs',
]);
const WINDOWS_RESERVED = new Set([
  'con', 'prn', 'aux', 'nul',
  'com1', 'com2', 'com3', 'com4', 'com5', 'com6', 'com7', 'com8', 'com9',
  'lpt1', 'lpt2', 'lpt3', 'lpt4', 'lpt5', 'lpt6', 'lpt7', 'lpt8', 'lpt9',
]);
const SENSITIVE_FILES = new Set(['.env', 'secrets.json', 'credentials.json', 'id_rsa', 'id_ed25519']);
const SENSITIVE_EXTS = ['.pem', '.key', '.pfx', '.p12', '.kdbx'];
const WRITE_PROTECTED = new Set(['.harness.json', 'harness.md', 'qwen.md', 'claude.md', '.harness-instructions.md', 'criteria.md', '.harness-criteria.md']);

const SECRET_PATTERNS = [
  [/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{10,4000}?-----END [A-Z0-9 ]*PRIVATE KEY-----/g, '[REDACTED:PRIVATE_KEY]'],
  [/\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b/g, '[REDACTED:API_KEY]'],
  [/\b(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}/gi, '$1[REDACTED:TOKEN]'],
  [/((?:password|pwd|api[_-]?key|secret[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*['"]?)([^\s'"`,;{}]{8,})/gi, '$1[REDACTED]'],
];

const BLOCKED_SHELL_OPS = /(&|\||;|>|<|`|\$\(|\^|\r|\n)/;
const BLOCKED_ENV_VARS = /(%[A-Za-z_][A-Za-z0-9_]*%|\$[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}|\$env:[A-Za-z_][A-Za-z0-9_]*)/i;
const BLOCKED_ABS = /(?:^|[\s"'=])(?:[A-Za-z]:[\\/]|\\\\|\/(?:etc|usr|bin|var|home|root|tmp|opt|proc|sys|dev)\b|~(?:[\\/]|$))/;
const BLOCKED_HANGING = /\b(?:runserver|dotnet\s+watch|npm\s+start|flask\s+run|vite(?:\s+dev)?|live-server|http-server)\b|--watch\b/i;
const PWSH_FORBIDDEN = /(?:-(?:enc|encodedcommand|ec)\b|\b(?:iex|invoke-expression|invoke-webrequest|iwr|invoke-restmethod|irm|downloadstring|downloadfile|start-process|set-executionpolicy|add-type|net\.webclient)\b)/i;

const BLOCKED_PROGS = new Set([
  'cd', 'pushd', 'popd', 'cmd', 'bash', 'sh', 'zsh', 'wsl', 'powershell_ise',
  'reg', 'regedit', 'schtasks', 'sc', 'net', 'netsh', 'icacls', 'takeown',
  'diskpart', 'format', 'shutdown', 'wmic', 'certutil', 'bitsadmin',
  'cscript', 'wscript', 'mshta', 'rundll32', 'regsvr32', 'curl', 'wget',
]);
const STRICT_PROGS = new Set(['python', 'python3', 'py', 'pytest', 'dotnet', 'node', 'npm', 'npx', 'git', 'dir', 'ls']);
const STRICT_GIT_SUBS = new Set(['status', 'diff', 'log', 'show', 'branch', 'rev-parse', 'ls-files']);
const STRICT_DOTNET_SUBS = new Set(['build', 'test', 'run', 'restore', 'clean', '--version', '--info']);
const STRICT_PIP_SUBS = new Set(['list', 'show', 'check', 'freeze', '--version', '-v']);

const JUDGE_TEST_PATTERNS = [
  /^(?:tests?\/|spec\/)?.*\.tests\.ps1$/i,
  /^(?:tests?\/|spec\/)?(?:test_|verify_|check_).*\.ps1$/i,
  /^(?:tests?\/)?test_.*\.py$/i,
  /^(?:tests?\/)?.*_test\.py$/i,
  /^tests?\/.*\.(?:py|ps1|cs|js|mjs|ts)$/i,
  /^.*(?:test|spec)s?\.(?:cs|js|mjs|ts)$/i,
];

function redactSecrets(text) {
  let cur = String(text || '');
  for (const [rx, repl] of SECRET_PATTERNS) {
    cur = cur.replace(rx, repl);
  }
  return cur;
}

function truncateText(text, limit = 6000) {
  const s = String(text || '');
  if (limit <= 0 || s.length <= limit) return s;
  const head = Math.floor(limit * 0.6);
  const tail = Math.max(80, limit - head - 60);
  return `${s.slice(0, head)}\n\n... [przycięto ${s.length - head - tail} zn.] ...\n\n${s.slice(-tail)}`;
}

function isSensitivePath(rel) {
  const parts = String(rel || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '').split('/').filter(Boolean).map((p) => p.toLowerCase());
  if (!parts.length) return false;
  const name = parts[parts.length - 1];
  if (SENSITIVE_FILES.has(name) || name.startsWith('.env.') || SENSITIVE_EXTS.some((e) => name.endsWith(e))) return true;
  return parts.includes('.ssh') || parts.includes('.aws');
}

function isJudgeTestPath(rel) {
  const norm = String(rel || '').replace(/\\/g, '/').replace(/^\.\//, '');
  return Boolean(norm && JUDGE_TEST_PATTERNS.some((rx) => rx.test(norm)));
}

function isPowerShellCommand(command) {
  const first = String(command || '').trim().split(/\s+/)[0] || '';
  const stem = path.basename(first.replace(/^["']|["']$/g, '')).replace(/\.(exe|cmd|bat)$/i, '').toLowerCase();
  return stem === 'powershell' || stem === 'pwsh';
}

function isWithin(child, root) {
  const rel = path.relative(root, child);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

class NativeWorkspaceSandbox {
  /**
   * @param {object} opts
   * @param {string} opts.root
   * @param {'approve'|'turbo'|'copilot-review'} [opts.approvalMode]
   * @param {'strict'|'default'|'readonly'} [opts.cmdPolicy]
   * @param {boolean} [opts.allowPwsh]
   * @param {string} [opts.onlyFile]
   * @param {boolean} [opts.judgeTestOnly]
   * @param {(req: {kind: string, title: string, detail: string, allowTurbo: boolean}) => Promise<'yes'|'no'|'turbo'>} [opts.askApproval]
   * @param {(proposal: {path: string, abs_path: string, original: string, updated: string}) => void} [opts.onProposal]
   * @param {(line: string) => void} [opts.log]
   */
  constructor(opts) {
    this.root = fs.realpathSync(path.resolve(opts.root));
    if (!fs.statSync(this.root).isDirectory()) {
      throw new Error(`Katalog projektu nie istnieje: ${this.root}`);
    }
    this.approvalMode = opts.approvalMode || 'approve';
    this.cmdPolicy = opts.cmdPolicy || 'strict';
    this.allowPwsh = Boolean(opts.allowPwsh);
    this.judgeTestOnly = Boolean(opts.judgeTestOnly);
    this.maxOutputChars = Math.max(500, Number(opts.maxOutputChars || 6000));
    this.askApproval = opts.askApproval || (async () => 'no');
    this.onProposal = opts.onProposal || null;
    this.log = opts.log || (() => {});
    this.modifiedFiles = [];
    this.proposals = new Map();
    this.onlyFileRel = '';
    if (opts.onlyFile && String(opts.onlyFile).trim()) {
      const target = this.safePath(String(opts.onlyFile).trim());
      this.onlyFileRel = path.relative(this.root, target).replace(/\\/g, '/');
    }
  }

  safePath(relPath) {
    const raw = String(relPath || '').trim();
    if (!raw || raw.includes('\0') || (IS_WINDOWS && raw.includes(':'))) {
      throw new Error(`Niedozwolona ścieżka (pusta, NUL lub NTFS ADS): ${raw}`);
    }
    if (path.isAbsolute(raw) || raw.startsWith('~') || raw.startsWith('\\') || raw.startsWith('/')) {
      throw new Error(`Ścieżki absolutne są zablokowane: ${raw}`);
    }
    const segs = raw.replace(/\\/g, '/').split('/').filter(Boolean);
    if (segs.includes('..')) {
      throw new Error(`Wyjście poza katalog projektu ('..') jest zablokowane: ${raw}`);
    }
    if (IS_WINDOWS && segs.some((s) => WINDOWS_RESERVED.has(s.split('.')[0].toLowerCase()))) {
      throw new Error(`Zastrzeżona nazwa urządzenia Windows: ${raw}`);
    }
    const resolved = path.resolve(this.root, raw);
    if (!isWithin(resolved, this.root)) {
      throw new Error(`Odmowa dostępu poza workspace: ${raw}`);
    }
    // Sprawdź symlinki dla istniejącego pliku lub najbliższego rodzica
    let checkNode = resolved;
    while (!fs.existsSync(checkNode)) {
      const parent = path.dirname(checkNode);
      if (parent === checkNode) break;
      checkNode = parent;
    }
    if (fs.existsSync(checkNode)) {
      const real = fs.realpathSync(checkNode);
      if (!isWithin(real, this.root)) {
        throw new Error(`Symlink ucieka poza workspace: ${raw}`);
      }
    }
    const norm = path.relative(this.root, resolved).replace(/\\/g, '/');
    if (norm && norm !== '.' && isSensitivePath(norm)) {
      throw new Error(`Plik wrażliwy jest chroniony przed dostępem agenta: ${norm}`);
    }
    return resolved;
  }

  _checkWriteAllowed(absPath) {
    if (this.cmdPolicy === 'readonly' || this.approvalMode === 'plan') {
      throw new Error('Tryb Plan / polityka readonly blokuje modyfikację plików.');
    }
    const rel = path.relative(this.root, absPath).replace(/\\/g, '/');
    const baseName = path.basename(rel).toLowerCase();
    if (WRITE_PROTECTED.has(baseName)) {
      throw new Error(`Plik '${baseName}' jest chroniony przed edycją przez agenta.`);
    }
    if (this.onlyFileRel && rel.toLowerCase() !== this.onlyFileRel.toLowerCase()) {
      throw new Error(`Aktywny --only-file '${this.onlyFileRel}' — nie wolno edytować '${rel}'.`);
    }
    if (this.judgeTestOnly && !isJudgeTestPath(rel)) {
      throw new Error(`Sędzia/Tester może tworzyć/edytować wyłącznie pliki testowe, a nie '${rel}'.`);
    }
    return rel;
  }

  validateCommand(command) {
    const cmd = String(command || '').trim();
    if (!cmd) throw new Error('Pusta komenda.');
    if (BLOCKED_SHELL_OPS.test(cmd)) throw new Error('Operatory powłoki (& | ; > < ` $() ^ nowa linia) są zablokowane.');
    if (cmd.split(/[\s"'=\\/]+/).includes('..')) throw new Error("Fragment '..' w komendzie jest zablokowany.");
    if (BLOCKED_ENV_VARS.test(cmd)) throw new Error('Zmienne środowiskowe (%VAR%, $VAR, $env:) są zablokowane.');
    if (BLOCKED_ABS.test(cmd)) throw new Error('Ścieżki absolutne w komendzie są zablokowane.');
    if (BLOCKED_HANGING.test(cmd)) throw new Error('Komendy serwerowe / tryby watch są zablokowane.');

    const tokens = cmd.split(/\s+/);
    const firstRaw = (tokens[0] || '').replace(/^["']|["']$/g, '');
    const prog = path.basename(firstRaw).replace(/\.(exe|cmd|bat)$/i, '').toLowerCase();
    if (BLOCKED_PROGS.has(prog)) {
      throw new Error(`Program '${prog}' jest zablokowany w sandboxie.`);
    }

    if (prog === 'powershell' || prog === 'pwsh') {
      if (!this.allowPwsh) throw new Error('PowerShell jest zablokowany (włącz opcję --allow-pwsh).');
      if (PWSH_FORBIDDEN.test(cmd)) throw new Error('Niedozwolona flaga/komenda PowerShell (-EncodedCommand/IEX/sieć/Bypass).');
      if (!(/\s-(?:noprofile|nop)\b/i.test(cmd) && /\s-(?:noninteractive|noni)\b/i.test(cmd))) {
        throw new Error('PowerShell wymaga flag -NoProfile -NonInteractive.');
      }
      const mFile = cmd.match(/\s-(?:file|f)\s+(?:"([^"]+)"|(\S+))/i);
      const script = mFile ? (mFile[1] || mFile[2]) : '';
      if (!script || !script.toLowerCase().endsWith('.ps1')) {
        throw new Error('PowerShell dopuszcza wyłącznie -File <skrypt.ps1> wewnątrz projektu.');
      }
      this.safePath(script);
      return cmd;
    }

    if (this.cmdPolicy === 'readonly') {
      const okRo = /^(?:python3?|py)\s+-m\s+(?:unittest|pytest|py_compile)\b|^dotnet\s+(?:build|test|--version)\b|^node\s+--check\b|^git\s+(?:status|diff|log)\b/i.test(cmd);
      if (!okRo) throw new Error(`Komenda niedozwolona w polityce readonly: ${cmd}`);
      return cmd;
    }

    if (this.cmdPolicy === 'strict') {
      const isVenvPy = /^(?:\.[\\/])?\.?venv[\\/](?:scripts|bin)[\\/]python(?:\.exe)?$/i.test(firstRaw);
      if (!STRICT_PROGS.has(prog) && !isVenvPy) {
        throw new Error(`Program '${prog}' nie znajduje się na liście dozwolonych w polityce strict.`);
      }
      const sub = (tokens[1] || '').toLowerCase();
      if (prog === 'git' && !STRICT_GIT_SUBS.has(sub)) {
        throw new Error(`Podkomenda 'git ${sub}' jest zablokowana w polityce strict.`);
      }
      if (prog === 'dotnet' && !STRICT_DOTNET_SUBS.has(sub)) {
        throw new Error(`Podkomenda 'dotnet ${sub}' jest zablokowana w polityce strict.`);
      }
      if (prog === 'pip' || (['python', 'python3', 'py'].includes(prog) && /\s-m\s+pip\b/i.test(cmd))) {
        const mPip = cmd.match(/(?:^|\s)(?:pip|-m\s+pip)\s+(\S+)/i);
        const pSub = mPip ? mPip[1].toLowerCase() : '';
        if (!STRICT_PIP_SUBS.has(pSub)) {
          throw new Error(`Podkomenda 'pip ${pSub}' jest zablokowana w polityce strict.`);
        }
      }
    }
    return cmd;
  }

  listFiles(relDir = '.', maxDepth = 3) {
    const base = this.safePath(relDir || '.');
    if (!fs.existsSync(base) || !fs.statSync(base).isDirectory()) {
      return { ok: false, error: `Nie jest katalogiem: ${relDir}` };
    }
    const out = [];
    const lim = Math.max(1, Math.min(6, Number(maxDepth || 3)));
    const walk = (cur, depth) => {
      if (out.length >= 200) return;
      for (const entry of fs.readdirSync(cur, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
        const full = path.join(cur, entry.name);
        const rel = path.relative(this.root, full).replace(/\\/g, '/');
        if (entry.isDirectory()) {
          if (!IGNORED_DIRS.has(entry.name) && !entry.name.startsWith('.git') && depth < lim) {
            walk(full, depth + 1);
          }
        } else if (entry.isFile() && !isSensitivePath(rel)) {
          out.push(rel);
          if (out.length >= 200) return;
        }
      }
    };
    walk(base, 1);
    return { ok: true, files: out, truncated: out.length >= 200 };
  }

  readFile(relPath, startLine = 1, endLine = 250) {
    const abs = this.safePath(relPath);
    if (!fs.existsSync(abs) || !fs.statSync(abs).isFile()) {
      return { ok: false, error: `Plik nie istnieje: ${relPath}` };
    }
    const rel = path.relative(this.root, abs).replace(/\\/g, '/');
    const prop = this.proposals.get(rel);
    const raw = prop ? prop.updated : fs.readFileSync(abs, 'utf8');
    const lines = raw.replace(/\r\n/g, '\n').split('\n');
    const s = Math.max(1, Number(startLine || 1));
    const e = Math.min(lines.length, Math.max(s, Number(endLine || s + 249)));
    const body = lines
      .slice(s - 1, e)
      .map((ln, idx) => `${String(s + idx).padStart(4, ' ')} | ${ln}`)
      .join('\n');
    return { ok: true, path: rel, total_lines: lines.length, content: truncateText(redactSecrets(body), this.maxOutputChars) };
  }

  searchText(pattern, relDir = '.') {
    if (!pattern) return { ok: false, error: 'Pusty wzorzec search_text.' };
    let rx;
    try { rx = new RegExp(pattern, 'i'); } catch (err) { return { ok: false, error: `Niepoprawny regex: ${err.message}` }; }
    const listed = this.listFiles(relDir, 4);
    if (!listed.ok) return listed;
    const hits = [];
    for (const rel of listed.files) {
      const abs = path.join(this.root, rel);
      try {
        const st = fs.statSync(abs);
        if (st.size > 512 * 1024) continue;
        const lines = fs.readFileSync(abs, 'utf8').split(/\r?\n/);
        for (let i = 0; i < lines.length; i++) {
          if (rx.test(lines[i])) {
            hits.push(`${rel}:${i + 1}: ${redactSecrets(lines[i].trim()).slice(0, 180)}`);
            if (hits.length >= 60) return { ok: true, hits, truncated: true };
          }
        }
      } catch (_) {}
    }
    return { ok: true, hits, truncated: false };
  }

  async _commitEdit(abs, oldText, newText) {
    const rel = this._checkWriteAllowed(abs);
    if (this.approvalMode === 'copilot-review') {
      const prop = { path: rel, abs_path: abs, original: oldText, updated: newText };
      this.proposals.set(rel, prop);
      if (this.onProposal) this.onProposal(prop);
      this.log(`[COPILOT REVIEW] Zaproponowano zmianę dla ${rel} (plik na dysku nietknięty — kliknij CodeLens lub Diff).`);
      return { ok: true, dry_run: true, path: rel, message: 'Propozycja zmiany wysłana do podglądu Diff + CodeLens w VS Code.' };
    }

    if (this.approvalMode === 'approve') {
      const decision = await this.askApproval({
        kind: 'edit',
        title: `Zapisać zmianę w pliku '${rel}'?`,
        detail: `${rel} (${Buffer.byteLength(newText, 'utf8')} B)`,
        allowTurbo: true,
      });
      if (decision === 'turbo') {
        this.approvalMode = 'turbo';
        this.log('[TRYB] Przełączono na TURBO (kolejne bezpieczne edycje i komendy będą automatyczne).');
      } else if (decision !== 'yes') {
        return { ok: false, rejected: true, error: `Użytkownik odrzucił edycję pliku '${rel}'.` };
      }
    }

    fs.mkdirSync(path.dirname(abs), { recursive: true });
    fs.writeFileSync(abs, newText, 'utf8');
    if (!this.modifiedFiles.includes(rel)) this.modifiedFiles.push(rel);
    this.log(`[ZAPIS] ${rel} (${Buffer.byteLength(newText, 'utf8')} B)`);
    return { ok: true, path: rel, bytes: Buffer.byteLength(newText, 'utf8') };
  }

  async replaceInFile(relPath, oldStr, newStr) {
    const abs = this.safePath(relPath);
    if (!fs.existsSync(abs) || !fs.statSync(abs).isFile()) {
      return { ok: false, error: `Plik nie istnieje: ${relPath}` };
    }
    const rel = path.relative(this.root, abs).replace(/\\/g, '/');
    const prevProp = this.proposals.get(rel);
    const content = prevProp ? prevProp.updated : fs.readFileSync(abs, 'utf8');
    let needle = String(oldStr || '');
    if (!needle) return { ok: false, error: 'Parametr old_str nie może być pusty.' };

    // Obsługa ewentualnych numerów linii skopiowanych z read_file ("  12 | kod")
    if (!content.includes(needle) && /^\s*\d+\s*\|\s?/.test(needle)) {
      const stripped = needle.split(/\r?\n/).map((ln) => ln.replace(/^\s*\d+\s*\|\s?/, '')).join('\n');
      if (content.includes(stripped)) needle = stripped;
    }
    // Normalizacja CRLF <-> LF
    const normContent = content.replace(/\r\n/g, '\n');
    const normNeedle = needle.replace(/\r\n/g, '\n');
    const eol = content.includes('\r\n') ? '\r\n' : '\n';

    const firstIdx = normContent.indexOf(normNeedle);
    if (firstIdx === -1) {
      return { ok: false, error: 'Nie znaleziono dokładnego fragmentu old_str — odczytaj plik przez read_file.' };
    }
    if (normContent.indexOf(normNeedle, firstIdx + 1) !== -1) {
      return { ok: false, error: 'Fragment old_str występuje więcej niż raz — podaj szerszy, unikalny kontekst.' };
    }
    const normUpdated = normContent.slice(0, firstIdx) + String(newStr || '').replace(/\r\n/g, '\n') + normContent.slice(firstIdx + normNeedle.length);
    const finalText = eol === '\r\n' ? normUpdated.replace(/\n/g, '\r\n') : normUpdated;
    return this._commitEdit(abs, content, finalText);
  }

  async writeFile(relPath, content) {
    const abs = this.safePath(relPath);
    const oldText = fs.existsSync(abs) && fs.statSync(abs).isFile() ? fs.readFileSync(abs, 'utf8') : '';
    return this._commitEdit(abs, oldText, String(content || ''));
  }

  async runCommand(command, timeoutSec = 120) {
    let validCmd;
    try {
      validCmd = this.validateCommand(command);
    } catch (err) {
      this.log(`[CMD ODRZUCONA] ${command}: ${err.message}`);
      return { ok: false, rejected: true, error: `Komenda odrzucona przez sandbox: ${err.message}` };
    }

    const strictPwsh = this.cmdPolicy === 'strict' && isPowerShellCommand(validCmd);
    if (strictPwsh) {
      // Zasada strict: PowerShell ZAWSZE pyta ręcznie (bez opcji TURBO!)
      const decision = await this.askApproval({
        kind: 'pwsh-strict',
        title: `[STRICT] Zezwolić na komendę PowerShell?`,
        detail: validCmd,
        allowTurbo: false,
      });
      if (decision !== 'yes') {
        return { ok: false, rejected: true, error: 'Użytkownik odrzucił polecenie PowerShell (polityka strict).' };
      }
    } else if (this.approvalMode !== 'turbo') {
      const decision = await this.askApproval({
        kind: 'cmd',
        title: `Uruchomić komendę w ${path.basename(this.root)}?`,
        detail: validCmd,
        allowTurbo: true,
      });
      if (decision === 'turbo') {
        this.approvalMode = 'turbo';
        this.log('[TRYB] Przełączono na TURBO (kolejne bezpieczne edycje i komendy będą automatyczne).');
      } else if (decision !== 'yes') {
        return { ok: false, rejected: true, error: 'Użytkownik odrzucił uruchomienie komendy.' };
      }
    }

    this.log(`[CMD] $ ${validCmd}`);
    const tLimMs = Math.max(5, Math.min(300, Number(timeoutSec || 120))) * 1000;
    const t0 = Date.now();
    return new Promise((resolve) => {
      const env = Object.assign({}, process.env, { PYTHONDONTWRITEBYTECODE: '1' });
      // Jeśli projekt ma własne .venv, umieść je na początku PATH
      for (const relPy of ['.venv/Scripts', 'venv/Scripts', '.venv/bin', 'venv/bin']) {
        const cand = path.join(this.root, relPy);
        if (fs.existsSync(cand)) {
          env.PATH = cand + path.delimiter + (env.PATH || '');
          env.VIRTUAL_ENV = path.dirname(cand);
          break;
        }
      }
      const child = spawn(validCmd, { cwd: this.root, shell: true, env, stdio: ['ignore', 'pipe', 'pipe'] });
      let stdout = '';
      let stderr = '';
      let timedOut = false;

      const timer = setTimeout(() => {
        timedOut = true;
        try { child.kill(); } catch (_) {}
      }, tLimMs);

      child.stdout.on('data', (d) => { stdout += d.toString('utf8'); });
      child.stderr.on('data', (d) => { stderr += d.toString('utf8'); });
      child.on('close', (code) => {
        clearTimeout(timer);
        const dur = Number(((Date.now() - t0) / 1000).toFixed(2));
        if (timedOut) {
          resolve({ ok: false, exit_code: -1, error: `Timeout po ${tLimMs / 1000}s.`, stdout: truncateText(redactSecrets(stdout), this.maxOutputChars), stderr: truncateText(redactSecrets(stderr), this.maxOutputChars) });
          return;
        }
        const outClean = truncateText(redactSecrets(stdout), this.maxOutputChars);
        const errClean = truncateText(redactSecrets(stderr), this.maxOutputChars);
        this.log(`[EXIT ${code}] (${dur}s)`);
        if (outClean.trim()) this.log(outClean.slice(0, 1200));
        if (errClean.trim()) this.log(`[STDERR]\n${errClean.slice(0, 1200)}`);
        resolve({ ok: code === 0, exit_code: code, duration_s: dur, stdout: outClean, stderr: errClean });
      });
    });
  }

  autoCommitStage(stage, summary, branch = '') {
    try {
      const isRepo = execFileSync('git', ['rev-parse', '--is-inside-work-tree'], { cwd: this.root, encoding: 'utf8' }).trim();
      if (isRepo !== 'true') return null;
    } catch (_) {
      return null;
    }
    if (branch) {
      try {
        execFileSync('git', ['rev-parse', '--verify', branch], { cwd: this.root, stdio: 'ignore' });
        execFileSync('git', ['checkout', branch], { cwd: this.root, stdio: 'ignore' });
      } catch (_) {
        try { execFileSync('git', ['checkout', '-b', branch], { cwd: this.root, stdio: 'ignore' }); } catch (_) {}
      }
    }
    const statusOut = execFileSync('git', ['-c', 'core.quotepath=false', 'status', '--porcelain', '-uall'], { cwd: this.root, encoding: 'utf8' });
    const safeFiles = [];
    for (const line of statusOut.split(/\r?\n/)) {
      if (line.length < 4) continue;
      const p = line.slice(3).trim().replace(/^"|"$/g, '').replace(/\\/g, '/');
      if (p && !p.endsWith('/') && !isSensitivePath(p)) safeFiles.push(p);
    }
    if (!safeFiles.length) return null;
    execFileSync('git', ['add', '-A', '--', ...safeFiles], { cwd: this.root, stdio: 'ignore' });
    const cleanMsg = redactSecrets(`chore(harness): [${stage}] ${String(summary || stage).replace(/\s+/g, ' ').slice(0, 110)}`);
    execFileSync('git', ['-c', 'user.name=harness-ai', '-c', 'user.email=harness-ai@local', 'commit', '-m', cleanMsg], { cwd: this.root, stdio: 'ignore' });
    const sha = execFileSync('git', ['rev-parse', '--short', 'HEAD'], { cwd: this.root, encoding: 'utf8' }).trim();
    this.log(`[AUTO-COMMIT] ${sha} | ${stage} | pliki=${safeFiles.length}`);
    return { sha, stage, files: safeFiles, message: cleanMsg };
  }

  async dispatch(tool, args = {}) {
    try {
      if (tool === 'list_files') return this.listFiles(args.path, args.max_depth);
      if (tool === 'read_file') return this.readFile(args.path, args.start_line, args.end_line);
      if (tool === 'search_text') return this.searchText(args.pattern, args.path);
      if (tool === 'replace_in_file') return await this.replaceInFile(args.path, args.old_str, args.new_str);
      if (tool === 'write_file') return await this.writeFile(args.path, args.content);
      if (tool === 'run_command') return await this.runCommand(args.command, args.timeout);
      return { ok: false, error: `Nieznane narzędzie: ${tool}` };
    } catch (err) {
      return { ok: false, error: err.message || String(err) };
    }
  }
}

module.exports = {
  redactSecrets,
  truncateText,
  isSensitivePath,
  isJudgeTestPath,
  isPowerShellCommand,
  NativeWorkspaceSandbox,
};
