'use strict';

/**
 * Natywna pętla agenta (Single-Chat oraz Dual-Chat z kryteriami i --until-approved) w czystym Node.js.
 * Zero Pythona, zero Playwrighta, zero pakietów npm.
 */

const fs = require('fs');
const path = require('path');

const THINK_RX = /<(?:think|thought|reasoning)>[\s\S]*?<\/(?:think|thought|reasoning)>/gi;
const FENCE_RX = /```(?:json|JSON)?\s*\r?\n([\s\S]*?)```/g;
const TOOL_CALL_RX = /<tool_call>\s*([\s\S]*?)\s*<\/tool_call>/gi;

function tryParseAction(candidate) {
  const s = String(candidate || '').trim();
  if (!s) return null;
  const cleaned = s.replace(/,\s*([}\]])/g, '$1');
  for (const blob of [s, cleaned]) {
    let obj;
    try { obj = JSON.parse(blob); } catch (_) { continue; }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) continue;
    if (typeof obj.tool === 'string') {
      return { tool: obj.tool.trim(), args: obj.args && typeof obj.args === 'object' ? obj.args : {} };
    }
    if (typeof obj.name === 'string' && ('arguments' in obj || 'args' in obj)) {
      let rawArgs = 'arguments' in obj ? obj.arguments : obj.args;
      if (typeof rawArgs === 'string') {
        try { rawArgs = JSON.parse(rawArgs); } catch (_) { rawArgs = {}; }
      }
      return { tool: obj.name.trim(), args: rawArgs && typeof rawArgs === 'object' ? rawArgs : {} };
    }
  }
  return null;
}

function extractAction(rawText, codeBlocks = []) {
  for (const blk of codeBlocks || []) {
    const act = tryParseAction(blk);
    if (act) return act;
  }
  const stripped = String(rawText || '').replace(THINK_RX, '');
  for (const rx of [TOOL_CALL_RX, FENCE_RX]) {
    rx.lastIndex = 0;
    let m;
    while ((m = rx.exec(stripped)) !== null) {
      const act = tryParseAction(m[1]);
      if (act) return act;
    }
  }
  const start = stripped.indexOf('{');
  const end = stripped.lastIndexOf('}');
  if (start !== -1 && end > start) {
    return tryParseAction(stripped.slice(start, end + 1));
  }
  return null;
}

function loadCriteriaFromWorkspace(root) {
  for (const fname of ['.harness-criteria.md', 'CRITERIA.md']) {
    const p = path.join(root, fname);
    if (fs.existsSync(p)) {
      const lines = fs.readFileSync(p, 'utf8').split(/\r?\n/);
      const out = [];
      let n = 1;
      for (const raw of lines) {
        const s = raw.trim();
        if (!s || s.startsWith('#') || s.startsWith('<!--')) continue;
        const clean = s.replace(/^(?:[-*+]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*)/, '').trim();
        if (!clean) continue;
        const mId = clean.match(/^(AC-\d+)\s*[:\-]\s*(.+)$/i);
        out.push(mId ? { id: mId[1].toUpperCase(), description: mId[2].trim() } : { id: `AC-${n}`, description: clean });
        n++;
      }
      return out;
    }
  }
  return [];
}

function buildDevSystemPrompt(sandbox, criteria) {
  const scopeNote = sandbox.onlyFileRel
    ? `\n- OGRANICZENIE: wolno edytować WYŁĄCZNIE plik \`${sandbox.onlyFileRel}\` (inne pliki tylko do odczytu).`
    : '';
  const critBlock = criteria.length
    ? '\nKRYTERIA AKCEPTACJI:\n' + criteria.map((c) => `  - [${c.id}] ${c.description}`).join('\n')
    : '';
  return `Jesteś lokalnym agentem programistycznym wewnątrz jednego katalogu projektu (polityka: ${sandbox.cmdPolicy}).${scopeNote}
NARZĘDZIA (odpowiadaj WYŁĄCZNIE 1 blokiem \`\`\`json z {"tool":"...","args":{...}}):
1. list_files      {"path": ".", "max_depth": 3}
2. search_text     {"pattern": "tekst", "path": "."}
3. read_file       {"path": "plik", "start_line": 1, "end_line": 250}
4. replace_in_file {"path": "plik", "old_str": "unikalny fragment", "new_str": "nowy fragment"}
5. write_file      {"path": "plik", "content": "pełna treść"}
6. run_command     {"command": "python -m unittest discover -v", "timeout": 120}
7. done            {"summary": "co zrobiono i wynik końcowych testów"}
ZASADY: ścieżki względne bez '..'; przed edycją odczytaj plik; po zmianie uruchom testy i sprawdź exit_code == 0; zero tekstu poza blokiem \`\`\`json.${critBlock}`;
}

