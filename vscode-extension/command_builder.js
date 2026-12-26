'use strict';

const fs = require('fs');
const http = require('http');
const path = require('path');

/**
 * Bezpieczne cytowanie argumentu dla Windows PowerShell (pojedyncze cudzysłowy z eskejpowaniem '').
 * Zapobiega interpretacji $, `, ", &, |, ; przez powłokę.
 */
function quotePsArg(value) {
  const s = String(value == null ? '' : value);
  return "'" + s.replace(/'/g, "''") + "'";
}

/**
 * Automatycznie wykrywa katalog repozytorium harness-ai.
 */
function detectHarnessRepo(configuredPath, workspaceFolder, extensionDir) {
  const candidates = [];
  if (configuredPath && String(configuredPath).trim()) {
    candidates.push(String(configuredPath).trim());
  }
  if (workspaceFolder) {
    candidates.push(workspaceFolder);
  }
  if (extensionDir) {
    candidates.push(path.resolve(extensionDir, '..'));
  }
  const home = process.env.USERPROFILE || process.env.HOME || '';
  if (home) {
    candidates.push(path.join(home, 'Desktop', 'harness-ai'));
    candidates.push(path.join(home, 'harness-ai'));
  }
  for (const cand of candidates) {
    try {
      const resolved = path.resolve(cand);
      if (
        fs.existsSync(path.join(resolved, 'web_agent_harness.py')) ||
        fs.existsSync(path.join(resolved, 'minimal', 'qwen_mini_harness.py'))
      ) {
        return resolved;
      }
    } catch (_) {
      // ignoruj niedostępne ścieżki
    }
  }
  return configuredPath ? path.resolve(configuredPath) : '';
}

/**
 * Zwraca true, jeśli akcja jest lekkim narzędziem pomocniczym (powinna działać w osobnym terminalu Tools).
 */
function isToolAction(opts) {
  return Boolean(
    opts &&
      ['doctor', 'compliance', 'init', 'browser', 'tabs', 'check', 'dashboard'].includes(opts.action)
  );
}

/**
 * Buduje gotową, bezpieczną komendę PowerShell dla dowolnego trybu harness-ai
 * z rozdzielonym `edition` (minimal | full-single | full-dual) i `approvalMode` (approve | turbo | copilot-review).
 */
function buildHarnessCommand(opts) {
  const repoDir = opts.repoDir;
  if (!repoDir) {
    throw new Error('Nie znaleziono katalogu harness-ai — ustaw "harnessAi.repoPath" w ustawieniach VS Code.');
  }
  const harnessPs1 = path.join(repoDir, 'harness.ps1');
  const miniPs1 = path.join(repoDir, 'minimal', 'run_mini.ps1');
  const workspace = opts.workspace || '';
  const profile = opts.profile || 'qwen';
  const cdpUrl = opts.cdpUrl || 'http://127.0.0.1:9222';
  const cmdPolicy = opts.cmdPolicy || 'strict';
  const qwenUrl = (opts.qwenUrl || '').trim();
  const onlyFile = (opts.onlyFile || '').trim();
  const proposalOut = (opts.proposalOut || '').trim();

  // Normalizacja wstecznej zgodności edition + approvalMode
  let edition = opts.edition || 'full-single';
  let approvalMode = opts.approvalMode || '';
  if (edition === 'mini-approve') {
    edition = 'minimal';
    approvalMode = approvalMode || 'approve';
  } else if (edition === 'mini-turbo') {
    edition = 'minimal';
    approvalMode = approvalMode || 'turbo';
  }
  if (!approvalMode) approvalMode = 'approve';

  const parts = [];
  const push = (...items) => {
    for (const it of items) parts.push(it);
  };

  if (opts.action === 'doctor') {
    push('&', quotePsArg(harnessPs1), 'doctor');
    if (workspace) push(quotePsArg(workspace));
    return parts.join(' ');
  }
  if (opts.action === 'compliance') {
    push('&', quotePsArg(harnessPs1), 'compliance');
    if (opts.json) push('--json');
    return parts.join(' ');
  }
  if (opts.action === 'init') {
    if (!workspace) throw new Error('Otwórz folder projektu w VS Code przed uruchomieniem Init.');
    push('&', quotePsArg(harnessPs1), 'init', quotePsArg(workspace));
    if (opts.force) push('--force');
    return parts.join(' ');
  }
  if (opts.action === 'browser') {
    push('&', quotePsArg(harnessPs1), 'browser', quotePsArg(profile));
    if (cdpUrl && cdpUrl !== 'http://127.0.0.1:9222') push('--cdp', quotePsArg(cdpUrl));
    if (profile === 'qwen' && qwenUrl) push('--url', quotePsArg(qwenUrl));
    return parts.join(' ');
  }
  if (opts.action === 'tabs') {
    push('&', quotePsArg(harnessPs1), 'tabs', '--cdp', quotePsArg(cdpUrl));
    return parts.join(' ');
  }
  if (opts.action === 'check') {
    if (edition === 'minimal') {
      push('&', quotePsArg(miniPs1), '--check', '--profile', quotePsArg(profile), '--cdp', quotePsArg(cdpUrl));
    } else {
      push('&', quotePsArg(harnessPs1), 'check', quotePsArg(profile), '--cdp', quotePsArg(cdpUrl));
    }
    if (profile === 'qwen' && qwenUrl) push('--url', quotePsArg(qwenUrl));
    return parts.join(' ');
  }
  if (opts.action === 'dashboard') {
    const outHtml = path.join(workspace || repoDir, 'dashboard.html');
    return `& ${quotePsArg(harnessPs1)} dashboard ${quotePsArg(outHtml)} ; if ($LASTEXITCODE -eq 0) { Start-Process ${quotePsArg(outHtml)} }`;
  }

  if (!workspace) {
    throw new Error('Najpierw otwórz folder projektu (File -> Open Folder) w VS Code.');
  }

  // --- 1) Tryb MINIMAL (1 plik, 1 czat) ---
  if (edition === 'minimal') {
    const miniMode = approvalMode === 'turbo' ? 'turbo' : 'approve';
    push('&', quotePsArg(miniPs1), quotePsArg(workspace), '--profile', quotePsArg(profile), '--mode', miniMode);
    if (cdpUrl) push('--cdp', quotePsArg(cdpUrl));
    if (cmdPolicy === 'strict') push('--strict');
    if (opts.allowPwsh) push('--allow-pwsh');
    if (onlyFile) push('--only-file', quotePsArg(onlyFile));
    if (approvalMode === 'copilot-review' && proposalOut) {
      push('--proposal-out', quotePsArg(proposalOut));
    }
    if (profile === 'qwen' && qwenUrl) push('--url', quotePsArg(qwenUrl));
    if (opts.taskText) push('--task', quotePsArg(opts.taskText));
    return parts.join(' ');
  }

  // --- 2) Tryb FULL DUAL-CHAT ---
  if (edition === 'full-dual') {
    push('&', quotePsArg(harnessPs1), 'dual', quotePsArg(workspace));
    if (opts.dualPreset) {
      push('--preset', quotePsArg(opts.dualPreset));
    } else {
      push(quotePsArg(profile), quotePsArg(profile));
    }
    if (cdpUrl) push('--cdp', quotePsArg(cdpUrl));
    if (cmdPolicy) push('--cmd-policy', quotePsArg(cmdPolicy));
    if (approvalMode === 'turbo') {
      push('--turbo');
    } else if (approvalMode === 'approve') {
      push('--approve-writes');
    } else if (approvalMode === 'copilot-review') {
      push('--dry-run');
      if (proposalOut) push('--proposal-out', quotePsArg(proposalOut));
    } else if (approvalMode === 'plan') {
      push('--plan');
    }
    if (onlyFile) push('--only-file', quotePsArg(onlyFile));
    if (opts.pickTabs) push('--pick-tabs');
    if (opts.untilApproved) push('--until-approved');
    if (opts.autoCommit && approvalMode !== 'copilot-review') {
      push('--auto-commit');
      if (opts.autoCommitBranch) push('--auto-commit-branch', quotePsArg(opts.autoCommitBranch));
    }
    if (profile === 'qwen' && qwenUrl) push('--url', quotePsArg(qwenUrl));
    if (opts.taskFile) push('--task-file', quotePsArg(opts.taskFile));
    return parts.join(' ');
  }

  // --- 3) Tryb FULL SINGLE-CHAT ---
  push('&', quotePsArg(harnessPs1), 'run', quotePsArg(workspace), '--profile', quotePsArg(profile));
  if (cdpUrl) push('--cdp', quotePsArg(cdpUrl));
  if (cmdPolicy) push('--cmd-policy', quotePsArg(cmdPolicy));
  if (opts.allowPwsh) push('--allow-pwsh');
  if (approvalMode === 'turbo') {
    push('--turbo');
  } else if (approvalMode === 'approve') {
    push('--approve-writes');
  } else if (approvalMode === 'copilot-review') {
    push('--dry-run');
    if (proposalOut) push('--proposal-out', quotePsArg(proposalOut));
  } else if (approvalMode === 'plan') {
    push('--plan');
  }
  if (onlyFile) push('--only-file', quotePsArg(onlyFile));
  if (opts.autoVerify && approvalMode !== 'copilot-review') push('--auto-verify');
  if (opts.pickTabs) push('--pick-tabs');
  if (opts.autoCommit && approvalMode !== 'copilot-review') {
    push('--auto-commit');
    if (opts.autoCommitBranch) push('--auto-commit-branch', quotePsArg(opts.autoCommitBranch));
  }
  if (profile === 'qwen' && qwenUrl) push('--url', quotePsArg(qwenUrl));
  if (opts.taskFile) push('--task-file', quotePsArg(opts.taskFile));
  return parts.join(' ');
}

/**
 * Buduje precyzyjny prompt z zaznaczonego kodu oraz błędów diagnostycznych VS Code (panel Problems).
 */
function buildSelectionPrompt({ relPath, startLine, endLine, selectedText, diagnostics, instruction, onlyFile }) {
  const lines = [];
  if (instruction && instruction.trim()) {
    lines.push(instruction.trim());
  } else {
    lines.push('Przeanalizuj i popraw wskazany fragment kodu, a następnie uruchom testy projektu i potwierdź exit_code 0.');
  }
  if (onlyFile && relPath) {
    lines.push(`\nOGRANICZENIE: wolno edytować WYŁĄCZNIE plik \`${relPath}\` (inne pliki tylko do odczytu).`);
  }
  if (relPath) {
    const loc = startLine && endLine ? `${relPath} (linie ${startLine}-${endLine})` : relPath;
    lines.push(`\nPlik docelowy: ${loc}`);
  }
  if (selectedText && selectedText.trim()) {
    const clipped = selectedText.length > 3500 ? selectedText.slice(0, 3500) + '\n... [przycięto]' : selectedText;
    lines.push('\nZaznaczony fragment:\n```\n' + clipped + '\n```');
  }
  if (Array.isArray(diagnostics) && diagnostics.length > 0) {
    lines.push('\nBłędy/ostrzeżenia z panelu Problems w VS Code:');
    for (const d of diagnostics.slice(0, 15)) {
      lines.push(`- linia ${d.line}: [${d.severity || 'Error'}] ${d.message}`);
    }
  }
  return lines.join('\n');
}

/**
 * Sprawdza lokalny endpoint CDP (WYŁĄCZNIE 127.0.0.1 / localhost — zero zewnętrznego ruchu).
 */
function probeCdpHttp(cdpUrl, timeoutMs = 900) {
  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL(cdpUrl || 'http://127.0.0.1:9222');
    } catch (_) {
      resolve({ ready: false, browser: '', error: 'Niepoprawny URL CDP' });
      return;
    }
    const host = (parsed.hostname || '').toLowerCase();
    if (host !== '127.0.0.1' && host !== 'localhost') {
      resolve({ ready: false, browser: '', error: 'Dozwolony wyłącznie lokalny host 127.0.0.1' });
      return;
    }
    const req = http.get(
      {
        hostname: host,
        port: Number(parsed.port) || 9222,
        path: '/json/version',
        timeout: timeoutMs,
      },
      (res) => {
        let body = '';
        res.on('data', (chunk) => { body += chunk; });
        res.on('end', () => {
          try {
            const data = JSON.parse(body);
            resolve({ ready: true, browser: String(data.Browser || 'Edge/Chrome'), error: '' });
          } catch (_) {
            resolve({ ready: false, browser: '', error: 'Niepoprawny JSON CDP' });
          }
        });
      }
    );
    req.on('timeout', () => {
      req.destroy();
      resolve({ ready: false, browser: '', error: 'Timeout' });
    });
    req.on('error', () => {
      resolve({ ready: false, browser: '', error: 'Offline' });
    });
  });
}

module.exports = {
  quotePsArg,
  detectHarnessRepo,
  isToolAction,
  buildHarnessCommand,
  buildSelectionPrompt,
  probeCdpHttp,
};
