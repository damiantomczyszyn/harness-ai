'use strict';

const { spawn } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const vscode = require('vscode');
const {
  buildHarnessCommand,
  buildSelectionPrompt,
  detectHarnessRepo,
  isToolAction,
  probeCdpHttp,
} = require('./command_builder');
const {
  applySingleHunk,
  computeHunks,
  formatHunkHoverMarkdown,
} = require('./review_engine');
const {
  BUILTIN_PROFILES,
  assertLoopbackUrl,
  buildConfig,
  listCdpTabs,
  NativeWebChatDriver,
} = require('./native/cdp_client');
const { NativeWorkspaceSandbox } = require('./native/sandbox');
const {
  loadCriteriaFromWorkspace,
  runNativeSingleTask,
  runNativeDualTask,
} = require('./native/agent_runner');

let agentTerminal = null;
let toolsTerminal = null;
let nativeOutput = null;
let activeProposalWatchPath = '';
const nativeRunState = {
  running: false,
  cancelled: false,
  statusText: '',
};

const DUAL_PRESET_MAP = {
  'qwen-dual': ['qwen', 'qwen'],
  'deepseek-dual': ['deepseek', 'deepseek'],
  'deepseek-gemini': ['deepseek', 'gemini'],
  'qwen-gemini': ['qwen', 'gemini'],
  'openwebui-dual': ['openwebui', 'openwebui'],
  'gemini-dual': ['gemini', 'gemini'],
};

function isNativeEdition(edition) {
  return edition === 'native-single' || edition === 'native-dual';
}

function getNativeOutput() {
  if (!nativeOutput && vscode.window.createOutputChannel) {
    nativeOutput = vscode.window.createOutputChannel('Harness AI (Native)');
  }
  return nativeOutput;
}

function nativeLog(line) {
  const ch = getNativeOutput();
  if (ch && ch.appendLine) ch.appendLine(String(line));
}

