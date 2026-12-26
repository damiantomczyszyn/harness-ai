'use strict';

(function () {
  const root = document.documentElement;
  const $ = (id) => document.getElementById(id);

  // --- Language Switcher (EN / PL) ---
  function setLang(lang) {
    const clean = lang === 'pl' ? 'pl' : 'en';
    root.setAttribute('data-lang', clean);
    root.setAttribute('lang', clean);
    try { localStorage.setItem('harness_docs_lang', clean); } catch (_) {}
    document.querySelectorAll('[data-set-lang]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-set-lang') === clean);
    });
    updateSandboxSim();
  }

  let initLang = 'en';
  try {
    const saved = localStorage.getItem('harness_docs_lang');
    if (saved === 'pl' || saved === 'en') initLang = saved;
    else if (new URLSearchParams(location.search).get('lang') === 'pl') initLang = 'pl';
  } catch (_) {}

  document.querySelectorAll('[data-set-lang]').forEach((b) => {
    b.addEventListener('click', () => setLang(b.getAttribute('data-set-lang')));
  });

  // --- Light / Dark Theme Switcher (Clean Light default) ---
  function setTheme(theme) {
    const clean = theme === 'dark' ? 'dark' : 'light';
    root.setAttribute('data-theme', clean);
    try { localStorage.setItem('harness_docs_theme', clean); } catch (_) {}
    const btn = $('themeToggle');
    if (btn) btn.textContent = clean === 'dark' ? 'Light' : 'Dark';
  }

  let initTheme = 'light';
  try {
    const saved = localStorage.getItem('harness_docs_theme');
    if (saved === 'dark' || saved === 'light') initTheme = saved;
  } catch (_) {}
  setTheme(initTheme);
  if ($('themeToggle')) {
    $('themeToggle').addEventListener('click', () => {
      setTheme(root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
    });
  }

  // --- Copy Buttons ---
  document.querySelectorAll('.copy-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pre = btn.closest('.code-box')?.querySelector('pre');
      if (!pre) return;
      try {
        await navigator.clipboard.writeText(pre.textContent || '');
        const prev = btn.textContent;
        btn.textContent = root.getAttribute('data-lang') === 'pl' ? 'Skopiowano' : 'Copied';
        setTimeout(() => { btn.textContent = prev; }, 1300);
      } catch (_) {}
    });
  });

  // --- Interactive Example 1: CLI Command Builder ---
  function updateBuilder() {
    const out = $('builderOutput');
    if (!out) return;
    const ed = $('bEdition').value;
    const mode = $('bMode').value;
    const pol = $('bPolicy').value;
    const prof = $('bProfile').value;
    const domain = ($('bDomain').value || 'chat.local').trim();
    const useLoop = $('bLoop').checked;
    const useCommit = $('bCommit').checked;
    const useLint = $('bLint').checked;
    const useOnly = $('bOnly').checked;
    const usePick = $('bPick').checked;

    let cmd = '';
    if (ed === 'minimal-branch') {
      const parts = ['C:\\Tools\\qwen-harness\\run.ps1', `--domain ${domain}`];
      if (mode === 'turbo') parts.push('--turbo');
      else parts.push('--mode approve');
      if (pol === 'strict') parts.push('--strict');
      else parts.push('--no-strict');
      if (usePick) parts.push('--pick-tab');
      if (useLoop) parts.push('--loop --improve-rounds 3');
      if (useOnly) parts.push('--only-file app.py');
      cmd = parts.join(' ');
    } else if (ed === 'full-dual') {
      const preset = prof === 'qwen' ? 'qwen-dual' : prof === 'gemini' ? 'gemini-dual' : prof === 'openwebui' ? 'openwebui-dual' : 'deepseek-dual';
      const parts = ['.\\harness.ps1 dual C:\\Work\\Project', `--preset ${preset}`, `--cmd-policy ${pol}`];
      if (mode === 'turbo') parts.push('--turbo');
      else if (mode === 'approve') parts.push('--approve-writes');
      else if (mode === 'plan') parts.push('--plan');
      else if (mode === 'copilot') parts.push('--dry-run');
      if (usePick) parts.push('--pick-tabs');
      if (useLoop) parts.push('--until-approved');
      if (useCommit && mode !== 'plan' && mode !== 'copilot') parts.push('--auto-commit --auto-commit-branch harness/work');
      if (useLint) parts.push('--lint-cmd "python -m py_compile {file}"');
      if (useOnly) parts.push('--only-file app.py');
      cmd = parts.join(' ');
    } else {
      const parts = ['.\\harness.ps1 run C:\\Work\\Project', `--profile ${prof}`, `--cmd-policy ${pol}`];
      if (prof === 'qwen' && domain) parts.push(`--url https://${domain}`);
      if (mode === 'turbo') parts.push('--turbo');
      else if (mode === 'approve') parts.push('--approve-writes');
      else if (mode === 'plan') parts.push('--plan');
      else if (mode === 'copilot') parts.push('--dry-run');
      if (usePick) parts.push('--pick-tabs');
      if (useCommit && mode !== 'plan' && mode !== 'copilot') parts.push('--auto-commit --auto-commit-branch harness/work');
      if (useLint) parts.push('--lint-cmd "python -m py_compile {file}"');
      if (useOnly) parts.push('--only-file app.py');
      cmd = parts.join(' ');
    }
    out.textContent = cmd;
  }

  ['bEdition', 'bMode', 'bPolicy', 'bProfile', 'bDomain', 'bLoop', 'bCommit', 'bLint', 'bOnly', 'bPick'].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener(el.tagName === 'INPUT' && el.type === 'text' ? 'input' : 'change', updateBuilder);
  });
  updateBuilder();

  // --- Interactive Example 2: Sandbox Policy Simulator ---
  function evaluateSandbox(input, policy, turbo) {
    const isPl = root.getAttribute('data-lang') === 'pl';
    const raw = (input || '').trim();
    if (!raw) return { cls: 'warn', msg: isPl ? 'Wpisz ścieżkę pliku albo komendę powyżej.' : 'Enter a file path or command above.' };

    // Heuristic: looks like a file path if no spaces and no known command prefix
    const first = raw.split(/\s+/)[0].toLowerCase().replace(/\.exe$/, '');
    const isCmd = /\s/.test(raw) || ['python', 'pytest', 'dotnet', 'node', 'npm', 'git', 'powershell', 'pwsh', 'curl', 'cmd'].includes(first);

    if (!isCmd) {
      if (raw.includes('..')) return { cls: 'err', msg: isPl ? 'BLOCKED (safe_path): segment ".." (wyjście poza katalog projektu).' : 'BLOCKED (safe_path): ".." path traversal outside workspace.' };
      if (/^[A-Za-z]:|^[\\/]|^~/.test(raw) || raw.includes(':')) return { cls: 'err', msg: isPl ? 'BLOCKED (safe_path): ścieżka absolutna lub strumień NTFS ADS (:).' : 'BLOCKED (safe_path): absolute path or NTFS Alternate Data Stream (:).' };
      if (/(?:^|[\\/])(\.env(?:\.|$)|secrets\.json|credentials\.json|.*\.key$|.*\.pem$)/i.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (sensitive): plik sekretów/kluczy jest chroniony.' : 'BLOCKED (sensitive): secret/key file is write & read protected.' };
      if (/^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\.|$)/i.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (safe_path): zastrzeżona nazwa urządzenia Windows.' : 'BLOCKED (safe_path): Windows reserved device name.' };
      if (policy === 'readonly') return { cls: 'warn', msg: isPl ? 'READ ONLY: odczyt dozwolony, zapis zablokowany (tryb readonly / --plan).' : 'READ ONLY: read allowed, file writes blocked (readonly / --plan).' };
      return { cls: 'ok', msg: isPl ? 'ALLOWED (safe_path): ścieżka wewnątrz katalogu projektu.' : 'ALLOWED (safe_path): valid path strictly inside workspace.' };
    }

    if (/[&|;><`\r\n]|\$\(|\^/.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (validate_command): operatory powłoki (& | ; > < ` $() ^) są zablokowane.' : 'BLOCKED (validate_command): shell chaining/redirection operators are blocked.' };
    if (/%[A-Za-z_]+%|\$env:|\$[A-Za-z_]+/i.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (validate_command): zmienne środowiskowe (%VAR%, $env:) są zablokowane.' : 'BLOCKED (validate_command): environment variable expansion is blocked.' };
    if (/\.\./.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (validate_command): fragment ".." jest zablokowany.' : 'BLOCKED (validate_command): ".." traversal in command is blocked.' };
    if (/\b(?:runserver|dotnet\s+watch|npm\s+start)\b|--watch\b/i.test(raw)) return { cls: 'err', msg: isPl ? 'BLOCKED (validate_command): komenda serwerowa / watch zawiesiłaby terminal.' : 'BLOCKED (validate_command): hanging server or watch command is blocked.' };
    if (['curl', 'wget', 'cmd', 'bash', 'sh', 'reg', 'certutil'].includes(first)) return { cls: 'err', msg: isPl ? `BLOCKED (validate_command): program '${first}' jest zablokowany w sandboxie.` : `BLOCKED (validate_command): binary '${first}' is blocked in sandbox.` };

    if (first === 'powershell' || first === 'pwsh') {
      if (/-enc|encodedcommand|\biex\b|invoke-webrequest|downloadstring|bypass/i.test(raw)) {
        return { cls: 'err', msg: isPl ? 'BLOCKED (PowerShell): zabroniona flaga/komenda (-EncodedCommand / IEX / sieć / Bypass).' : 'BLOCKED (PowerShell): forbidden PowerShell pattern (-EncodedCommand / IEX / network / Bypass).' };
      }
      if (!/-noprofile/i.test(raw) || !/-noninteractive/i.test(raw) || !/-file\s+\S+\.ps1/i.test(raw)) {
        return { cls: 'err', msg: isPl ? 'BLOCKED (PowerShell): wymagane flagi -NoProfile -NonInteractive -File <lokalny_skrypt.ps1>.' : 'BLOCKED (PowerShell): requires -NoProfile -NonInteractive -File <local_script.ps1>.' };
      }
      if (policy === 'strict') {
        return { cls: 'warn', msg: isPl ? 'MANUAL APPROVAL REQUIRED [y/N]: polityka strict — PowerShell ZAWSZE pyta ręcznie (nawet w TURBO).' : 'MANUAL APPROVAL REQUIRED [y/N]: strict policy — PowerShell ALWAYS prompts manually (even in TURBO).' };
      }
    }

    if (policy === 'strict') {
      const strictOk = ['python', 'python3', 'py', 'pytest', 'dotnet', 'node', 'npm', 'npx', 'git', 'dir', 'ls', 'powershell', 'pwsh'];
      if (!strictOk.includes(first)) return { cls: 'err', msg: isPl ? `BLOCKED (--cmd-policy strict): '${first}' poza białą listą narzędzi dev.` : `BLOCKED (--cmd-policy strict): '${first}' is outside the developer allowlist.` };
      const sub = (raw.split(/\s+/)[1] || '').toLowerCase();
      if (first === 'git' && !['status', 'diff', 'log', 'show', 'branch'].includes(sub)) {
        return { cls: 'err', msg: isPl ? `BLOCKED (--cmd-policy strict): 'git ${sub}' zablokowane (dozwolone tylko git read-only).` : `BLOCKED (--cmd-policy strict): 'git ${sub}' blocked (only read-only git allowed).` };
      }
    }
    if (policy === 'readonly') {
      if (!/^(?:python|pytest|dotnet\s+(?:build|test)|node\s+--check|git\s+(?:status|diff|log))/i.test(raw)) {
        return { cls: 'err', msg: isPl ? 'BLOCKED (readonly / --plan): dozwolone wyłącznie komendy diagnostyczne / testy.' : 'BLOCKED (readonly / --plan): only read-only checks and tests permitted.' };
      }
    }
    return turbo
      ? { cls: 'ok', msg: isPl ? 'ALLOWED (TURBO): bezpieczna komenda wykonana automatycznie wewnątrz sandboxa.' : 'ALLOWED (TURBO): safe command runs automatically inside workspace sandbox.' }
      : { cls: 'ok', msg: isPl ? 'ALLOWED (APPROVE): komenda przeszła walidację — harness poprosi o [y/N] przed uruchomieniem.' : 'ALLOWED (APPROVE): passed validation — harness asks [y/N] before running.' };
  }

  function updateSandboxSim() {
    const inp = $('simInput');
    const out = $('simResult');
    if (!inp || !out) return;
    const res = evaluateSandbox(inp.value, $('simPolicy').value, $('simTurbo').checked);
    out.className = 'verdict ' + res.cls;
    out.textContent = res.msg;
  }

  if ($('simInput')) {
    $('simInput').addEventListener('input', updateSandboxSim);
    $('simPolicy').addEventListener('change', updateSandboxSim);
    $('simTurbo').addEventListener('change', updateSandboxSim);
    document.querySelectorAll('[data-sample]').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('simInput').value = btn.getAttribute('data-sample') || '';
        updateSandboxSim();
      });
    });
  }

  // --- Tabbed Code Switcher ---
  document.querySelectorAll('.tabs').forEach((group) => {
    const btns = group.querySelectorAll('.tab-btn');
    const panels = group.querySelectorAll('.tab-panel');
    btns.forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.getAttribute('data-tab');
        btns.forEach((b) => b.classList.toggle('active', b === btn));
        panels.forEach((p) => p.classList.toggle('active', p.getAttribute('data-panel') === target));
      });
    });
  });

  // --- Sidebar Scroll-Spy ---
  const navLinks = Array.from(document.querySelectorAll('.sidebar a[href^="#"]'));
  const sections = navLinks
    .map((a) => document.querySelector(a.getAttribute('href')))
    .filter(Boolean);
  if ('IntersectionObserver' in window && sections.length) {
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const id = '#' + entry.target.id;
            navLinks.forEach((a) => a.classList.toggle('active', a.getAttribute('href') === id));
          }
        }
      },
      { rootMargin: '-18% 0px -70% 0px', threshold: 0 }
    );
    sections.forEach((s) => observer.observe(s));
  }

  setLang(initLang);
})();
