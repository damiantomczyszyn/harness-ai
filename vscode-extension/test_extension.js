'use strict';

const assert = require('assert');
const { execFileSync } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const Module = require('module');
const net = require('net');
const os = require('os');
const path = require('path');

const {
  quotePsArg,
  detectHarnessRepo,
  isToolAction,
  buildHarnessCommand,
  buildSelectionPrompt,
  probeCdpHttp,
} = require('./command_builder');

const {
  computeHunks,
  applySingleHunk,
  formatHunkHoverMarkdown,
} = require('./review_engine');

const {
  assertLoopbackUrl,
  LoopbackWebSocket,
  buildConfig,
} = require('./native/cdp_client');

const {
  redactSecrets,
  NativeWorkspaceSandbox,
} = require('./native/sandbox');

const {
  extractAction,
  loadCriteriaFromWorkspace,
  runNativeSingleTask,
  runNativeDualTask,
} = require('./native/agent_runner');

async function runTests() {
  const repoRoot = path.resolve(__dirname, '..');

  // 1. Bezpieczne cytowanie argumentów PowerShell
  assert.strictEqual(quotePsArg('C:\\Dev\\My App'), "'C:\\Dev\\My App'");
  assert.strictEqual(quotePsArg("it's $env:SECRET & calc"), "'it''s $env:SECRET & calc'");

  // 2. Auto-detekcja repozytorium i rozdział terminali Agent vs Tools
  assert.strictEqual(detectHarnessRepo('', '', __dirname), repoRoot);
  assert.strictEqual(isToolAction({ action: 'dashboard' }), true);
  assert.strictEqual(isToolAction({ action: 'doctor' }), true);
  assert.strictEqual(isToolAction({ edition: 'full-dual' }), false);

  // 3. Generowanie komend (rozdzielone edition + approvalMode + onlyFile + proposalOut)
  const cmdMiniApprove = buildHarnessCommand({
    repoDir: repoRoot,
    workspace: 'C:\\Dev\\App',
    edition: 'minimal',
    approvalMode: 'approve',
    profile: 'qwen',
    qwenUrl: 'https://qwen.local',
    cmdPolicy: 'strict',
    allowPwsh: true,
    onlyFile: 'src/app.py',
    cdpUrl: 'http://127.0.0.1:9222',
  });
  assert(cmdMiniApprove.includes('run_mini.ps1'));
  assert(cmdMiniApprove.includes('--mode approve'));
  assert(cmdMiniApprove.includes('--strict'));
  assert(cmdMiniApprove.includes('--allow-pwsh'));
  assert(cmdMiniApprove.includes("--only-file 'src/app.py'"));

  const cmdDualTurbo = buildHarnessCommand({
    repoDir: repoRoot,
    workspace: 'C:\\Dev\\App',
    edition: 'full-dual',
    approvalMode: 'turbo',
    dualPreset: 'qwen-dual',
    cmdPolicy: 'strict',
    untilApproved: true,
    autoCommit: true,
    autoCommitBranch: 'harness/zadanie-1',
    pickTabs: true,
  });
  assert(cmdDualTurbo.includes('--turbo'));
  assert(cmdDualTurbo.includes('--until-approved'));
  assert(cmdDualTurbo.includes('--auto-commit'));
  assert(cmdDualTurbo.includes("--auto-commit-branch 'harness/zadanie-1'"));

  const cmdCopilot = buildHarnessCommand({
    repoDir: repoRoot,
    workspace: 'C:\\Dev\\App',
    edition: 'full-single',
    approvalMode: 'copilot-review',
    profile: 'qwen',
    onlyFile: 'app.py',
    proposalOut: 'C:\\Temp\\prop.json',
  });
  assert(cmdCopilot.includes('--dry-run'));
  assert(cmdCopilot.includes("--proposal-out 'C:\\Temp\\prop.json'"));
  assert(cmdCopilot.includes("--only-file 'app.py'"));
  assert(!cmdCopilot.includes('--auto-commit'));

  // 4. Silnik review_engine: wiele osobnych hunków + aplikacja pojedynczego hunku + CRLF
  const orig = 'line1\r\noldA\r\nline3\r\nline4\r\noldB\r\nline6';
  const prop = 'line1\r\nnewA1\r\nnewA2\r\nline3\r\nline4\r\nnewB\r\nline6';
  const hunks = computeHunks(orig, prop);
  assert.strictEqual(hunks.length, 2, 'Oczekiwano dokładnie 2 osobnych bloków zmian');
  assert.strictEqual(hunks[0].added, 2);
  assert.strictEqual(hunks[0].removed, 1);
  assert.strictEqual(hunks[1].added, 1);
  assert.strictEqual(hunks[1].removed, 1);

  // Zastosuj WYŁĄCZNIE blok #2 — blok #1 ma pozostać bez zmian!
  const partial = applySingleHunk(orig, hunks[1]);
  assert(partial.includes('oldA\r\n'), 'Blok #1 nie powinien być ruszony');
  assert(partial.includes('newB\r\n'), 'Blok #2 powinien być zastosowany');
  assert(formatHunkHoverMarkdown(hunks[0]).includes('+ newA1'));

  // 5. Prompt z zaznaczenia + błędów Problems + onlyFile
  const prompt = buildSelectionPrompt({
    relPath: 'src/Calc.cs',
    startLine: 10,
    endLine: 18,
    selectedText: 'return a * b;',
    diagnostics: [{ line: 12, severity: 'Error', message: 'CS0103: Name does not exist' }],
    instruction: 'Napraw kompilację',
    onlyFile: true,
  });
  assert(prompt.includes('WYŁĄCZNIE plik `src/Calc.cs`'));
  assert(prompt.includes('CS0103: Name does not exist'));

  // 6. probeCdpHttp: blokada zdalnych hostów + lokalny 127.0.0.1
  const remoteRes = await probeCdpHttp('http://example.com:9222');
  assert.strictEqual(remoteRes.ready, false);
  const srv = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ Browser: 'Edg/159.0-test' }));
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  try {
    const okRes = await probeCdpHttp(`http://127.0.0.1:${srv.address().port}`);
    assert.strictEqual(okRes.ready, true);
  } finally {
    await new Promise((r) => srv.close(r));
  }

  // 7. Pełna aktywacja extension.js + 2 osobne terminale + Copilot CodeLens & per-hunk accept/reject!
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'harness_ext_test_'));
  const sampleFile = path.join(tmpDir, 'demo.py');
  const propFile = path.join(tmpDir, 'proposal.json');
  fs.writeFileSync(sampleFile, 'a = 1\nb = 2\nc = 3\nd = 4\n', 'utf8');
  fs.writeFileSync(
    propFile,
    JSON.stringify({
      workspace: tmpDir,
      only_file: 'demo.py',
      proposals: [
        {
          path: 'demo.py',
          abs_path: sampleFile,
          original: 'a = 1\nb = 2\nc = 3\nd = 4\n',
          updated: 'a = 10\nb = 2\nc = 3\nd = 40\n',
        },
      ],
    }),
    'utf8'
  );

  const registeredCommands = new Map();
  const terminalsByName = new Map();
  let webviewProvider = null;
  let codeLensProvider = null;
  let contentProvider = null;
  const diffCalls = [];

  class MockEventEmitter {
    constructor() { this._ls = []; this.event = (fn) => { this._ls.push(fn); return { dispose() {} }; }; }
    fire(v) { for (const fn of this._ls) fn(v); }
    dispose() { this._ls = []; }
  }
  class MockRange {
    constructor(sl, sc, el, ec) { this.start = { line: sl, character: sc }; this.end = { line: el, character: ec }; }
  }
  class MockCodeLens {
    constructor(range, command) { this.range = range; this.command = command; }
  }
  class MockWorkspaceEdit {
    constructor() { this.edits = []; }
    replace(uri, range, newText) { this.edits.push({ uri, range, newText }); }
  }

  const mockVscode = {
    StatusBarAlignment: { Right: 2 },
    EventEmitter: MockEventEmitter,
    Range: MockRange,
    CodeLens: MockCodeLens,
    WorkspaceEdit: MockWorkspaceEdit,
    MarkdownString: class { constructor(v) { this.value = v; } },
    Uri: {
      file: (p) => ({ fsPath: p, path: p, scheme: 'file' }),
      parse: (s) => ({ scheme: s.split(':')[0], path: s.slice(s.indexOf(':') + 1) }),
    },
    workspace: {
      workspaceFolders: [{ uri: { fsPath: tmpDir } }],
      getConfiguration: () => ({
        get: (k, def) => ({
          repoPath: repoRoot,
          defaultEngine: 'native-single',
          approvalMode: 'approve',
          defaultProfile: 'qwen',
          qwenUrl: 'https://qwen.local',
          dualPreset: 'qwen-dual',
          cmdPolicy: 'strict',
          cdpUrl: 'http://127.0.0.1:1',
          allowPwsh: true,
          autoVerify: true,
          untilApproved: true,
          autoCommit: true,
          autoCommitBranch: 'harness/work',
        }[k] ?? def),
      }),
      registerTextDocumentContentProvider: (_scheme, prov) => { contentProvider = prov; return { dispose() {} }; },
      openTextDocument: async (uri) => {
        const fsPath = typeof uri === 'string' ? uri : uri.fsPath;
        const txt = fs.readFileSync(fsPath, 'utf8');
        const lines = txt.split('\n');
        return {
          uri: { fsPath },
          lineCount: lines.length,
          getText: () => txt,
          lineAt: (idx) => ({ text: lines[idx] || '' }),
          save: async () => true,
        };
      },
      applyEdit: async (edit) => {
        for (const e of edit.edits) {
          fs.writeFileSync(e.uri.fsPath, e.newText, 'utf8');
        }
        return true;
      },
    },
    window: {
      activeTextEditor: {
        document: {
          uri: { fsPath: sampleFile },
          lineCount: 5,
          getText: () => (fs.existsSync(sampleFile) ? fs.readFileSync(sampleFile, 'utf8') : ''),
        },
        selection: { isEmpty: false, start: { line: 0 }, end: { line: 1 } },
        setDecorations: () => {},
      },
      visibleTextEditors: [],
      createTextEditorDecorationType: () => ({ dispose() {} }),
      onDidChangeActiveTextEditor: () => ({ dispose() {} }),
      createStatusBarItem: () => ({ text: '', command: '', tooltip: '', show() {} }),
      createOutputChannel: () => ({ appendLine() {}, show() {}, dispose() {} }),
      registerWebviewViewProvider: (_id, prov) => { webviewProvider = prov; return { dispose() {} }; },
      createTerminal: ({ name }) => {
        const t = { name, exitStatus: undefined, cmds: [], show() {}, sendText(txt) { this.cmds.push(txt); } };
        terminalsByName.set(name, t);
        return t;
      },
      showQuickPick: async () => null,
      showInputBox: async () => 'Popraw wartości',
      showErrorMessage: (m) => { throw new Error('Unexpected VS Code error: ' + m); },
      showWarningMessage: () => {},
      showInformationMessage: async () => undefined,
      showTextDocument: async () => {},
    },
    languages: {
      getDiagnostics: () => [{ severity: 0, range: { start: { line: 1 } }, message: 'SyntaxError demo' }],
      registerCodeLensProvider: (_sel, prov) => { codeLensProvider = prov; return { dispose() {} }; },
    },
    commands: {
      registerCommand: (name, fn) => { registeredCommands.set(name, fn); return { dispose() {} }; },
      executeCommand: async (name, ...a) => {
        if (name === 'vscode.diff') { diffCalls.push(a); return; }
        if (registeredCommands.has(name)) return registeredCommands.get(name)(...a);
      },
    },
  };

  const origLoad = Module._load;
  Module._load = function (request) {
    if (request === 'vscode') return mockVscode;
    return origLoad.apply(this, arguments);
  };
  try {
    const ext = require('./extension');
    const ctx = { extensionPath: __dirname, subscriptions: [] };
    ext.activate(ctx);

    // 1. Wszystkie 22 komendy z package.json są zarejestrowane!
    const pkg = require('./package.json');
    for (const c of pkg.contributes.commands) {
      assert(registeredCommands.has(c.command), `Brak komendy: ${c.command}`);
    }

    // 2. Sprawdź rozdzielone terminale: Agent vs Tools (Dashboard NIE wchodzi do terminala Agenta!)
    registeredCommands.get('harnessAi.runMiniTurbo')();
    registeredCommands.get('harnessAi.openDashboard')();
    assert(terminalsByName.has('Harness AI: Agent'), 'Brak terminala Agent');
    assert(terminalsByName.has('Harness AI: Tools'), 'Brak osobnego terminala Tools');
    assert(terminalsByName.get('Harness AI: Agent').cmds.every((c) => !c.includes('dashboard')));
    assert(terminalsByName.get('Harness AI: Tools').cmds.some((c) => c.includes('dashboard')));

    // 3. Sprawdź oddzielną kartę Trybu zatwierdzania oraz silniki Standalone Native w HTML panelu
    const fakeView = {
      webview: { options: {}, html: '', onDidReceiveMessage: () => {}, postMessage: () => {} },
    };
    webviewProvider.resolveWebviewView(fakeView);
    assert(fakeView.webview.html.includes('2. Tryb zatwierdzania i zakres zmian'));
    assert(fakeView.webview.html.includes('3. Model i tryb pracy'));
    assert(fakeView.webview.html.includes('Podgląd Diff + akceptacja bloków'));
    assert(fakeView.webview.html.includes('native-single'));
    assert(fakeView.webview.html.includes('native-dual'));

    // 4. Przetestuj Copilot Review: załaduj propozycję -> CodeLens dla 2 bloków -> akceptuj blok #1 -> odrzuć blok #2!
    const rm = codeLensProvider._rm;
    assert.strictEqual(rm.loadProposalsFromJson(propFile), 1);
    const lensesBefore = codeLensProvider.provideCodeLenses({ uri: { fsPath: sampleFile }, lineCount: 5 });
    assert(lensesBefore.some((l) => l.command.title.includes('Zaakceptuj blok #1')));
    assert(lensesBefore.some((l) => l.command.title.includes('Zaakceptuj blok #2')));

    await registeredCommands.get('harnessAi.openProposalDiff')(sampleFile);
    assert.strictEqual(diffCalls.length, 1);
    assert(contentProvider.provideTextDocumentContent(diffCalls[0][1]).includes('d = 40'));

    await registeredCommands.get('harnessAi.acceptHunk')(sampleFile, 1);
    const afterHunk1 = fs.readFileSync(sampleFile, 'utf8');
    assert(afterHunk1.includes('a = 10'), 'Blok #1 powinien być zapisany');
    assert(afterHunk1.includes('d = 4\n'), 'Blok #2 powinien wciąż czekać');

    registeredCommands.get('harnessAi.rejectHunk')(sampleFile, 1); // jedyny pozostały blok ma teraz id=1
    assert.strictEqual(rm.listSummaries().length, 0, 'Po odrzuceniu ostatniego bloku lista propozycji ma być pusta');

    // 4b. In-memory addProposal (używane przez silnik Standalone Native — zero plików JSON!)
    assert.strictEqual(
      rm.addProposal({ path: 'demo.py', abs_path: sampleFile, original: afterHunk1, updated: afterHunk1.replace('b = 2', 'b = 22') }),
      true
    );
    assert.strictEqual(rm.listSummaries().length, 1);
    rm.rejectAll(sampleFile);

    ext.deactivate();
  } finally {
    Module._load = origLoad;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }

  // 8. Testy silnika Standalone Native JS (v4.5.0: cdp_client, sandbox, agent_runner — 0 Python!)
  // 8a. assertLoopbackUrl + realny lokalny handshake i ramkowanie RFC 6455 w LoopbackWebSocket
  assert.throws(() => assertLoopbackUrl('http://10.0.0.5:9222'), /127\.0\.0\.1/);
  assert.strictEqual(buildConfig('qwen', { url: 'https://qwen.local' }).url, 'https://qwen.local');

  const wsSrv = net.createServer((sock) => {
    let upgraded = false;
    let buf = Buffer.alloc(0);
    sock.on('data', (chunk) => {
      if (!upgraded) {
        buf = Buffer.concat([buf, chunk]);
        const idx = buf.indexOf('\r\n\r\n');
        if (idx === -1) return;
        const head = buf.slice(0, idx).toString('utf8');
        const m = head.match(/Sec-WebSocket-Key:\s*(.+)/i);
        const accept = crypto.createHash('sha1').update((m ? m[1].trim() : '') + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
        sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
        upgraded = true;
        buf = buf.slice(idx + 4);
      } else {
        buf = Buffer.concat([buf, chunk]);
      }
      if (buf.length >= 6) {
        const len = buf[1] & 0x7f;
        const mk = buf.slice(2, 6);
        const pay = Buffer.from(buf.slice(6, 6 + len));
        for (let i = 0; i < pay.length; i++) pay[i] ^= mk[i & 3];
        // Odeślij ramkę tekstową (unmasked od serwera) z tym samym JSON-em
        const resp = Buffer.from(`ECHO:${pay.toString('utf8')}`, 'utf8');
        const hdr = Buffer.from([0x81, resp.length]);
        sock.write(Buffer.concat([hdr, resp]));
        buf = buf.slice(6 + len);
      }
    });
  });
  await new Promise((r) => wsSrv.listen(0, '127.0.0.1', r));
  try {
    const ws = new LoopbackWebSocket(`ws://127.0.0.1:${wsSrv.address().port}/devtools/page/1`);
    const got = new Promise((resolve) => { ws.onMessage = resolve; });
    await ws.connect();
    ws.sendText('{"ping":1}');
    assert.strictEqual(await got, 'ECHO:{"ping":1}');
    ws.close();
  } finally {
    await new Promise((r) => wsSrv.close(r));
  }

  // 8b. NativeWorkspaceSandbox: safePath, --only-file, strict PowerShell ALWAYS manual even in TURBO, copilot-review & autoCommit
  const sbTmp = fs.mkdtempSync(path.join(os.tmpdir(), 'harness_native_sb_'));
  try {
    fs.writeFileSync(path.join(sbTmp, 'app.py'), 'x = 1\ny = 2\n', 'utf8');
    fs.writeFileSync(path.join(sbTmp, 'other.py'), 'z = 3\n', 'utf8');
    const fakeApiKey = 'sk-' + '12345'.repeat(5);
    const fakeGhToken = 'ghp_' + '123456'.repeat(5);
    fs.writeFileSync(path.join(sbTmp, '.env'), `API_KEY=${fakeApiKey}\n`, 'utf8');
    fs.writeFileSync(path.join(sbTmp, 'CRITERIA.md'), '- [ ] AC-1: x musi równać się 10\n', 'utf8');
    fs.writeFileSync(path.join(sbTmp, 'check.ps1'), "Write-Output 'PS_NATIVE_OK'\n", 'utf8');

    assert.strictEqual(loadCriteriaFromWorkspace(sbTmp).length, 1);
    assert(redactSecrets(`token=${fakeGhToken}`).includes('[REDACTED'));

    const pwshAsks = [];
    const sbTurboStrict = new NativeWorkspaceSandbox({
      root: sbTmp,
      approvalMode: 'turbo',
      cmdPolicy: 'strict',
      allowPwsh: true,
      onlyFile: 'app.py',
      askApproval: async (req) => {
        pwshAsks.push(req);
        return 'no';
      },
    });
    // Blokady bezpieczeństwa
    assert.throws(() => sbTurboStrict.safePath('../outside.txt'), /poza katalog/);
    assert.throws(() => sbTurboStrict.safePath('.env'), /wrażliwy/);
    await assert.rejects(() => sbTurboStrict.writeFile('CRITERIA.md', 'x'), /chroniony/);
    await assert.rejects(() => sbTurboStrict.writeFile('other.py', 'x'), /only-file/);
    assert.throws(() => sbTurboStrict.validateCommand('curl https://evil.example'), /zablokowany/);
    assert.throws(() => sbTurboStrict.validateCommand('powershell -EncodedCommand AAAA'), /Niedozwolona/);
    assert.throws(() => sbTurboStrict.validateCommand('git push origin main'), /strict/);

    // Reguła strict: w strict PowerShell ZAWSZE pyta (allowTurbo === false), nawet w trybie TURBO!
    const psRes = await sbTurboStrict.runCommand('powershell -NoProfile -NonInteractive -File check.ps1');
    assert.strictEqual(psRes.ok, false);
    assert.strictEqual(pwshAsks.length, 1);
    assert.strictEqual(pwshAsks[0].kind, 'pwsh-strict');
    assert.strictEqual(pwshAsks[0].allowTurbo, false);

    // Copilot-review: zero zapisu na dysk, propozycja trafia do onProposal w pamięci
    const proposals = [];
    const sbReview = new NativeWorkspaceSandbox({
      root: sbTmp,
      approvalMode: 'copilot-review',
      cmdPolicy: 'strict',
      onlyFile: 'app.py',
      onProposal: (p) => proposals.push(p),
    });
    const rep = await sbReview.replaceInFile('app.py', '1 | x = 1', 'x = 10');
    assert.strictEqual(rep.ok, true);
    assert.strictEqual(rep.dry_run, true);
    assert.strictEqual(proposals.length, 1);
    assert(proposals[0].updated.includes('x = 10'));
    assert(fs.readFileSync(path.join(sbTmp, 'app.py'), 'utf8').includes('x = 1'), 'Disk nie może być zmieniony w copilot-review');

    // 8c. Native agent_runner: extractAction (Qwen <tool_call> + <think>) + Single + Dual + Git autoCommit
    const parsedAct = extractAction('<think>plan</think><tool_call>{"name":"read_file","arguments":{"path":"app.py",}}</tool_call>', []);
    assert.strictEqual(parsedAct.tool, 'read_file');
    assert.strictEqual(parsedAct.args.path, 'app.py');

    execFileSync('git', ['init', '-b', 'main'], { cwd: sbTmp, stdio: 'ignore' });
    execFileSync('git', ['config', 'user.name', 'Test'], { cwd: sbTmp, stdio: 'ignore' });
    execFileSync('git', ['config', 'user.email', 'test@local'], { cwd: sbTmp, stdio: 'ignore' });
    execFileSync('git', ['add', 'app.py', 'other.py'], { cwd: sbTmp, stdio: 'ignore' });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: sbTmp, stdio: 'ignore' });

    const mkMockDrv = (list) => {
      const q = [...list];
      return { async sendAndReceive() { return q.shift(); } };
    };
    const sbDev = new NativeWorkspaceSandbox({ root: sbTmp, approvalMode: 'turbo', cmdPolicy: 'strict' });
    const sbJudge = new NativeWorkspaceSandbox({ root: sbTmp, approvalMode: 'turbo', cmdPolicy: 'strict', judgeTestOnly: true });
    const dualRes = await runNativeDualTask({
      devDriver: mkMockDrv([
        { text: '', codeBlocks: [JSON.stringify({ tool: 'replace_in_file', args: { path: 'app.py', old_str: 'x = 1', new_str: 'x = 10' } })] },
        { text: '', codeBlocks: [JSON.stringify({ tool: 'done', args: { summary: 'Zmieniono x na 10' } })] },
      ]),
      judgeDriver: mkMockDrv([
        // Sędzia nie może modyfikować pliku produkcyjnego app.py!
        { text: '', codeBlocks: [JSON.stringify({ tool: 'write_file', args: { path: 'app.py', content: 'hack' } })] },
        { text: '', codeBlocks: [JSON.stringify({ tool: 'write_file', args: { path: 'test_app.py', content: 'import app\nassert app.x == 10\n' } })] },
        { text: '', codeBlocks: [JSON.stringify({ tool: 'run_command', args: { command: 'node -e "process.exit(0)"' } })] },
        { text: '', codeBlocks: [JSON.stringify({ tool: 'verdict', args: { approved: true, score: 10, summary: 'OK', issues: [], remaining_improvements: [] } })] },
      ]),
      devSandbox: sbDev,
      judgeSandbox: sbJudge,
      task: 'Zmień x na 10',
      untilApproved: true,
      autoCommit: true,
      autoCommitBranch: 'harness/native-test',
    });
    assert.strictEqual(dualRes.status, 'approved');
    assert(fs.readFileSync(path.join(sbTmp, 'app.py'), 'utf8').includes('x = 10'));
    const tracked = execFileSync('git', ['ls-files'], { cwd: sbTmp, encoding: 'utf8' });
    assert(!tracked.includes('.env'), '.env nie może trafić do auto-commit Git');
    assert(tracked.includes('test_app.py'));
  } finally {
    fs.rmSync(sbTmp, { recursive: true, force: true });
  }

  console.log('VSCODE_EXTENSION_JS_TESTS_OK (v4.5.0 all assertions passed)');
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