function buildJudgeSystemPrompt(sandbox, criteria) {
  const critBlock = criteria.length
    ? '\nKRYTERIA AKCEPTACJI (WSZYSTKIE wymagają dowodu z testów w criteria_results):\n' + criteria.map((c) => `  - [${c.id}] ${c.description}`).join('\n')
    : '';
  return `Jesteś niezależnym SĘDZIĄ i TESTEREM (Chat 2). Sprawdzasz zmiany Developera, piszesz obok niezależne testy (tylko pliki testowe: test_*.py, test_*.ps1, tests/*), uruchamiasz je przez run_command i wydajesz werdykt.
NARZĘDZIA (WYŁĄCZNIE 1 blok \`\`\`json):
list_files | search_text | read_file | write_file(tylko pliki testowe) | replace_in_file(tylko testy) | run_command | verdict
Format verdict: {"tool": "verdict", "args": {"approved": true/false, "score": 0-10, "summary": "...", "issues": [], "remaining_improvements": [], "criteria_results": [{"id":"AC-1","passed":true,"evidence":"..."}]}}
ZASADY: approved=true WYŁĄCZNIE po testach z exit_code == 0, pustym issues/remaining_improvements i zaliczeniu wszystkich AC.${critBlock}`;
}

async function runNativeSingleTask({
  driver,
  sandbox,
  task,
  maxSteps = 15,
  criteria = [],
  autoCommit = false,
  autoCommitBranch = '',
  isCancelled = () => false,
  onStatus = () => {},
  log = () => {},
}) {
  const sysPrompt = buildDevSystemPrompt(sandbox, criteria);
  let nextPrompt = `${sysPrompt}\n\nZADANIE UŻYTKOWNIKA:\n${task}`;
  let protoErrs = 0;

  for (let step = 1; step <= maxSteps; step++) {
    if (isCancelled()) return { status: 'aborted', summary: 'Przerwano przez użytkownika.', turns: step - 1 };
    onStatus(`Krok ${step}/${maxSteps} (${sandbox.approvalMode.toUpperCase()})`);
    log(`\n=== NATIVE KROK ${step}/${maxSteps} [${sandbox.approvalMode.toUpperCase()}] ===`);

    const reply = await driver.sendAndReceive(nextPrompt, isCancelled);
    const action = extractAction(reply.text, reply.codeBlocks);
    if (!action) {
      protoErrs += 1;
      log('[WARN] Brak poprawnego bloku ```json.');
      if (protoErrs >= 3) return { status: 'aborted', summary: 'Zbyt wiele błędów protokołu.', turns: step };
      nextPrompt = 'BŁĄD FORMATU: odpowiedz wyłącznie jednym blokiem ```json z {"tool":"...","args":{...}}.';
      continue;
    }
    protoErrs = 0;
    const { tool, args } = action;
    log(`[AGENT -> ${tool}] ${JSON.stringify(args).slice(0, 240)}`);

    if (tool === 'done') {
      const summary = String(args.summary || 'Zadanie zakończone.');
      log(`\n[DONE] ${summary}`);
      if (autoCommit && sandbox.approvalMode !== 'copilot-review') {
        sandbox.autoCommitStage('native-done', summary, autoCommitBranch);
      }
      return { status: 'done', summary, turns: step, modifiedFiles: sandbox.modifiedFiles };
    }

    const res = await sandbox.dispatch(tool, args);
    nextPrompt = `WYNIK NARZĘDZIA \`${tool}\`:\n\`\`\`json\n${JSON.stringify(res, null, 1)}\n\`\`\`\nWybierz kolejny krok (wyłącznie 1 blok \`\`\`json).`;
  }
  return { status: 'limit', summary: `Osiągnięto limit ${maxSteps} kroków.`, turns: maxSteps, modifiedFiles: sandbox.modifiedFiles };
}