function findLocalBrowserExe() {
  const pf86 = process.env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)';
  const pf = process.env.ProgramFiles || 'C:\\Program Files';
  const localApp = process.env.LOCALAPPDATA || '';
  const candidates = [
    path.join(pf86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(pf, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(localApp, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(pf, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(pf86, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(localApp, 'Google', 'Chrome', 'Application', 'chrome.exe'),
  ];
  for (const c of candidates) {
    if (c && fs.existsSync(c)) return c;
  }
  return '';
}

function launchEdgeNative(cdpUrl, startUrl) {
  const parsed = assertLoopbackUrl(cdpUrl || 'http://127.0.0.1:9222');
  const port = Number(parsed.port) || 9222;
  const exe = findLocalBrowserExe();
  if (!exe) {
    throw new Error('Nie znaleziono Microsoft Edge ani Google Chrome w standardowych katalogach.');
  }
  const userDataDir = path.join(os.homedir(), '.web_agent_harness', 'browser-profile');
  fs.mkdirSync(userDataDir, { recursive: true });
  const args = [
    `--remote-debugging-port=${port}`,
    '--remote-debugging-address=127.0.0.1',
    `--user-data-dir=${userDataDir}`,
    '--no-first-run',
    '--no-default-browser-check',
  ];
  if (startUrl && /^https?:\/\//i.test(startUrl)) {
    args.push(startUrl);
  }
  const child = spawn(exe, args, { detached: true, stdio: 'ignore' });
  child.unref();
  return { exe, port, userDataDir };
}

function loadProfileOverrides(profileName, repoDir, workspace, qwenUrl) {
  const overrides = {};
  if (repoDir) {
    const profFile = path.join(repoDir, 'profiles.json');
    if (fs.existsSync(profFile)) {
      try {
        const all = JSON.parse(fs.readFileSync(profFile, 'utf8'));
        if (all && typeof all[profileName] === 'object') {
          Object.assign(overrides, all[profileName]);
        }
      } catch (_) {}
    }
  }
  if (workspace) {
    const cfgFile = path.join(workspace, '.harness.json');
    if (fs.existsSync(cfgFile)) {
      try {
        const hc = JSON.parse(fs.readFileSync(cfgFile, 'utf8'));
        if (hc && typeof hc === 'object') {
          if (hc.url && (!hc.profile || hc.profile === profileName)) overrides.url = hc.url;
          for (const k of ['input_selector', 'send_button_selector', 'assistant_msg_selector', 'stop_button_selector', 'code_block_selector', 'frame_selector', 'input_type']) {
            if (hc[k] && (!hc.profile || hc.profile === profileName)) overrides[k] = hc[k];
          }
        }
      } catch (_) {}
    }
  }
  if (profileName === 'qwen' && qwenUrl && String(qwenUrl).trim()) {
    overrides.url = String(qwenUrl).trim();
  }
  return buildConfig(profileName, overrides);
}

function getConfig() {
  return vscode.workspace.getConfiguration('harnessAi');
}

function getWorkspacePath() {
  const folders = vscode.workspace.workspaceFolders;
  if (!folders || folders.length === 0) return '';
  return folders[0].uri.fsPath;
}

function resolveRepoDir(context) {
  const cfg = getConfig();
  return detectHarnessRepo(cfg.get('repoPath', ''), getWorkspacePath(), context.extensionPath);
}

/**
 * Dwa osobne terminale: Agent nigdy nie koliduje z narzędziami (Dashboard / Doctor / Compliance).
 */
function getOrCreateTerminal(kind, cwd) {
  if (kind === 'tools') {
    if (toolsTerminal && toolsTerminal.exitStatus === undefined) return toolsTerminal;
    toolsTerminal = vscode.window.createTerminal({ name: 'Harness AI: Tools', cwd: cwd || undefined });
    return toolsTerminal;
  }
  if (agentTerminal && agentTerminal.exitStatus === undefined) return agentTerminal;
  agentTerminal = vscode.window.createTerminal({ name: 'Harness AI: Agent', cwd: cwd || undefined });
  return agentTerminal;
}

function writeTempFile(prefix, ext, content) {
  const fname = `${prefix}_${Date.now()}_${crypto.randomBytes(3).toString('hex')}.${ext}`;
  const fullPath = path.join(os.tmpdir(), fname);
  fs.writeFileSync(fullPath, String(content || ''), 'utf8');
  return fullPath;
}

function collectEditorContext() {
  const editor = vscode.window.activeTextEditor;
  const ws = getWorkspacePath();
  if (!editor) {
    return { relPath: '', absPath: '', startLine: 0, endLine: 0, selectedText: '', diagnostics: [] };
  }
  const doc = editor.document;
  const absPath = doc.uri.fsPath;
  const relPath = ws ? path.relative(ws, absPath).replace(/\\/g, '/') : path.basename(absPath);
  const sel = editor.selection;
  const hasSel = sel && !sel.isEmpty;
  const startLine = hasSel ? sel.start.line + 1 : 1;
  const endLine = hasSel ? sel.end.line + 1 : Math.min(doc.lineCount, 120);
  const selectedText = hasSel ? doc.getText(sel) : '';

  const rawDiags = vscode.languages.getDiagnostics(doc.uri) || [];
  const sevMap = { 0: 'Error', 1: 'Warning', 2: 'Info', 3: 'Hint' };
  const diagnostics = rawDiags
    .filter((d) => d.severity <= 1)
    .map((d) => ({
      line: (d.range && d.range.start ? d.range.start.line : 0) + 1,
      severity: sevMap[d.severity] || 'Error',
      message: String(d.message || ''),
    }));

  return { relPath, absPath, startLine, endLine, selectedText, diagnostics };
}

// =============================================================================
// NATYWNY SILNIK RECENZJI COPILOT-STYLE (Diff Editor + CodeLens per blok + Hover)
// =============================================================================

class ProposalReviewManager {
  constructor() {
    /** @type {Map<string, {absPath: string, relPath: string, proposedText: string, hunks: any[]}>} */
    this.byFileKey = new Map();
    this._onDidChangeEmitter = new vscode.EventEmitter();
    this.onDidChange = this._onDidChangeEmitter.event;
    this._decoType = vscode.window.createTextEditorDecorationType
      ? vscode.window.createTextEditorDecorationType({
          isWholeLine: true,
          backgroundColor: 'rgba(46, 160, 67, 0.16)',
          borderWidth: '0 0 0 3px',
          borderStyle: 'solid',
          borderColor: '#2ea043',
        })
      : null;
  }

  _key(fsPath) {
    return path.resolve(fsPath).toLowerCase();
  }

  loadProposalsFromJson(jsonPath) {
    if (!fs.existsSync(jsonPath)) return 0;
    let parsed;
    try {
      parsed = JSON.parse(fs.readFileSync(jsonPath, 'utf8'));
    } catch (_) {
      return 0;
    }
    const items = Array.isArray(parsed && parsed.proposals) ? parsed.proposals : [];
    let loaded = 0;
    for (const item of items) {
      if (this._upsertProposal(item)) loaded += 1;
    }
    if (loaded > 0) {
      this._notifyChanged();
    }
    return loaded;
  }

  _upsertProposal(item) {
    if (!item || !item.abs_path || typeof item.updated !== 'string') return false;
    const absPath = path.resolve(item.abs_path);
    const currentText = fs.existsSync(absPath) ? fs.readFileSync(absPath, 'utf8') : (item.original || '');
    const hunks = computeHunks(currentText, item.updated);
    if (hunks.length === 0) return false;
    this.byFileKey.set(this._key(absPath), {
      absPath,
      relPath: item.path || path.basename(absPath),
      proposedText: item.updated,
      hunks,
    });
    return true;
  }

  /**
   * Bezpośredni odbiór propozycji w pamięci z silnika Standalone Native (zero plików tymczasowych).
   */
  addProposal(item) {
    if (!this._upsertProposal(item)) return false;
    this._notifyChanged();
    return true;
  }

  getEntry(fsPath) {
    return this.byFileKey.get(this._key(fsPath)) || null;
  }

  listSummaries() {
    const out = [];
    for (const e of this.byFileKey.values()) {
      out.push({ absPath: e.absPath, relPath: e.relPath, hunksCount: e.hunks.length });
    }
    return out;
  }

  _recomputeForFile(absPath, currentText) {
    const entry = this.getEntry(absPath);
    if (!entry) return;
    const hunks = computeHunks(currentText, entry.proposedText);
    if (hunks.length === 0) {
      this.byFileKey.delete(this._key(absPath));
    } else {
      entry.hunks = hunks;
    }
    this._notifyChanged();
  }

  async openDiff(absPath) {
    const entry = this.getEntry(absPath);
    if (!entry) {
      vscode.window.showInformationMessage('Harness AI: Brak oczekujących zmian dla tego pliku.');
      return;
    }
    const origUri = vscode.Uri.file(entry.absPath);
    const propUri = vscode.Uri.parse(`harness-proposed:${encodeURIComponent(entry.absPath)}`);
    await vscode.commands.executeCommand(
      'vscode.diff',
      origUri,
      propUri,
      `Harness AI Podgląd: ${entry.relPath} (Oryginał ↔ Propozycja)`
    );
  }

  async acceptHunk(absPath, hunkId) {
    const entry = this.getEntry(absPath);
    if (!entry) return false;
    const hunk = entry.hunks.find((h) => h.id === hunkId);
    if (!hunk) return false;

    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(entry.absPath));
    const currentText = doc.getText();
    const nextText = applySingleHunk(currentText, hunk);
    await this._replaceWholeDocument(doc, nextText);
    this._recomputeForFile(entry.absPath, nextText);
    return true;
  }

  rejectHunk(absPath, hunkId) {
    const entry = this.getEntry(absPath);
    if (!entry) return false;
    const idx = entry.hunks.findIndex((h) => h.id === hunkId);
    if (idx === -1) return false;
    // Zbuduj nową wersję proposedText bez odrzuconego hunku (zostają pozostałe)
    const remaining = entry.hunks.filter((h) => h.id !== hunkId);
    if (remaining.length === 0) {
      this.byFileKey.delete(this._key(entry.absPath));
    } else {
      const currentText = fs.existsSync(entry.absPath) ? fs.readFileSync(entry.absPath, 'utf8') : '';
      let rebuilt = currentText;
      // Stosuj pozostałe hunki od końca, żeby indeksy linii się nie przesuwały
      for (const h of [...remaining].sort((a, b) => b.origStart - a.origStart)) {
        rebuilt = applySingleHunk(rebuilt, h);
      }
      entry.proposedText = rebuilt;
      entry.hunks = computeHunks(currentText, rebuilt);
    }
    this._notifyChanged();
    return true;
  }

  async acceptAll(absPath) {
    const entry = this.getEntry(absPath);
    if (!entry) return false;
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(entry.absPath));
    await this._replaceWholeDocument(doc, entry.proposedText);
    this.byFileKey.delete(this._key(entry.absPath));
    this._notifyChanged();
    return true;
  }

  rejectAll(absPath) {
    if (!this.byFileKey.has(this._key(absPath))) return false;
    this.byFileKey.delete(this._key(absPath));
    this._notifyChanged();
    return true;
  }

  async _replaceWholeDocument(doc, newText) {
    const edit = new vscode.WorkspaceEdit();
    const lastLine = Math.max(0, doc.lineCount - 1);
    const lastChar = doc.lineCount > 0 ? doc.lineAt(lastLine).text.length : 0;
    const fullRange = new vscode.Range(0, 0, lastLine, lastChar);
    edit.replace(doc.uri, fullRange, newText);
    await vscode.workspace.applyEdit(edit);
    if (doc.save) await doc.save();
  }

  refreshDecorations(editor) {
    if (!editor || !this._decoType || !editor.setDecorations) return;
    const entry = this.getEntry(editor.document.uri.fsPath);
    if (!entry) {
      editor.setDecorations(this._decoType, []);
      return;
    }
    const decos = entry.hunks.map((h) => {
      const start = Math.max(0, Math.min(editor.document.lineCount - 1, h.origStart));
      const end = Math.max(start, Math.min(editor.document.lineCount - 1, Math.max(h.origStart, h.origEnd - 1)));
      const hover = vscode.MarkdownString ? new vscode.MarkdownString(formatHunkHoverMarkdown(h)) : formatHunkHoverMarkdown(h);
      return { range: new vscode.Range(start, 0, end, 0), hoverMessage: hover };
    });
    editor.setDecorations(this._decoType, decos);
  }

  _notifyChanged() {
    this._onDidChangeEmitter.fire();
    const visible = vscode.window.visibleTextEditors || (vscode.window.activeTextEditor ? [vscode.window.activeTextEditor] : []);
    for (const ed of visible) {
      this.refreshDecorations(ed);
    }
  }

  dispose() {
    if (this._decoType && this._decoType.dispose) this._decoType.dispose();
    this._onDidChangeEmitter.dispose();
  }
}

class ProposalContentProvider {
  constructor(reviewManager) {
    this._rm = reviewManager;
    this._onDidChange = new vscode.EventEmitter();
    this.onDidChange = this._onDidChange.event;
    this._rm.onDidChange(() => {
      for (const s of this._rm.listSummaries()) {
        this._onDidChange.fire(vscode.Uri.parse(`harness-proposed:${encodeURIComponent(s.absPath)}`));
      }
    });
  }

  provideTextDocumentContent(uri) {
    const absPath = decodeURIComponent(uri.path || '');
    const entry = this._rm.getEntry(absPath);
    if (entry) return entry.proposedText;
    return fs.existsSync(absPath) ? fs.readFileSync(absPath, 'utf8') : '';
  }
}

class HarnessReviewCodeLensProvider {
  constructor(reviewManager) {
    this._rm = reviewManager;
    this.onDidChangeCodeLenses = reviewManager.onDidChange;
  }

  provideCodeLenses(document) {
    const entry = this._rm.getEntry(document.uri.fsPath);
    if (!entry || entry.hunks.length === 0) return [];
    const lenses = [];
    for (const h of entry.hunks) {
      const line = Math.max(0, Math.min(Math.max(0, document.lineCount - 1), h.origStart));
      const range = new vscode.Range(line, 0, line, 0);
      lenses.push(
        new vscode.CodeLens(range, {
          title: `✓ Zaakceptuj blok #${h.id} (+${h.added}/-${h.removed})`,
          command: 'harnessAi.acceptHunk',
          arguments: [entry.absPath, h.id],
        }),
        new vscode.CodeLens(range, {
          title: `✗ Odrzuć blok #${h.id}`,
          command: 'harnessAi.rejectHunk',
          arguments: [entry.absPath, h.id],
        }),
        new vscode.CodeLens(range, {
          title: '⇄ Podgląd Diff',
          command: 'harnessAi.openProposalDiff',
          arguments: [entry.absPath],
        })
      );
    }
    // Zbiorcze akcje na górze pliku (nad 1. hunkiem)
    const firstLine = Math.max(0, Math.min(Math.max(0, document.lineCount - 1), entry.hunks[0].origStart));
    const topRange = new vscode.Range(firstLine, 0, firstLine, 0);
    lenses.push(
      new vscode.CodeLens(topRange, {
        title: `✓ Zaakceptuj cały plik (${entry.hunks.length} zm.)`,
        command: 'harnessAi.acceptFileProposal',
        arguments: [entry.absPath],
      }),
      new vscode.CodeLens(topRange, {
        title: '✗ Odrzuć wszystko',
        command: 'harnessAi.rejectFileProposal',
        arguments: [entry.absPath],
      })
    );
    return lenses;
  }
}

// =============================================================================
// URUCHAMIANIE KOMEND + WATCHER PROPOZYCJI COPILOT-REVIEW
// =============================================================================

function startProposalWatcher(jsonPath, reviewManager, onLoaded) {
  if (activeProposalWatchPath) {
    try { fs.unwatchFile(activeProposalWatchPath); } catch (_) {}
  }
  activeProposalWatchPath = jsonPath;
  let lastMtime = 0;
  fs.watchFile(jsonPath, { interval: 600 }, (curr) => {
    if (!curr || curr.mtimeMs <= 0 || curr.mtimeMs === lastMtime) return;
    lastMtime = curr.mtimeMs;
    const count = reviewManager.loadProposalsFromJson(jsonPath);
    if (count > 0) {
      if (onLoaded) onLoaded();
      const first = reviewManager.listSummaries()[0];
      if (first) {
        vscode.window
          .showInformationMessage(
            `Harness AI przygotował propozycję zmian dla ${first.relPath} (${first.hunksCount} bloków). Kliknij CodeLens nad kodem lub otwórz Diff.`,
            'Otwórz Diff',
            'Zaakceptuj wszystko'
          )
          .then((pick) => {
            if (pick === 'Otwórz Diff') reviewManager.openDiff(first.absPath);
            else if (pick === 'Zaakceptuj wszystko') reviewManager.acceptAll(first.absPath);
          });
      }
    }
  });
}

async function runNativeToolAction(context, merged, onStateChanged) {
  const ch = getNativeOutput();
  const action = merged.action;
  const cdpUrl = merged.cdpUrl || 'http://127.0.0.1:9222';
  const profile = merged.profile || 'qwen';
  const ws = merged.workspace || '';
  const repoDir = merged.repoDir || '';

  if (action === 'browser') {
    const profCfg = loadProfileOverrides(profile, repoDir, ws, merged.qwenUrl);
    const info = launchEdgeNative(cdpUrl, profCfg.url || '');
    nativeLog(`[EDGE NATIVE] Uruchomiono ${path.basename(info.exe)} na 127.0.0.1:${info.port} (profil: ${info.userDataDir})`);
    vscode.window.showInformationMessage(`Harness AI (Native): Uruchomiono Edge CDP na 127.0.0.1:${info.port}. Zaloguj się na czat AI w otwartym oknie.`);
    if (onStateChanged) setTimeout(onStateChanged, 1800);
    return true;
  }

  if (action === 'tabs') {
    if (ch && ch.show) ch.show(true);
    const tabs = await listCdpTabs(cdpUrl);
    nativeLog(`\n=== OTWARTE KARTY CDP (${cdpUrl}) ===`);
    if (tabs.length === 0) {
      nativeLog('  (brak otwartych kart)');
    } else {
      for (const t of tabs) {
        nativeLog(`  ${t.index}. ${t.url}  (${t.title || 'bez tytułu'})`);
      }
    }
    vscode.window.showInformationMessage(`Harness AI (Native): Znaleziono ${tabs.length} otwartych kart CDP (szczegóły w Output -> Harness AI (Native)).`);
    return true;
  }

  if (action === 'check') {
    if (ch && ch.show) ch.show(true);
    const profCfg = loadProfileOverrides(profile, repoDir, ws, merged.qwenUrl);
    const driver = new NativeWebChatDriver(profCfg, { cdpUrl, log: nativeLog });
    try {
      await driver.start();
      const res = await driver.checkDom();
      nativeLog(`[CHECK NATIVE] profil=${profile} | URL=${res.url} | input=${res.input_count} | msgs=${res.msg_count} | wynik=${res.ok ? 'OK' : 'BRAK INPUT'}`);
      if (res.ok) {
        vscode.window.showInformationMessage(`Harness AI (Native): DOM gotowy! (${res.url}, pola=${res.input_count}, wiadomości=${res.msg_count})`);
      } else {
        vscode.window.showWarningMessage(`Harness AI (Native): Nie znaleziono pola czatu dla profilu '${profile}' na ${res.url}.`);
      }
    } finally {
      driver.close();
    }
    return true;
  }

  if (action === 'init') {
    if (!ws) {
      vscode.window.showWarningMessage('Harness AI: Otwórz folder projektu (File -> Open Folder) przed Init.');
      return true;
    }
    const cfgPath = path.join(ws, '.harness.json');
    const critPath = path.join(ws, 'CRITERIA.md');
    const created = [];
    if (!fs.existsSync(cfgPath)) {
      fs.writeFileSync(
        cfgPath,
        JSON.stringify(
          {
            profile,
            url: merged.qwenUrl || '',
            cmd_policy: merged.cmdPolicy || 'strict',
            allow_pwsh: Boolean(merged.allowPwsh),
            auto_commit_branch: merged.autoCommitBranch || 'harness/work',
          },
          null,
          2
        ) + '\n',
        'utf8'
      );
      created.push('.harness.json');
    }
    if (!fs.existsSync(critPath)) {
      fs.writeFileSync(
        critPath,
        '# Kryteria akceptacji projektu (CRITERIA.md)\n\n- [ ] AC-1: Wszystkie testy kończą się exit_code == 0\n- [ ] AC-2: Przypadki brzegowe są obsłużone i pokryte testem\n',
        'utf8'
      );
      created.push('CRITERIA.md');
    }
    vscode.window.showInformationMessage(
      created.length
        ? `Harness AI (Native): Utworzono ${created.join(', ')} w katalogu projektu.`
        : 'Harness AI (Native): Pliki .harness.json oraz CRITERIA.md już istnieją.'
    );
    if (onStateChanged) onStateChanged();
    return true;
  }

  if (action === 'doctor' || action === 'compliance') {
    if (ch && ch.show) ch.show(true);
    const cdp = await probeCdpHttp(cdpUrl);
    const browserExe = findLocalBrowserExe();
    nativeLog('\n================ HARNESS-AI NATIVE COMPLIANCE & DOCTOR (v4.5.0) ================');
    nativeLog(`Host runtime:   Node.js ${process.version} (wewnątrz podpisanego cyfrowo VS Code Extension Host)`);
    nativeLog('Zależności npm: 0 (100% Node.js stdlib: http, net, crypto, fs, child_process, path)');
    nativeLog('Python / .venv: NIE WYMAGANE (tryb Standalone Native z 1 pliku .vsix)');
    nativeLog(`Repo Python:    ${repoDir || '(nie zainstalowano — tryb 1-plikowy .vsix)'}`);
    nativeLog(`Przeglądarka:   ${browserExe || 'BRAK'}`);
    nativeLog(`CDP Loopback:   ${cdpUrl} -> ${cdp.ready ? 'ONLINE (' + cdp.browser + ')' : 'OFFLINE'}`);
    nativeLog('Sieć:           WYŁĄCZNIE 127.0.0.1 / localhost (twarda blokada w assertLoopbackUrl)');
    nativeLog('Polityka strict: PowerShell ZAWSZE wymaga ręcznej zgody (nawet w TURBO)');
    nativeLog('Licencja:       MIT (100% permissive / commercial-free, zero GPL/AGPL)');
    nativeLog('================================================================================');
    vscode.window.showInformationMessage('Harness AI (Native): Raport Compliance & Doctor zapisano w Output -> Harness AI (Native).');
    return true;
  }

  return false;
}

async function pickCdpTabInteractive(cdpUrl, label, excludeId = '') {
  const tabs = (await listCdpTabs(cdpUrl)).filter((t) => t.id !== excludeId);
  if (tabs.length === 0) {
    throw new Error(`Brak otwartych kart CDP na ${cdpUrl}. Otwórz czat AI w Edge i spróbuj ponownie.`);
  }
  const items = tabs.map((t) => ({
    label: `${t.index}. ${t.title || '(bez tytułu)'}`,
    description: t.url,
    tabId: t.id,
  }));
  const picked = await vscode.window.showQuickPick(items, {
    placeHolder: `Wybierz otwartą kartę Edge dla roli: ${label}`,
  });
  return picked ? picked.tabId : null;
}

async function runNativeAgent(context, merged, reviewManager, onStateChanged) {
  if (nativeRunState.running) {
    const pick = await vscode.window.showWarningMessage(
      `Harness AI (Native) już pracuje (${nativeRunState.statusText || 'w toku'}). Zatrzymać bieżące zadanie?`,
      'Zatrzymaj agenta',
      'Zostaw'
    );
    if (pick === 'Zatrzymaj agenta') {
      nativeRunState.cancelled = true;
      nativeLog('[STOP] Wysłano sygnał zatrzymania agenta Native...');
    }
    return '';
  }

  if (!merged.workspace) {
    vscode.window.showErrorMessage('Harness AI: Najpierw otwórz folder projektu (File -> Open Folder) w VS Code.');
    return '';
  }

  let task = (merged.promptText || '').trim();
  if (!task) {
    const input = await vscode.window.showInputBox({
      prompt: `Zadanie dla silnika Standalone Native (${merged.edition} | ${merged.approvalMode})`,
      placeHolder: 'np. Napraw błędy w aplikacji i potwierdź przejście testów',
    });
    if (!input || !input.trim()) return '';
    task = input.trim();
  }

  const ch = getNativeOutput();
  if (ch && ch.show) ch.show(true);

  const cdpUrl = merged.cdpUrl || 'http://127.0.0.1:9222';
  const isDual = merged.edition === 'native-dual';
  const approvalMode = merged.approvalMode || 'approve';

  nativeRunState.running = true;
  nativeRunState.cancelled = false;
  nativeRunState.statusText = 'Łączenie z Edge CDP...';
  if (onStateChanged) onStateChanged();

  const driversToClose = [];
  try {
    const askApproval = async (req) => {
      nativeLog(`[ZGODA?] ${req.title}\n${req.detail}`);
      const buttons = req.allowTurbo ? ['Tak (raz)', 'Nie', 'Przełącz na TURBO'] : ['Tak (raz)', 'Nie'];
      const picked = await vscode.window.showInformationMessage(
        `Harness AI: ${req.title}`,
        { modal: true, detail: String(req.detail || '').slice(0, 1500) },
        ...buttons
      );
      if (picked === 'Przełącz na TURBO') return 'turbo';
      if (picked === 'Tak (raz)') return 'yes';
      return 'no';
    };

    const onProposal = (prop) => {
      if (!reviewManager) return;
      if (reviewManager.addProposal(prop)) {
        if (onStateChanged) onStateChanged();
        vscode.window
          .showInformationMessage(
            `Harness AI (Native) przygotował propozycję zmian dla ${prop.path}. Otwórz Diff lub użyj CodeLens nad kodem.`,
            'Otwórz Diff',
            'Zaakceptuj wszystko'
          )
          .then((pick) => {
            if (pick === 'Otwórz Diff') reviewManager.openDiff(prop.abs_path);
            else if (pick === 'Zaakceptuj wszystko') reviewManager.acceptAll(prop.abs_path);
          });
      }
    };

    const setStatus = (txt) => {
      nativeRunState.statusText = txt;
      if (onStateChanged) onStateChanged();
    };

    if (!isDual) {
      const profCfg = loadProfileOverrides(merged.profile || 'qwen', merged.repoDir, merged.workspace, merged.qwenUrl);
      let tabId = '';
      if (merged.pickTabs) {
        tabId = await pickCdpTabInteractive(cdpUrl, 'Agent (Single-Chat)');
        if (!tabId) return '';
      }
      const driver = new NativeWebChatDriver(profCfg, { cdpUrl, tabId, log: nativeLog });
      driversToClose.push(driver);
      nativeLog(`\n[NATIVE SINGLE v4.5.0] Workspace=${merged.workspace} | profil=${profCfg.name} | tryb=${approvalMode} | policy=${merged.cmdPolicy}`);
      await driver.start();

      const sandbox = new NativeWorkspaceSandbox({
        root: merged.workspace,
        approvalMode,
        cmdPolicy: approvalMode === 'plan' ? 'readonly' : (merged.cmdPolicy || 'strict'),
        allowPwsh: Boolean(merged.allowPwsh),
        onlyFile: merged.onlyFile || '',
        askApproval,
        onProposal,
        log: nativeLog,
      });
      const criteria = loadCriteriaFromWorkspace(merged.workspace);
      const res = await runNativeSingleTask({
        driver,
        sandbox,
        task,
        criteria,
        autoCommit: Boolean(merged.autoCommit),
        autoCommitBranch: merged.autoCommitBranch || '',
        isCancelled: () => nativeRunState.cancelled,
        onStatus: setStatus,
        log: nativeLog,
      });
      vscode.window.showInformationMessage(`Harness AI (Native): Zakończono [${res.status}] — ${String(res.summary || '').slice(0, 140)}`);
      return res.status;
    }

    // --- NATIVE DUAL-CHAT (DEV + SĘDZIA/TESTER) ---
    const [devProf, judgeProf] = DUAL_PRESET_MAP[merged.dualPreset] || [merged.profile || 'qwen', merged.profile || 'qwen'];
    const devCfg = loadProfileOverrides(devProf, merged.repoDir, merged.workspace, merged.qwenUrl);
    const judgeCfg = loadProfileOverrides(judgeProf, merged.repoDir, merged.workspace, merged.qwenUrl);

    let devTabId = '';
    let judgeTabId = '';
    if (merged.pickTabs) {
      devTabId = await pickCdpTabInteractive(cdpUrl, `DEV (${devProf})`);
      if (!devTabId) return '';
      judgeTabId = await pickCdpTabInteractive(cdpUrl, `SĘDZIA/TESTER (${judgeProf})`, devTabId);
      if (!judgeTabId) return '';
    }

    const devDriver = new NativeWebChatDriver(devCfg, { cdpUrl, tabId: devTabId, forceNew: !devTabId, log: nativeLog });
    driversToClose.push(devDriver);
    nativeLog(`\n[NATIVE DUAL v4.5.0] Workspace=${merged.workspace} | DEV=${devProf} | JUDGE=${judgeProf} | tryb=${approvalMode} | policy=${merged.cmdPolicy}`);
    await devDriver.start();

    const judgeDriver = new NativeWebChatDriver(judgeCfg, {
      cdpUrl,
      tabId: judgeTabId,
      forceNew: !judgeTabId,
      excludeIds: devDriver.tab ? [devDriver.tab.id] : [],
      log: nativeLog,
    });
    driversToClose.push(judgeDriver);
    await judgeDriver.start();

    const devSandbox = new NativeWorkspaceSandbox({
      root: merged.workspace,
      approvalMode,
      cmdPolicy: merged.cmdPolicy || 'strict',
      allowPwsh: Boolean(merged.allowPwsh),
      onlyFile: merged.onlyFile || '',
      askApproval,
      onProposal,
      log: nativeLog,
    });
    const judgeSandbox = new NativeWorkspaceSandbox({
      root: merged.workspace,
      approvalMode: approvalMode === 'copilot-review' ? 'approve' : approvalMode,
      cmdPolicy: merged.cmdPolicy || 'strict',
      allowPwsh: Boolean(merged.allowPwsh),
      judgeTestOnly: true,
      askApproval,
      onProposal,
      log: nativeLog,
    });

    const res = await runNativeDualTask({
      devDriver,
      judgeDriver,
      devSandbox,
      judgeSandbox,
      task,
      untilApproved: Boolean(merged.untilApproved),
      autoCommit: Boolean(merged.autoCommit),
      autoCommitBranch: merged.autoCommitBranch || '',
      isCancelled: () => nativeRunState.cancelled,
      onStatus: setStatus,
      log: nativeLog,
    });
    vscode.window.showInformationMessage(`Harness AI (Native Dual): Zakończono [${res.status}] po ${res.rounds || 0} rundach.`);
    return res.status;
  } catch (err) {
    nativeLog(`[BŁĄD NATIVE] ${err.message || err}`);
    vscode.window.showErrorMessage(`Harness AI (Native): ${err.message || err}`);
    return 'error';
  } finally {
    for (const d of driversToClose) {
      try { d.close(); } catch (_) {}
    }
    nativeRunState.running = false;
    nativeRunState.cancelled = false;
    nativeRunState.statusText = '';
    if (onStateChanged) onStateChanged();
  }
}

function runCommandInTerminal(context, opts, reviewManager, onProposalsChanged) {
  try {
    const cfg = getConfig();
    const repoDir = resolveRepoDir(context);
    const workspace = getWorkspacePath();
    const merged = {
      repoDir,
      workspace,
      edition: cfg.get('defaultEngine', 'native-single'),
      profile: cfg.get('defaultProfile', 'qwen'),
      qwenUrl: cfg.get('qwenUrl', ''),
      dualPreset: cfg.get('dualPreset', 'deepseek-dual'),
      cmdPolicy: cfg.get('cmdPolicy', 'strict'),
      approvalMode: cfg.get('approvalMode', 'approve'),
      cdpUrl: cfg.get('cdpUrl', 'http://127.0.0.1:9222'),
      allowPwsh: cfg.get('allowPwsh', true),
      autoVerify: cfg.get('autoVerify', true),
      untilApproved: cfg.get('untilApproved', true),
      autoCommit: cfg.get('autoCommit', true),
      autoCommitBranch: cfg.get('autoCommitBranch', 'harness/work'),
      ...opts,
    };

    if (merged.onlyActiveFile && !merged.onlyFile) {
      const edCtx = collectEditorContext();
      if (!edCtx.relPath) {
        vscode.window.showWarningMessage('Harness AI: Otwórz plik w edytorze, aby użyć opcji „Tylko aktywny plik”.');
        return '';
      }
      merged.onlyFile = edCtx.relPath;
    }

    // 1) Narzędzia pomocnicze: jeśli brak repo Pythona lub wybrano tryb Standalone Native, działaj bez terminala Pythona
    if (isToolAction(merged) && (isNativeEdition(merged.edition) || !repoDir)) {
      if (merged.action !== 'dashboard') {
        runNativeToolAction(context, merged, onProposalsChanged).catch((err) => {
          vscode.window.showErrorMessage(`Harness AI (Native): ${err.message || err}`);
        });
        return `native:${merged.action}`;
      }
      if (!repoDir) {
        vscode.window.showInformationMessage('Harness AI: Dashboard HTML wymaga otwartego repozytorium Python harness-ai (tryb Standalone Native loguje statystyki w Output -> Harness AI (Native)).');
        return '';
      }
    }

    // 2) Uruchomienie agenta: silnik Standalone Native (0 Python, 0 .venv)
    if (!isToolAction(merged) && isNativeEdition(merged.edition)) {
      runNativeAgent(context, merged, reviewManager, onProposalsChanged);
      return `native:${merged.edition}`;
    }

    // 3) Uruchomienie agenta lub narzędzia: otwarty kod Python CLI (w dedykowanym terminalu)
    if (!isToolAction(merged) && merged.approvalMode === 'copilot-review') {
      const propPath = path.join(os.tmpdir(), `harness_proposal_${Date.now()}_${crypto.randomBytes(3).toString('hex')}.json`);
      merged.proposalOut = propPath;
      if (reviewManager) {
        startProposalWatcher(propPath, reviewManager, onProposalsChanged);
      }
    }

    if (merged.promptText) {
      const isMini = merged.edition === 'minimal' || merged.edition === 'mini-approve' || merged.edition === 'mini-turbo';
      if (isMini) {
        merged.taskText = merged.promptText;
      } else {
        merged.taskFile = writeTempFile('harness_vsc_task', 'txt', merged.promptText);
      }
    }

    const psCmd = buildHarnessCommand(merged);
    const termKind = isToolAction(merged) ? 'tools' : 'agent';
    const term = getOrCreateTerminal(termKind, workspace || repoDir);
    term.show(true);
    term.sendText(psCmd, true);
    return psCmd;
  } catch (err) {
    vscode.window.showErrorMessage(`Harness AI: ${err.message || err}`);
    return '';
  }
}

async function runSelectionFix(context, edition, approvalMode, onlyActiveFile, reviewManager, onProposalsChanged) {
  const ctx = collectEditorContext();
  if (!ctx.relPath) {
    vscode.window.showWarningMessage('Harness AI: Otwórz plik w edytorze, aby przekazać kontekst agentowi.');
    return;
  }
  const modeLabel = approvalMode === 'copilot-review' ? 'Podgląd Diff + akceptacja bloków' : `${edition} / ${approvalMode}`;
  const instruction = await vscode.window.showInputBox({
    prompt: `Zadanie dla agenta (${modeLabel}) na pliku ${ctx.relPath}`,
    placeHolder: 'np. Napraw błąd, zrefaktoryzuj metodę lub dodaj walidację danych',
    value: ctx.diagnostics.length > 0
      ? 'Napraw wszystkie zgłoszone błędy kompilacji/lintera w tym pliku.'
      : 'Zaproponuj poprawę zaznaczonego fragmentu kodu i wyjaśnij zmianę.',
  });
  if (instruction === undefined) return;
  const promptText = buildSelectionPrompt({ ...ctx, instruction, onlyFile: onlyActiveFile });
  runCommandInTerminal(
    context,
    {
      edition,
      approvalMode,
      onlyFile: onlyActiveFile ? ctx.relPath : '',
      promptText,
    },
    reviewManager,
    onProposalsChanged
  );
}

// =============================================================================
// PANEL BOCZNY WEBVIEW (ROZDZIELONY TRYB ZATWIERDZANIA OD MODELI I TRYBU PRACY)
// =============================================================================

class HarnessPanelProvider {
  constructor(context, statusBarRefresh, reviewManager) {
    this._context = context;
    this._statusBarRefresh = statusBarRefresh;
    this._reviewManager = reviewManager;
    this._view = null;
    this._reviewManager.onDidChange(() => this._postState());
  }

  resolveWebviewView(webviewView) {
    this._view = webviewView;
    webviewView.webview.options = { enableScripts: true };
    webviewView.webview.html = this._renderHtml();

    webviewView.webview.onDidReceiveMessage(async (msg) => {
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'refreshState') {
        await this._postState();
        return;
      }
      if (msg.type === 'stopNative') {
        await vscode.commands.executeCommand('harnessAi.stopNativeAgent');
        await this._postState();
        return;
      }
      if (msg.type === 'openNativeLogs') {
        await vscode.commands.executeCommand('harnessAi.openNativeLogs');
        return;
      }
      if (msg.type === 'attachEditor') {
        const ctx = collectEditorContext();
        const prompt = buildSelectionPrompt({
          ...ctx,
          instruction: msg.currentPrompt || 'Popraw zaznaczony fragment i zweryfikuj testami.',
          onlyFile: Boolean(msg.onlyActiveFile),
        });
        webviewView.webview.postMessage({ type: 'setPrompt', prompt });
        return;
      }
      if (msg.type === 'openCriteria') {
        await vscode.commands.executeCommand('harnessAi.openCriteria');
        return;
      }
      if (msg.type === 'reviewAction') {
        const p = msg.absPath;
        if (msg.op === 'diff') await this._reviewManager.openDiff(p);
        else if (msg.op === 'acceptAll') await this._reviewManager.acceptAll(p);
        else if (msg.op === 'rejectAll') this._reviewManager.rejectAll(p);
        await this._postState();
        return;
      }
      if (msg.type === 'launch') {
        runCommandInTerminal(this._context, msg.payload || {}, this._reviewManager, () => this._postState());
        setTimeout(() => this._postState(), 1500);
        return;
      }
    });

    this._postState();
  }

  async _postState() {
    if (!this._view) return;
    const cfg = getConfig();
    const ws = getWorkspacePath();
    const repoDir = resolveRepoDir(this._context);
    const cdpUrl = cfg.get('cdpUrl', 'http://127.0.0.1:9222');
    const cdp = await probeCdpHttp(cdpUrl);
    if (this._statusBarRefresh) this._statusBarRefresh(cdp);
    const edCtx = collectEditorContext();

    this._view.webview.postMessage({
      type: 'state',
      state: {
        workspace: ws,
        workspaceName: ws ? path.basename(ws) : '(brak otwartego folderu)',
        activeFile: edCtx.relPath || '(brak otwartego pliku)',
        repoDir,
        hasHarnessJson: Boolean(ws && fs.existsSync(path.join(ws, '.harness.json'))),
        hasCriteria: Boolean(ws && fs.existsSync(path.join(ws, 'CRITERIA.md'))),
        cdp,
        nativeRunning: nativeRunState.running,
        nativeStatus: nativeRunState.statusText,
        proposals: this._reviewManager.listSummaries(),
        config: {
          defaultEngine: cfg.get('defaultEngine', 'native-single'),
          approvalMode: cfg.get('approvalMode', 'approve'),
          profile: cfg.get('defaultProfile', 'qwen'),
          qwenUrl: cfg.get('qwenUrl', ''),
          dualPreset: cfg.get('dualPreset', 'deepseek-dual'),
          cmdPolicy: cfg.get('cmdPolicy', 'strict'),
          allowPwsh: cfg.get('allowPwsh', true),
          autoVerify: cfg.get('autoVerify', true),
          untilApproved: cfg.get('untilApproved', true),
          autoCommit: cfg.get('autoCommit', true),
          autoCommitBranch: cfg.get('autoCommitBranch', 'harness/work'),
        },
      },
    });
  }

  _renderHtml() {
    const nonce = crypto.randomBytes(16).toString('hex');
    return `<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${nonce}';">
<style>
  body { font-family: var(--vscode-font-family); font-size: var(--vscode-font-size); color: var(--vscode-foreground); padding: 10px; margin: 0; }
  .card { border: 1px solid var(--vscode-panel-border); border-radius: 6px; padding: 8px 10px; margin-bottom: 10px; background: var(--vscode-sideBarSectionHeader-background, transparent); }
  .card.accent { border-color: var(--vscode-focusBorder, #007acc); }
  .title { font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; opacity: 0.85; margin-bottom: 6px; }
  .row { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; flex-wrap: wrap; }
  .badge { font-size: 11px; padding: 2px 6px; border-radius: 10px; background: var(--vscode-badge-background); color: var(--vscode-badge-foreground); }
  .ok { background: #1e6f3d; color: #fff; }
  .off { background: #7a2e2e; color: #fff; }
  label { font-size: 12px; display: block; margin-bottom: 3px; opacity: 0.9; }
  select, input[type="text"], textarea {
    width: 100%; box-sizing: border-box;
    background: var(--vscode-input-background); color: var(--vscode-input-foreground);
    border: 1px solid var(--vscode-input-border, #444); border-radius: 4px; padding: 5px 7px; font-family: inherit; font-size: 12px;
  }
  textarea { min-height: 72px; resize: vertical; }
  button {
    cursor: pointer; border: none; border-radius: 4px; padding: 6px 9px; font-size: 12px; font-weight: 500;
    background: var(--vscode-button-background); color: var(--vscode-button-foreground);
  }
  button:hover { background: var(--vscode-button-hoverBackground); }
  button.sec { background: var(--vscode-button-secondaryBackground); color: var(--vscode-button-secondaryForeground); }
  button.sec:hover { background: var(--vscode-button-secondaryHoverBackground); }
  button.danger { background: #9c2b2b; color: #fff; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .chk { display: flex; align-items: center; gap: 5px; font-size: 12px; margin-bottom: 4px; }
  .muted { font-size: 11px; opacity: 0.78; word-break: break-all; }
  .hint { font-size: 11px; opacity: 0.82; padding: 5px 7px; border-radius: 4px; background: var(--vscode-textBlockQuote-background, rgba(127,127,127,0.12)); margin-top: 5px; }
  .prop-row { border-top: 1px solid var(--vscode-panel-border); padding-top: 6px; margin-top: 6px; }
</style>
</head>
<body>
  <!-- 1. STAN ŚRODOWISKA -->
  <div class="card">
    <div class="title">1. Stan środowiska</div>
    <div class="row">
      <span id="cdpBadge" class="badge off">CDP: sprawdzanie...</span>
      <span id="repoBadge" class="badge">Python CLI: ?</span>
      <span id="cfgBadge" class="badge">.harness.json: ?</span>
      <span id="critBadge" class="badge">CRITERIA.md: ?</span>
    </div>
    <div id="wsLabel" class="muted">Workspace: ...</div>
    <div id="fileLabel" class="muted">Aktywny plik: ...</div>
    <div id="nativeStatusBar" class="hint" style="display:none;"></div>
    <div class="row" style="margin-top:6px;margin-bottom:0;">
      <button class="sec" id="btnRefresh">Odśwież</button>
      <button class="sec" id="btnBrowser">Edge CDP</button>
      <button class="sec" id="btnTabs">Karty</button>
      <button class="sec" id="btnLogs">Logi Native</button>
    </div>
  </div>

  <!-- 2. ODDZIELNA KARTA: TRYB ZATWIERDZANIA (APPROVE / TURBO / COPILOT REVIEW) -->
  <div class="card accent">
    <div class="title">2. Tryb zatwierdzania i zakres zmian</div>
    <label for="approvalMode">Kontrola nad edycją i komendami</label>
    <select id="approvalMode">
      <option value="approve">Zatwierdzanie ręczne (Approve — pyta o każdą zmianę i komendę)</option>
      <option value="turbo">Tryb TURBO (autonomia w sandboxie; PowerShell w strict nadal pyta!)</option>
      <option value="copilot-review">Podgląd Diff + akceptacja bloków (jak Copilot — zero zapisu na dysk)</option>
      <option value="plan">Tryb PLAN (jak Claude Code /plan — tylko odczyt i plan, zero zapisu)</option>
    </select>
    <div id="approvalHint" class="hint">Tryb ręczny: agent pokaże diff i zapyta przed każdą edycją oraz komendą.</div>
    <div style="margin-top:6px;">
      <label class="chk"><input type="checkbox" id="onlyActiveFile"> Ogranicz zapis TYLKO do aktywnego pliku (--only-file)</label>
    </div>
  </div>

  <!-- 3. ODDZIELNA KARTA: MODEL I TRYB PRACY -->
  <div class="card">
    <div class="title">3. Model i tryb pracy</div>
    <label for="edition">Silnik / tryb pracy</label>
    <select id="edition">
      <option value="native-single">Standalone Native — Single-Chat (0 Python, 0 .venv — 1 plik .vsix)</option>
      <option value="native-dual">Standalone Native — Dual-Chat (DEV + Sędzia, 0 Python)</option>
      <option value="minimal">Python CLI — Minimal Qwen (otwarty kod, 1 plik Python)</option>
      <option value="full-single">Python CLI — Pełny Single-Chat (backupy, checkpointy, auto-verify)</option>
      <option value="full-dual">Python CLI — Pełny Dual-Chat (Developer + Sędzia/Tester)</option>
    </select>
    <div id="engineHint" class="hint">Standalone Native działa w 100% wewnątrz .vsix (bez Pythona, .venv i Playwrighta).</div>

    <div class="grid2" style="margin-top:6px;">
      <div>
        <label for="profile">Profil czatu</label>
        <select id="profile">
          <option value="qwen">qwen</option>
          <option value="deepseek">deepseek</option>
          <option value="gemini">gemini</option>
          <option value="openwebui">openwebui</option>
          <option value="webui">webui</option>
        </select>
      </div>
      <div>
        <label for="cmdPolicy">Polityka komend</label>
        <select id="cmdPolicy">
          <option value="strict">strict (PS ręcznie)</option>
          <option value="default">default</option>
          <option value="readonly">readonly</option>
        </select>
      </div>
    </div>

    <div style="margin-top:6px;">
      <label for="dualPreset">Preset Dual-Chat</label>
      <select id="dualPreset">
        <option value="qwen-dual">qwen-dual (2 karty Qwen)</option>
        <option value="deepseek-dual">deepseek-dual (2 karty DeepSeek)</option>
        <option value="deepseek-gemini">deepseek-gemini (DEV + Sędzia)</option>
        <option value="qwen-gemini">qwen-gemini</option>
        <option value="openwebui-dual">openwebui-dual</option>
        <option value="gemini-dual">gemini-dual</option>
      </select>
    </div>

    <div style="margin-top:6px;">
      <label class="chk"><input type="checkbox" id="untilApproved" checked> Wieczna pętla (--until-approved)</label>
      <label class="chk"><input type="checkbox" id="autoCommit" checked> Auto-commit etapów Git (--auto-commit)</label>
      <label class="chk"><input type="checkbox" id="autoVerify" checked> Bramka testów (--auto-verify)</label>
      <label class="chk"><input type="checkbox" id="allowPwsh" checked> Kontrolowany PowerShell (--allow-pwsh)</label>
      <label class="chk"><input type="checkbox" id="pickTabs"> Wybierz otwarte karty (--pick-tabs)</label>
    </div>

    <label for="branch">Gałąź robocza dla --auto-commit (utworzy się sama)</label>
    <input type="text" id="branch" value="harness/work" placeholder="np. harness/zadanie-1">
  </div>

  <!-- 4. ZADANIE I PODPOWIEDZI -->
  <div class="card">
    <div class="title">4. Zadanie dla agenta</div>
    <textarea id="promptBox" placeholder="Wpisz zadanie (albo zostaw puste dla sesji interaktywnej / pytania o zadanie)..."></textarea>
    <div class="row" style="margin-top:6px;">
      <button class="sec" id="btnAttach" style="flex:1;">+ Zaznaczenie / błędy</button>
      <button id="btnRun" style="flex:1;">Uruchom</button>
      <button class="danger" id="btnStop" style="display:none;">Stop</button>
    </div>
    <button class="sec" id="btnCopilotHint" style="width:100%;">Podpowiedź tylko dla aktywnego pliku (Diff + bloki)</button>
  </div>

  <!-- 5. OCZEKUJĄCE PROPOZYCJE ZMIAN (COPILOT REVIEW) -->
  <div class="card" id="reviewCard" style="display:none;">
    <div class="title">5. Propozycje zmian do akceptacji</div>
    <div id="proposalsList"></div>
  </div>

  <!-- 6. NARZĘDZIA (NATIVE OUTPUT / OSOBNY TERMINAL TOOLS) -->
  <div class="card">
    <div class="title">Narzędzia (Native lub terminal Tools)</div>
    <div class="grid2">
      <button class="sec" id="btnInit">Init projektu</button>
      <button class="sec" id="btnCriteria">CRITERIA.md</button>
      <button class="sec" id="btnCheck">Check DOM</button>
      <button class="sec" id="btnDoctor">Doctor</button>
      <button class="sec" id="btnCompliance">Compliance</button>
      <button class="sec" id="btnDashboard">Dashboard</button>
    </div>
  </div>

<script nonce="${nonce}">
  const vscode = acquireVsCodeApi();
  const $ = (id) => document.getElementById(id);

  const HINTS = {
    'approve': 'Tryb ręczny: agent pokaże diff i zapyta przed każdą edycją i komendą.',
    'turbo': 'Tryb TURBO: bezpieczne edycje i testy (python/dotnet/node) lecą bez pytań. W polityce strict PowerShell ZAWSZE wymaga ręcznej zgody!',
    'copilot-review': 'Podgląd jak Copilot: agent zapisuje propozycję bez ruszania pliku, a w edytorze pojawiają się przyciski ✓ Zaakceptuj blok / ✗ Odrzuć blok i Diff.',
    'plan': 'Tryb PLAN (read-only): agent analizuje kod i przygotowuje plan krok po kroku bez żadnej edycji plików.'
  };
  const ENGINE_HINTS = {
    'native-single': 'Standalone Native (0 Python, 0 .venv): 100% wbudowany w .vsix. Bezpośredni WebSocket CDP + okna zgody i Diff w VS Code.',
    'native-dual': 'Standalone Native Dual-Chat (0 Python): 2 karty przeglądarki (Developer + Sędzia/Tester) uruchamiane prosto z .vsix.',
    'minimal': 'Otwarty kod Python (minimal/qwen_mini_harness.py): 1 plik Pythona uruchamiany w terminalu Agent.',
    'full-single': 'Otwarty kod Python (harness/): pełny Single-Chat z backupami, checkpointami, bramką testów i statystykami.',
    'full-dual': 'Otwarty kod Python (harness/): pełny Dual-Chat (Developer + Sędzia) z raportami Markdown/HTML i stagnacją.'
  };

  function updateHints() {
    $('approvalHint').textContent = HINTS[$('approvalMode').value] || '';
    $('engineHint').textContent = ENGINE_HINTS[$('edition').value] || '';
  }
  $('approvalMode').addEventListener('change', updateHints);
  $('edition').addEventListener('change', updateHints);

  function collectPayload(extra) {
    return Object.assign({
      edition: $('edition').value,
      approvalMode: $('approvalMode').value,
      onlyActiveFile: $('onlyActiveFile').checked,
      profile: $('profile').value,
      dualPreset: $('dualPreset').value,
      cmdPolicy: $('cmdPolicy').value,
      untilApproved: $('untilApproved').checked,
      autoCommit: $('autoCommit').checked,
      autoVerify: $('autoVerify').checked,
      allowPwsh: $('allowPwsh').checked,
      pickTabs: $('pickTabs').checked,
      autoCommitBranch: $('branch').value.trim(),
    }, extra || {});
  }

  $('btnRefresh').addEventListener('click', () => vscode.postMessage({ type: 'refreshState' }));
  $('btnBrowser').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'browser' }) }));
  $('btnTabs').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'tabs' }) }));
  $('btnLogs').addEventListener('click', () => vscode.postMessage({ type: 'openNativeLogs' }));
  $('btnStop').addEventListener('click', () => vscode.postMessage({ type: 'stopNative' }));
  $('btnInit').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'init' }) }));
  $('btnCriteria').addEventListener('click', () => vscode.postMessage({ type: 'openCriteria' }));
  $('btnCheck').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'check' }) }));
  $('btnDoctor').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'doctor' }) }));
  $('btnCompliance').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'compliance' }) }));
  $('btnDashboard').addEventListener('click', () => vscode.postMessage({ type: 'launch', payload: collectPayload({ action: 'dashboard' }) }));
  $('btnAttach').addEventListener('click', () => vscode.postMessage({ type: 'attachEditor', currentPrompt: $('promptBox').value, onlyActiveFile: $('onlyActiveFile').checked }));
  $('btnRun').addEventListener('click', () => {
    const promptText = $('promptBox').value.trim();
    vscode.postMessage({ type: 'launch', payload: collectPayload({ promptText }) });
  });
  $('btnCopilotHint').addEventListener('click', () => {
    const promptText = $('promptBox').value.trim() || 'Przeanalizuj aktywny plik, zaproponuj konkretne poprawki lub podpowiedzi i ogranicz zmiany wyłącznie do tego pliku.';
    vscode.postMessage({ type: 'launch', payload: collectPayload({ approvalMode: 'copilot-review', onlyActiveFile: true, promptText }) });
  });

  function renderProposals(list) {
    const card = $('reviewCard');
    const box = $('proposalsList');
    box.innerHTML = '';
    if (!Array.isArray(list) || list.length === 0) {
      card.style.display = 'none';
      return;
    }
    card.style.display = 'block';
    for (const item of list) {
      const div = document.createElement('div');
      div.className = 'prop-row';
      const lbl = document.createElement('div');
      lbl.className = 'muted';
      lbl.textContent = item.relPath + ' (' + item.hunksCount + ' bloków)';
      div.appendChild(lbl);
      const row = document.createElement('div');
      row.className = 'row';
      row.style.marginTop = '4px';
      const mkBtn = (txt, op, cls) => {
        const b = document.createElement('button');
        b.textContent = txt;
        if (cls) b.className = cls;
        b.addEventListener('click', () => vscode.postMessage({ type: 'reviewAction', op, absPath: item.absPath }));
        return b;
      };
      row.appendChild(mkBtn('Diff', 'diff', 'sec'));
      row.appendChild(mkBtn('✓ Akceptuj', 'acceptAll', ''));
      row.appendChild(mkBtn('✗ Odrzuć', 'rejectAll', 'sec'));
      div.appendChild(row);
      box.appendChild(div);
    }
  }

  let initialized = false;
  window.addEventListener('message', (event) => {
    const msg = event.data;
    if (!msg) return;
    if (msg.type === 'setPrompt') {
      $('promptBox').value = msg.prompt || '';
      return;
    }
    if (msg.type === 'state' && msg.state) {
      const s = msg.state;
      $('wsLabel').textContent = 'Workspace: ' + s.workspaceName;
      $('fileLabel').textContent = 'Aktywny plik: ' + (s.activeFile || '-');
      const b = $('cdpBadge');
      b.textContent = s.cdp && s.cdp.ready ? ('CDP: ONLINE (' + s.cdp.browser + ')') : 'CDP: OFFLINE';
      b.className = 'badge ' + (s.cdp && s.cdp.ready ? 'ok' : 'off');
      const rb = $('repoBadge');
      rb.textContent = s.repoDir ? 'Python CLI: OK' : 'Tryb: 1-plik .vsix';
      rb.className = 'badge ' + (s.repoDir ? 'ok' : '');
      $('cfgBadge').textContent = '.harness.json: ' + (s.hasHarnessJson ? 'OK' : 'brak');
      $('critBadge').textContent = 'CRITERIA.md: ' + (s.hasCriteria ? 'OK' : 'brak');

      const nBar = $('nativeStatusBar');
      if (s.nativeRunning) {
        nBar.style.display = 'block';
        nBar.textContent = 'Native aktywny: ' + (s.nativeStatus || 'praca w toku...');
        $('btnStop').style.display = 'inline-block';
      } else {
        nBar.style.display = 'none';
        $('btnStop').style.display = 'none';
      }

      renderProposals(s.proposals || []);
      if (!initialized && s.config) {
        initialized = true;
        $('edition').value = s.config.defaultEngine || 'native-single';
        $('approvalMode').value = s.config.approvalMode || 'approve';
        $('profile').value = s.config.profile || 'qwen';
        $('dualPreset').value = s.config.dualPreset || 'deepseek-dual';
        $('cmdPolicy').value = s.config.cmdPolicy || 'strict';
        $('untilApproved').checked = Boolean(s.config.untilApproved);
        $('autoCommit').checked = Boolean(s.config.autoCommit);
        $('autoVerify').checked = Boolean(s.config.autoVerify);
        $('allowPwsh').checked = Boolean(s.config.allowPwsh);
        $('branch').value = s.config.autoCommitBranch || 'harness/work';
        updateHints();
      }
    }
  });
</script>
</body>
</html>`;
  }
}

function activate(context) {
  const reviewManager = new ProposalReviewManager();
  const contentProvider = new ProposalContentProvider(reviewManager);
  const codeLensProvider = new HarnessReviewCodeLensProvider(reviewManager);

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.command = 'harnessAi.quickMenu';
  statusBar.tooltip = 'Harness AI — kliknij, aby uruchomić agenta (Standalone Native 0-Python / Python CLI / Copilot Diff)';

  const updateStatusBar = (cdp) => {
    const online = Boolean(cdp && cdp.ready);
    const pending = reviewManager.listSummaries().reduce((acc, s) => acc + s.hunksCount, 0);
    const runSuffix = nativeRunState.running ? ' | $(sync~spin) Native' : '';
    const revSuffix = pending > 0 ? ` | $(diff) ${pending} zm.` : '';
    statusBar.text = (online ? '$(hubot) Harness AI: CDP ON' : '$(hubot) Harness AI: CDP OFF') + runSuffix + revSuffix;
    statusBar.show();
  };

  const refreshCdp = async () => {
    const cdp = await probeCdpHttp(getConfig().get('cdpUrl', 'http://127.0.0.1:9222'));
    updateStatusBar(cdp);
  };
  refreshCdp();

  const panelProvider = new HarnessPanelProvider(context, updateStatusBar, reviewManager);
  const onReviewChange = () => panelProvider._postState();

  const pickPreferredSingleEdition = () => {
    const def = getConfig().get('defaultEngine', 'native-single');
    if (isNativeEdition(def) || !resolveRepoDir(context)) return 'native-single';
    return 'full-single';
  };

  const subs = [
    reviewManager,
    statusBar,
    vscode.window.registerWebviewViewProvider('harnessAi.controlPanel', panelProvider),
  ];
  if (vscode.workspace.registerTextDocumentContentProvider) {
    subs.push(vscode.workspace.registerTextDocumentContentProvider('harness-proposed', contentProvider));
  }
  if (vscode.languages.registerCodeLensProvider) {
    subs.push(vscode.languages.registerCodeLensProvider({ scheme: 'file' }, codeLensProvider));
  }
  if (vscode.window.onDidChangeActiveTextEditor) {
    subs.push(vscode.window.onDidChangeActiveTextEditor((ed) => {
      reviewManager.refreshDecorations(ed);
      panelProvider._postState();
    }));
  }

  subs.push(
    vscode.commands.registerCommand('harnessAi.quickMenu', async () => {
      const picked = await vscode.window.showQuickPick(
        [
          { label: '$(sparkle) Podpowiedź zmian TYLKO dla aktywnego pliku (Diff + akceptacja bloków)', cmd: 'harnessAi.copilotProposeFile' },
          { label: '$(rocket) Standalone Native — Single-Chat (0 Python, 0 .venv)', cmd: 'harnessAi.runNativeSingle' },
          { label: '$(organization) Standalone Native — Dual-Chat DEV + Sędzia (0 Python)', cmd: 'harnessAi.runNativeDual' },
          { label: '$(shield) Python CLI: Minimal Qwen — tryb ZATWIERDZANIA (approve)', cmd: 'harnessAi.runMiniApprove' },
          { label: '$(zap) Python CLI: Minimal Qwen — tryb TURBO', cmd: 'harnessAi.runMiniTurbo' },
          { label: '$(terminal) Python CLI: Pełny Harness — Single-Chat', cmd: 'harnessAi.runSingle' },
          { label: '$(git-branch) Python CLI: Pełny Harness — Dual-Chat (--until-approved + Auto-Commit)', cmd: 'harnessAi.runDual' },
          { label: '$(wrench) Napraw błędy z panelu Problems (bieżący plik)', cmd: 'harnessAi.fixDiagnostics' },
          { label: '$(file-add) Inicjalizuj projekt (.harness.json + CRITERIA.md)', cmd: 'harnessAi.initProject' },
          { label: '$(browser) Uruchom Edge z CDP (9222)', cmd: 'harnessAi.launchBrowser' },
          { label: '$(verified) Sprawdzenie zależności i licencji (Compliance)', cmd: 'harnessAi.compliance' },
          { label: '$(pulse) Diagnostyka środowiska (Doctor)', cmd: 'harnessAi.doctor' },
          { label: '$(graph) Otwórz Dashboard statystyk (HTML)', cmd: 'harnessAi.openDashboard' },
        ],
        { placeHolder: 'Wybierz akcję Harness AI' }
      );
      if (picked) await vscode.commands.executeCommand(picked.cmd);
    }),
    vscode.commands.registerCommand('harnessAi.runNativeSingle', () =>
      runCommandInTerminal(context, { edition: 'native-single' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.runNativeDual', () =>
      runCommandInTerminal(context, { edition: 'native-dual' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.stopNativeAgent', () => {
      if (nativeRunState.running) {
        nativeRunState.cancelled = true;
        nativeLog('[STOP] Użytkownik przerwał zadanie agenta Native.');
        vscode.window.showInformationMessage('Harness AI (Native): Wysłano sygnał zatrzymania agenta.');
      } else {
        vscode.window.showInformationMessage('Harness AI (Native): Żaden agent nie jest obecnie uruchomiony.');
      }
      onReviewChange();
    }),
    vscode.commands.registerCommand('harnessAi.openNativeLogs', () => {
      const ch = getNativeOutput();
      if (ch && ch.show) ch.show(true);
    }),
    vscode.commands.registerCommand('harnessAi.runMiniApprove', () =>
      runCommandInTerminal(context, { edition: 'minimal', approvalMode: 'approve' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.runMiniTurbo', () =>
      runCommandInTerminal(context, { edition: 'minimal', approvalMode: 'turbo' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.runSingle', () =>
      runCommandInTerminal(context, { edition: 'full-single' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.runDual', () =>
      runCommandInTerminal(context, { edition: 'full-dual' }, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.copilotProposeFile', () =>
      runSelectionFix(context, pickPreferredSingleEdition(), 'copilot-review', true, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.fixSelection', () =>
      runSelectionFix(context, pickPreferredSingleEdition(), getConfig().get('approvalMode', 'approve'), true, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.fixSelectionMiniApprove', () =>
      runSelectionFix(context, 'minimal', 'approve', true, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.fixSelectionMiniTurbo', () =>
      runSelectionFix(context, 'minimal', 'turbo', true, reviewManager, onReviewChange)
    ),
    vscode.commands.registerCommand('harnessAi.fixDiagnostics', async () => {
      const ctx = collectEditorContext();
      if (!ctx.relPath) {
        vscode.window.showWarningMessage('Harness AI: Otwórz plik w edytorze.');
        return;
      }
      if (ctx.diagnostics.length === 0) {
        vscode.window.showInformationMessage(`Harness AI: Brak błędów/ostrzeżeń w pliku ${ctx.relPath}.`);
        return;
      }
      const promptText = buildSelectionPrompt({
        ...ctx,
        onlyFile: true,
        instruction: 'Napraw wszystkie błędy z panelu Problems w poniższym pliku i uruchom testy, aby potwierdzić exit_code 0.',
      });
      runCommandInTerminal(context, { edition: pickPreferredSingleEdition(), onlyFile: ctx.relPath, promptText }, reviewManager, onReviewChange);
    }),
    vscode.commands.registerCommand('harnessAi.acceptHunk', (absPath, hunkId) => reviewManager.acceptHunk(absPath, hunkId)),
    vscode.commands.registerCommand('harnessAi.rejectHunk', (absPath, hunkId) => reviewManager.rejectHunk(absPath, hunkId)),
    vscode.commands.registerCommand('harnessAi.acceptFileProposal', (absPath) => reviewManager.acceptAll(absPath)),
    vscode.commands.registerCommand('harnessAi.rejectFileProposal', (absPath) => reviewManager.rejectAll(absPath)),
    vscode.commands.registerCommand('harnessAi.openProposalDiff', (absPath) => {
      const target = absPath || (collectEditorContext().absPath);
      if (target) return reviewManager.openDiff(target);
    }),
    vscode.commands.registerCommand('harnessAi.initProject', () => runCommandInTerminal(context, { action: 'init' }, reviewManager, onReviewChange)),
    vscode.commands.registerCommand('harnessAi.launchBrowser', () => {
      runCommandInTerminal(context, { action: 'browser' }, reviewManager, onReviewChange);
      setTimeout(refreshCdp, 2500);
    }),
    vscode.commands.registerCommand('harnessAi.checkDom', () => runCommandInTerminal(context, { action: 'check' }, reviewManager, onReviewChange)),
    vscode.commands.registerCommand('harnessAi.doctor', () => runCommandInTerminal(context, { action: 'doctor' }, reviewManager, onReviewChange)),
    vscode.commands.registerCommand('harnessAi.compliance', () => runCommandInTerminal(context, { action: 'compliance' }, reviewManager, onReviewChange)),
    vscode.commands.registerCommand('harnessAi.openDashboard', () => runCommandInTerminal(context, { action: 'dashboard' }, reviewManager, onReviewChange)),
    vscode.commands.registerCommand('harnessAi.openCriteria', async () => {
      const ws = getWorkspacePath();
      if (!ws) {
        vscode.window.showWarningMessage('Harness AI: Najpierw otwórz folder projektu w VS Code.');
        return;
      }
      const critPath = path.join(ws, 'CRITERIA.md');
      if (!fs.existsSync(critPath)) {
        fs.writeFileSync(
          critPath,
          '# Kryteria akceptacji projektu (CRITERIA.md)\n\n- [ ] AC-1: Wszystkie testy kończą się exit_code == 0\n- [ ] AC-2: Przypadki brzegowe są obsłużone i pokryte testem\n',
          'utf8'
        );
      }
      const doc = await vscode.workspace.openTextDocument(critPath);
      await vscode.window.showTextDocument(doc);
    })
  );

  context.subscriptions.push(...subs);
}

function deactivate() {
  nativeRunState.cancelled = true;
  if (activeProposalWatchPath) {
    try { fs.unwatchFile(activeProposalWatchPath); } catch (_) {}
    activeProposalWatchPath = '';
  }
  if (nativeOutput && nativeOutput.dispose) {
    try { nativeOutput.dispose(); } catch (_) {}
  }
  nativeOutput = null;
  agentTerminal = null;
  toolsTerminal = null;
}

module.exports = { activate, deactivate, ProposalReviewManager, isNativeEdition, loadProfileOverrides };
