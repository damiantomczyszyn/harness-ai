'use strict';

/**
 * Silnik podglądu i akceptacji pojedynczych bloków zmian (hunks) dla wtyczki VS Code.
 * 100% czysty JavaScript (zero zależności npm).
 */

function splitLines(text) {
  if (!text) return [];
  return String(text).replace(/\r\n/g, '\n').split('\n');
}

/**
 * Wylicza tablicę bloków zmian (hunks) między `originalText` a `proposedText` za pomocą LCS.
 * Każdy hunk: { id, origStart (0-based), origEnd (exclusive), oldLines, newLines, added, removed }.
 */
function computeHunks(originalText, proposedText) {
  const a = splitLines(originalText);
  const b = splitLines(proposedText);
  const n = a.length;
  const m = b.length;

  // Szybka ścieżka: brak różnic
  if (n === m && a.every((ln, idx) => ln === b[idx])) {
    return [];
  }

  // Przytnij wspólny prefiks i sufiks dla wydajności przy dużych plikach
  let prefix = 0;
  while (prefix < n && prefix < m && a[prefix] === b[prefix]) prefix++;
  let suffix = 0;
  while (suffix < (n - prefix) && suffix < (m - prefix) && a[n - 1 - suffix] === b[m - 1 - suffix]) {
    suffix++;
  }

  const aMid = a.slice(prefix, n - suffix);
  const bMid = b.slice(prefix, m - suffix);
  const nMid = aMid.length;
  const mMid = bMid.length;

  // Zabezpieczenie pamięciowe dla bardzo dużych diffów (> 1200x1200 linii): jeden zbiorczy blok
  if (nMid * mMid > 1440000) {
    return [
      {
        id: 1,
        origStart: prefix,
        origEnd: n - suffix,
        oldLines: aMid,
        newLines: bMid,
        added: bMid.length,
        removed: aMid.length,
      },
    ];
  }

  // Klasyczne DP LCS na środkowym fragmencie
  const dp = Array.from({ length: nMid + 1 }, () => new Int32Array(mMid + 1));
  for (let i = nMid - 1; i >= 0; i--) {
    for (let j = mMid - 1; j >= 0; j--) {
      if (aMid[i] === bMid[j]) {
        dp[i][j] = dp[i + 1][j + 1] + 1;
      } else {
        dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
      }
    }
  }

  // Odtwórz operacje: 'eq' | 'del' | 'ins'
  const ops = [];
  let i = 0;
  let j = 0;
  while (i < nMid && j < mMid) {
    if (aMid[i] === bMid[j]) {
      ops.push({ type: 'eq', aIdx: prefix + i, text: aMid[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ type: 'del', aIdx: prefix + i, text: aMid[i] });
      i++;
    } else {
      ops.push({ type: 'ins', aIdx: prefix + i, text: bMid[j] });
      j++;
    }
  }
  while (i < nMid) {
    ops.push({ type: 'del', aIdx: prefix + i, text: aMid[i] });
    i++;
  }
  while (j < mMid) {
    ops.push({ type: 'ins', aIdx: prefix + i, text: bMid[j] });
    j++;
  }

  // Zgrupuj sąsiadujące operacje 'del'/'ins' w osobne bloki (hunki)
  const hunks = [];
  let cur = null;
  let nextId = 1;
  for (const op of ops) {
    if (op.type === 'eq') {
      if (cur) {
        hunks.push(cur);
        cur = null;
      }
      continue;
    }
    if (!cur) {
      cur = {
        id: nextId++,
        origStart: op.aIdx,
        origEnd: op.aIdx,
        oldLines: [],
        newLines: [],
        added: 0,
        removed: 0,
      };
    }
    if (op.type === 'del') {
      cur.oldLines.push(op.text);
      cur.origEnd = Math.max(cur.origEnd, op.aIdx + 1);
      cur.removed += 1;
    } else {
      cur.newLines.push(op.text);
      cur.added += 1;
    }
  }
  if (cur) hunks.push(cur);
  return hunks;
}

/**
 * Stosuje pojedynczy hunk do aktualnej treści pliku i zwraca nową treść (z zachowaniem EOL).
 */
function applySingleHunk(currentText, hunk) {
  const eol = String(currentText || '').includes('\r\n') ? '\r\n' : '\n';
  const lines = splitLines(currentText);
  const start = Math.max(0, Math.min(lines.length, hunk.origStart));
  const end = Math.max(start, Math.min(lines.length, hunk.origEnd));
  const updated = [
    ...lines.slice(0, start),
    ...(hunk.newLines || []),
    ...lines.slice(end),
  ];
  return updated.join(eol);
}

/**
 * Zwraca czytelny podgląd Markdown jednego hunku do tooltipa Hover w edytorze VS Code.
 */
function formatHunkHoverMarkdown(hunk) {
  const lines = [`**Harness AI — Propozycja zmiany #${hunk.id}** (+${hunk.added} / -${hunk.removed})`, '', '```diff'];
  for (const o of (hunk.oldLines || []).slice(0, 20)) {
    lines.push('- ' + o);
  }
  for (const n of (hunk.newLines || []).slice(0, 20)) {
    lines.push('+ ' + n);
  }
  lines.push('```');
  return lines.join('\n');
}

module.exports = {
  splitLines,
  computeHunks,
  applySingleHunk,
  formatHunkHoverMarkdown,
};