async function runNativeDualTask({
  devDriver,
  judgeDriver,
  devSandbox,
  judgeSandbox,
  task,
  maxRounds = 3,
  untilApproved = false,
  maxSteps = 15,
  autoCommit = false,
  autoCommitBranch = '',
  isCancelled = () => false,
  onStatus = () => {},
  log = () => {},
}) {
  const criteria = loadCriteriaFromWorkspace(devSandbox.root);
  const endless = Boolean(untilApproved) || maxRounds <= 0;
  let curTask = task;
  let round = 0;

  while (true) {
    round += 1;
    if (!endless && round > maxRounds) return { status: 'rejected', rounds: round - 1 };
    if (isCancelled()) return { status: 'aborted', rounds: round - 1 };

    log(`\n################ NATIVE DUAL RUNDA ${round}${endless ? '/∞' : '/' + maxRounds} ################`);
    onStatus(`Dual Runda ${round} — Developer`);
    const devRes = await runNativeSingleTask({
      driver: devDriver,
      sandbox: devSandbox,
      task: curTask,
      maxSteps,
      criteria,
      autoCommit: false,
      isCancelled,
      onStatus: (s) => onStatus(`R${round} DEV: ${s}`),
      log,
    });
    if (devRes.status !== 'done') return { status: devRes.status, rounds: round, devSummary: devRes.summary };
    if (autoCommit && devSandbox.approvalMode !== 'copilot-review') {
      devSandbox.autoCommitStage(`dev-round-${round}`, devRes.summary, autoCommitBranch);
    }

    // Faza Sędziego
    onStatus(`Dual Runda ${round} — Sędzia/Tester`);
    let judgePrompt = `${buildJudgeSystemPrompt(judgeSandbox, criteria)}\n\nZADANIE:\n${task}\n\nPODSUMOWANIE DEVELOPERA (runda ${round}):\n${devRes.summary}\nZMODYFIKOWANE PLIKI: ${(devSandbox.modifiedFiles || []).join(', ') || '(sprawdź list_files)'}`;
    let hadPassingTest = false;
    let verdict = null;

    for (let jStep = 1; jStep <= maxSteps; jStep++) {
      if (isCancelled()) return { status: 'aborted', rounds: round };
      onStatus(`R${round} JUDGE: Krok ${jStep}/${maxSteps}`);
      const jReply = await judgeDriver.sendAndReceive(judgePrompt, isCancelled);
      const act = extractAction(jReply.text, jReply.codeBlocks);
      if (!act) {
        judgePrompt = 'BŁĄD FORMATU: odpowiedz jednym blokiem ```json (narzędzie lub verdict).';
        continue;
      }
      log(`[JUDGE -> ${act.tool}] ${JSON.stringify(act.args).slice(0, 240)}`);
      if (act.tool === 'verdict' || act.tool === 'done') {
        const a = act.args || {};
        const wantApprove = Boolean(a.approved);
        const issues = Array.isArray(a.issues) ? a.issues : [];
        const rem = Array.isArray(a.remaining_improvements) ? a.remaining_improvements : [];
        if (wantApprove && (!hadPassingTest || issues.length > 0 || rem.length > 0)) {
          judgePrompt = 'ODMOWA ZATWIERDZENIA: przed approved=true uruchom test z exit_code == 0 i upewnij się, że issues oraz remaining_improvements są puste.';
          continue;
        }
        verdict = { approved: wantApprove, score: Number(a.score || 0), summary: String(a.summary || ''), issues, remaining: rem };
        break;
      }
      const jRes = await judgeSandbox.dispatch(act.tool, act.args);
      if (act.tool === 'run_command' && jRes.exit_code === 0) hadPassingTest = true;
      judgePrompt = `WYNIK NARZĘDZIA \`${act.tool}\`:\n\`\`\`json\n${JSON.stringify(jRes, null, 1)}\n\`\`\`\nWybierz kolejny krok (1 blok \`\`\`json).`;
    }

    if (!verdict) return { status: 'limit', rounds: round };
    if (verdict.approved) {
      if (autoCommit && devSandbox.approvalMode !== 'copilot-review') {
        devSandbox.autoCommitStage(`verified-round-${round}`, `APPROVED (${verdict.score}/10): ${verdict.summary}`, autoCommitBranch);
      }
      log(`\n[JUDGE APPROVED] (${verdict.score}/10): ${verdict.summary}`);
      return { status: 'approved', rounds: round, verdict };
    }

    if (autoCommit && devSandbox.approvalMode !== 'copilot-review') {
      judgeSandbox.autoCommitStage(`judge-tests-round-${round}`, `REJECTED: ${verdict.issues.join('; ')}`, autoCommitBranch);
    }
    log(`\n[JUDGE REJECTED] (${verdict.score}/10): ${verdict.summary}`);
    curTask = `FEEDBACK SĘDZIEGO (runda ${round}):\n${verdict.summary}\nProblemy:\n- ${verdict.issues.concat(verdict.remaining).join('\n- ')}\nNapraw wszystkie uwagi, uruchom testy i wywołaj done.`;
  }
}

module.exports = {
  extractAction,
  loadCriteriaFromWorkspace,
  runNativeSingleTask,
  runNativeDualTask,
};
