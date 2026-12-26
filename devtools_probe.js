/*
 * devtools_probe.js — sonda struktury DOM web-chatu dla web_agent_harness.py
 *
 * Użycie: otwórz czat (np. wewnętrzny Qwen), naciśnij F12 -> zakładka Console,
 * wklej CAŁY ten plik i naciśnij Enter. Wynik (JSON) trafia do schowka,
 * do konsoli oraz do zmiennej window.__harnessProbeResult.
 *
 * Wskazówki:
 *  - Najpierw wyślij w czacie krótkie pytanie z prośbą o blok kodu, żeby na stronie
 *    były bąbelki użytkownika i AI oraz element <pre>.
 *  - Aby precyzyjnie wskazać bąbelek AI: ZAZNACZ myszką fragment odpowiedzi AI
 *    i dopiero wtedy uruchom harnessProbe() — dostaniesz łańcuch przodków zaznaczenia.
 *  - Aby złapać przycisk Stop: zadaj długie pytanie i W TRAKCIE generowania
 *    wpisz w konsoli: harnessProbe()
 *
 * PRYWATNOŚĆ: sonda NIE zbiera treści rozmów ani wartości pól. Zapisuje wyłącznie
 * nazwy tagów, klasy, id, wybrane atrybuty UI (role, aria-label, title, placeholder,
 * data-testid), rozmiary elementów, liczności i długości tekstu (liczby).
 * Nie wysyła niczego w sieć.
 */
(function () {
  'use strict';

  var MAX_ITEMS = 15;
  var HASHY = /^(css|sc|jsx|svelte|emotion|tw|ng-tns|ng-trigger|enable|mdc|mat-mdc)-|^ng-star-inserted$|^lr\d+$|^_[A-Za-z0-9_-]{5,}$|[0-9a-f]{6,}|^[A-Za-z]{1,3}[0-9][A-Za-z0-9]{3,}$/;
  var AI_RX = /assistant|bot|answer|response|model|markdown|reply|\bai\b|ai-|-ai|qwen|llm/i;
  var USER_RX = /user|human|query|question|prompt|self|\bme\b|mine|sender/i;
  var MSG_RX = /markdown|message|msg|response|answer|assistant|bot|reply|chat-item|bubble|prose|turn|conversation-item/i;
  var THINK_RX = /think|thought|reason|chain-of-thought/i;
  var STOP_RX = /\b(?:stop|zatrzymaj|przerwij|abort|cancel|interrupt|halt)\b|stop-response|stop-button/i;
  var SEND_RX = /\b(?:send|wy[sś]lij|submit|prze[sś]lij)\b|send-button|send-message/i;
  var NAV_BTN_RX = /list-item|nav-item|sidebar|menu-item|conversation-item/i;

  function cssEsc(s) {
    return (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/[^A-Za-z0-9_-]/g, '\\$&');
  }

  function isVisible(el) {
    try {
      var r = el.getBoundingClientRect();
      var cs = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
    } catch (e) { return false; }
  }

  function stableClasses(el) {
    var out = [];
    var list = el.classList ? Array.prototype.slice.call(el.classList) : [];
    for (var i = 0; i < list.length && out.length < 3; i++) {
      var c = list[i];
      if (c.length < 40 && !HASHY.test(c)) out.push(c);
    }
    return out;
  }

  function simpleSelector(el) {
    var tag = el.tagName.toLowerCase();
    if (el.id && !HASHY.test(el.id) && el.id.length < 40) return tag + '#' + cssEsc(el.id);
    var testid = el.getAttribute('data-testid');
    if (testid && testid.length < 60) return tag + '[data-testid="' + testid.replace(/"/g, '\\"') + '"]';
    var cls = stableClasses(el);
    if (cls.length) return tag + '.' + cls.map(cssEsc).join('.');
    var role = el.getAttribute('role');
    if (role) return tag + '[role="' + role + '"]';
    if (el.getAttribute('contenteditable') === 'true') return tag + "[contenteditable='true']";
    return tag;
  }

  function countMatches(sel, doc) {
    var root = doc || document;
    var total = 0;
    var stack = [root];
    while (stack.length) {
      var cur = stack.pop();
      try { total += cur.querySelectorAll(sel).length; } catch (e) { return -1; }
      try {
        var allEls = cur.querySelectorAll('*');
        for (var i = 0; i < allEls.length; i++) {
          if (allEls[i].shadowRoot) stack.push(allEls[i].shadowRoot);
        }
      } catch (e) {}
    }
    return total;
  }

  function isInShadow(el) {
    try {
      var rn = el.getRootNode && el.getRootNode();
      return !!(rn && rn.host);
    } catch (e) { return false; }
  }

  function queryDeep(el, sel) {
    try {
      if (el.querySelector && el.querySelector(sel)) return true;
      if (el.shadowRoot && el.shadowRoot.querySelector(sel)) return true;
      var kids = el.querySelectorAll ? el.querySelectorAll('*') : [];
      for (var i = 0; i < kids.length; i++) {
        if (kids[i].shadowRoot && kids[i].shadowRoot.querySelector(sel)) return true;
      }
    } catch (e) {}
    return false;
  }

  function detectWebUIEngine(doc, all) {
    var has = function (sel) { return countMatches(sel, doc) > 0; };
    if (has('#chat-input') && (has('.chat-assistant') || has('.markdown-prose') || has('#messages-container'))) return 'openwebui';
    if (has('.ds-markdown')) return 'deepseek';
    if (has('rich-textarea') || has('model-response')) return 'gemini';
    if (has('.qwen-markdown') || /qwen/i.test(location.hostname + ' ' + location.pathname)) return 'qwen-webui';
    if (has('#prompt-textarea') && has('[data-testid="message-item"]')) return 'librechat';
    if (has('.gradio-container') || has('[data-testid="chatbot"]')) return 'gradio';
    if (all.some(function (e) { return /lobe/i.test(String(e.className || '')); })) return 'lobechat';
    return 'generic';
  }

  function ancestorChain(el, depth) {
    var chain = [];
    var cur = el;
    while (cur && cur.nodeType === 1 && chain.length < depth) {
      chain.push(simpleSelector(cur));
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    return chain;
  }

  function signatureText(el, levels) {
    var parts = [];
    var cur = el;
    for (var i = 0; cur && cur.nodeType === 1 && i < levels; i++) {
      parts.push(cur.tagName, cur.className && cur.className.baseVal === undefined ? cur.className : '',
        cur.getAttribute('data-role') || '', cur.getAttribute('data-message-author-role') || '',
        cur.getAttribute('data-testid') || '', cur.getAttribute('aria-label') || '');
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    return parts.join(' ');
  }

  function describe(el, doc) {
    var r = el.getBoundingClientRect();
    var sel = simpleSelector(el);
    var attrs = {};
    ['role', 'type', 'name', 'data-testid', 'aria-label', 'title', 'placeholder', 'contenteditable',
      'data-role', 'data-message-author-role', 'disabled'].forEach(function (a) {
      if (el.hasAttribute && el.hasAttribute(a)) attrs[a] = (el.getAttribute(a) || '').slice(0, 80);
    });
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      classes: el.classList ? Array.prototype.slice.call(el.classList, 0, 8) : [],
      attrs: attrs,
      visible: isVisible(el),
      inShadow: isInShadow(el),
      size: [Math.round(r.width), Math.round(r.height)],
      selector: sel,
      matchCount: countMatches(sel, doc),
      ancestors: ancestorChain(el.parentElement || (el.getRootNode && el.getRootNode().host), 5)
    };
  }

  // Przechodzi po DOM, w tym po otwartych Shadow Root
  function collectAll(root, shadowHosts) {
    var out = [];
    var stack = [root];
    while (stack.length) {
      var node = stack.pop();
      var kids = node.children || [];
      for (var i = kids.length - 1; i >= 0; i--) {
        var el = kids[i];
        out.push(el);
        if (el.shadowRoot) {
          shadowHosts.push(el.tagName.toLowerCase());
          stack.push(el.shadowRoot);
        }
        stack.push(el);
      }
    }
    return out;
  }

  function probeDocument(doc, frameSelector) {
    var shadowHosts = [];
    var all = collectAll(doc, shadowHosts);
    var res = { frame: frameSelector || '', engine: detectWebUIEngine(doc, all), inputs: [], messageGroups: [],
      thinkingSelectors: [], buttons: { stop: [], send: [], nearInput: [] },
      codeBlocks: { count: 0, codeMirrorCount: 0, samples: [] }, shadowHosts: [] };

    // --- kontenery thinking (<details>, .thinking, model-thoughts itp.)
    var thinkSet = {};
    all.forEach(function (el) {
      var tag = el.tagName.toLowerCase();
      var sig = tag + ' ' + (typeof el.className === 'string' ? el.className : '') + ' ' + (el.getAttribute('data-testid') || '');
      if (tag === 'details' || tag === 'model-thoughts' || THINK_RX.test(sig)) {
        var s = tag === 'details' ? 'details' : simpleSelector(el);
        thinkSet[s] = true;
      }
    });
    res.thinkingSelectors = Object.keys(thinkSet).slice(0, 6);

    // --- pola wejściowe
    var inputs = all.filter(function (el) {
      var t = el.tagName.toLowerCase();
      return t === 'textarea' || (t === 'input' && /^(text|search)?$/.test(el.type || '')) ||
        el.getAttribute('contenteditable') === 'true' || el.getAttribute('role') === 'textbox';
    });
    inputs.sort(function (a, b) { return (isVisible(b) ? 1 : 0) - (isVisible(a) ? 1 : 0); });
    inputs.slice(0, MAX_ITEMS).forEach(function (el) {
      var d = describe(el, doc);
      d.inputType = (el.tagName.toLowerCase() === 'textarea' || el.tagName.toLowerCase() === 'input') ? 'textarea' : 'contenteditable';
      d.focused = (doc.activeElement === el);
      res.inputs.push(d);
    });

    // --- bąbelki wiadomości (grupowane po selektorze)
    var groups = {};
    all.forEach(function (el) {
      var sig = el.tagName + ' ' + (el.id || '') + ' ' + (typeof el.className === 'string' ? el.className : '') + ' ' +
        (el.getAttribute('data-role') || '') + ' ' + (el.getAttribute('data-message-author-role') || '') + ' ' +
        (el.getAttribute('data-testid') || '');
      if (!MSG_RX.test(sig)) return;
      var len = (el.textContent || '').length;   // tylko długość, bez treści
      if (len < 2) return;
      var sel = simpleSelector(el);
      var g = groups[sel] || (groups[sel] = { selector: sel, count: 0, withPre: 0, totalLen: 0, ai: 0, user: 0, think: 0, sample: null });
      g.count++;
      g.totalLen += len;
      if (queryDeep(el, 'pre, .cm-content')) g.withPre++;
      var ctx = signatureText(el, 6);
      if (AI_RX.test(ctx)) g.ai++;
      if (USER_RX.test(ctx)) g.user++;
      if (THINK_RX.test(ctx)) g.think++;
      if (!g.sample) g.sample = describe(el, doc);
    });
    res.messageGroups = Object.keys(groups).map(function (k) {
      var g = groups[k];
      var guess = g.ai > g.user ? 'assistant' : (g.user > g.ai ? 'user' : 'unknown');
      return { selector: g.selector, count: g.count, withPre: g.withPre, avgTextLen: Math.round(g.totalLen / g.count),
        roleGuess: guess, inThinking: g.think >= g.count, matchCount: countMatches(g.selector, doc), sample: g.sample };
    }).sort(function (a, b) {
      var sa = (a.roleGuess === 'assistant' ? 4 : 0) + (a.withPre ? 2 : 0) + (/markdown|prose/i.test(a.selector) ? 2 : 0) - (a.inThinking ? 3 : 0);
      var sb = (b.roleGuess === 'assistant' ? 4 : 0) + (b.withPre ? 2 : 0) + (/markdown|prose/i.test(b.selector) ? 2 : 0) - (b.inThinking ? 3 : 0);
      return sb - sa || b.count - a.count;
    }).slice(0, MAX_ITEMS);

    // --- przyciski
    var buttons = all.filter(function (el) {
      return el.tagName.toLowerCase() === 'button' || el.getAttribute('role') === 'button';
    });
    var mainInput = inputs.filter(isVisible)[0];
    var inputArea = null;
    if (mainInput) {
      inputArea = mainInput;
      for (var i = 0; i < 5 && inputArea.parentElement; i++) inputArea = inputArea.parentElement;
    }
    function isNavButton(el) {
      var cls = typeof el.className === 'string' ? el.className : '';
      if (NAV_BTN_RX.test(cls)) return true;
      try { return !!el.closest('nav, aside, [role="navigation"]'); } catch (e) { return false; }
    }
    buttons.forEach(function (el) {
      if (isNavButton(el)) return;
      var sig = [el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-testid'),
        typeof el.className === 'string' ? el.className : '', el.id].join(' ');
      var near = !!(inputArea && inputArea.contains(el));
      if (STOP_RX.test(sig) && res.buttons.stop.length < MAX_ITEMS) {
        var ds = describe(el, doc);
        ds.nearInput = near;
        res.buttons.stop.push(ds);
      } else if (SEND_RX.test(sig) && res.buttons.send.length < MAX_ITEMS) {
        var de = describe(el, doc);
        de.nearInput = near;
        res.buttons.send.push(de);
      }
    });
    var btnScore = function (b) {
      return (b.nearInput ? 8 : 0) + (b.visible ? 4 : 0) + (b.matchCount > 0 && b.matchCount <= 2 ? 3 : 0);
    };
    res.buttons.stop.sort(function (a, b) { return btnScore(b) - btnScore(a); });
    res.buttons.send.sort(function (a, b) { return btnScore(b) - btnScore(a); });
    if (inputArea) {
      buttons.filter(function (b) { return inputArea.contains(b) && isVisible(b); }).slice(0, MAX_ITEMS).forEach(function (b) {
        var d = describe(b, doc);
        d.hasSvgIcon = !!b.querySelector('svg');
        d.disabled = !!b.disabled || b.getAttribute('aria-disabled') === 'true';
        res.buttons.nearInput.push(d);
      });
    }

    // --- bloki kodu (<pre> oraz CodeMirror .cm-content np. w Open WebUI)
    var pres = all.filter(function (el) { return el.tagName.toLowerCase() === 'pre'; });
    var cms = all.filter(function (el) { return el.classList && el.classList.contains('cm-content'); });
    res.codeBlocks.count = pres.length;
    res.codeBlocks.codeMirrorCount = cms.length;
    pres.concat(cms).slice(-3).forEach(function (el) {
      res.codeBlocks.samples.push({ selector: simpleSelector(el), hasCode: !!el.querySelector('code'),
        childTags: Array.prototype.slice.call(el.children, 0, 5).map(function (c) { return c.tagName.toLowerCase(); }),
        ancestors: ancestorChain(el.parentElement, 6) });
    });

    res.shadowHosts = shadowHosts.slice(0, MAX_ITEMS);
    return res;
  }

  function probe() {
    var result = {
      probeVersion: 2,
      origin: location.origin,
      pathDepth: location.pathname.split('/').filter(Boolean).length,
      timestamp: new Date().toISOString(),
      userAgent: navigator.userAgent.replace(/\(.*?\)/, '(...)'),
      detectedEngine: 'generic',
      selectionChain: [],
      iframes: [],
      main: null,
      frames: [],
      suggested: {}
    };

    var sel = window.getSelection && window.getSelection();
    if (sel && sel.rangeCount && !sel.isCollapsed) {
      var node = sel.anchorNode;
      var el = node && (node.nodeType === 1 ? node : node.parentElement);
      var cur = el;
      for (var i = 0; cur && cur.nodeType === 1 && i < 14; i++) {
        var s = simpleSelector(cur);
        result.selectionChain.push({ selector: s, matchCount: countMatches(s, document),
          containsPre: !!cur.querySelector('pre'), classes: Array.prototype.slice.call(cur.classList || [], 0, 6) });
        cur = cur.parentElement;
      }
    }

    result.main = probeDocument(document, '');

    Array.prototype.slice.call(document.querySelectorAll('iframe')).forEach(function (f, idx) {
      var info = { index: idx, selector: simpleSelector(f), origin: '', sameOrigin: false, size: [f.clientWidth, f.clientHeight] };
      try { info.origin = new URL(f.src || 'about:blank', location.href).origin; } catch (e) { info.origin = '?'; }
      try {
        var d = f.contentDocument;
        if (d && d.documentElement) {
          info.sameOrigin = true;
          var fsel = info.selector === 'iframe' ? 'iframe >> nth=' + idx : info.selector;
          result.frames.push(probeDocument(d, fsel));
        }
      } catch (e) { /* inny origin — brak dostępu */ }
      result.iframes.push(info);
    });

    // --- sugestie do profiles.json
    var scopes = [result.main].concat(result.frames);
    var best = null;
    scopes.forEach(function (sc) {
      var vis = sc.inputs.filter(function (x) { return x.visible; });
      if (!best && vis.length) best = { scope: sc, input: vis[0] };
    });
    var scope = best ? best.scope : result.main;
    result.detectedEngine = scope.engine || result.main.engine || 'generic';
    var nonThinkAi = scope.messageGroups.filter(function (g) { return g.roleGuess === 'assistant' && !g.inThinking; });
    var ai = nonThinkAi[0] || scope.messageGroups.filter(function (g) { return g.roleGuess === 'assistant'; })[0] || scope.messageGroups[0];
    if (result.selectionChain.length) {
      var preferred = result.selectionChain.filter(function (c) { return /markdown|prose|content|message|answer|response/i.test(c.selector) && c.matchCount > 0; })[0];
      if (preferred) ai = { selector: preferred.selector };
    }
    var stop = scope.buttons.stop[0];
    var send = scope.buttons.send.filter(function (b) { return b.nearInput || (b.matchCount > 0 && b.matchCount <= 2); })[0] || scope.buttons.send[0];
    var codeSel = (scope.codeBlocks.codeMirrorCount > 0 && scope.codeBlocks.count === 0)
      ? '.cm-content'
      : (scope.codeBlocks.codeMirrorCount > 0 ? 'pre, .cm-content' : 'pre');
    var thinkSel = (scope.thinkingSelectors && scope.thinkingSelectors.length)
      ? scope.thinkingSelectors.join(', ')
      : '';
    result.suggested = {
      engine: result.detectedEngine,
      input_selector: best ? best.input.selector : '',
      input_type: best ? best.input.inputType : 'auto',
      assistant_msg_selector: ai ? ai.selector : '',
      send_button_selector: send ? send.selector : '',
      stop_button_selector: stop ? stop.selector : '',
      code_block_selector: codeSel,
      thinking_selector: thinkSel,
      frame_selector: scope.frame || '',
      _notes: [
        'Wykryty silnik WebUI: ' + result.detectedEngine + (scope.shadowHosts.length ? ' (wykryto Shadow DOM: Playwright automatycznie przebija otwarty Shadow DOM).' : '.'),
        'Zweryfikuj: liczba dopasowań assistant_msg_selector powinna rosnąć o 1 z każdą odpowiedzią AI i NIE obejmować bąbelków użytkownika.',
        stop ? 'Przycisk Stop wykryty.' : 'Nie wykryto przycisku Stop — uruchom harnessProbe() ponownie W TRAKCIE generowania odpowiedzi.',
        thinkSel ? ('Wykryto kontenery thinking (' + thinkSel + ') — odpowiedzi wewnątrz zostaną automatycznie pominięte.') : 'Brak kontenerów thinking na stronie.',
        result.selectionChain.length ? 'Użyto zaznaczenia do wskazania bąbelka AI.' : 'Wskazówka: zaznacz fragment odpowiedzi AI i uruchom harnessProbe() ponownie, aby uzyskać dokładniejszy selektor.'
      ]
    };

    var json = JSON.stringify(result, null, 2);
    window.__harnessProbeResult = result;
    var copied = false;
    try { if (typeof copy === 'function') { copy(json); copied = true; } } catch (e) { /* brak copy() */ }
    if (!copied && navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(json).then(function () {
        console.log('[harness-probe] JSON skopiowany do schowka (clipboard API).');
      }, function () {
        console.log('[harness-probe] Nie udało się skopiować — skopiuj JSON z konsoli lub: copy(JSON.stringify(window.__harnessProbeResult, null, 2))');
      });
    }
    console.log('[harness-probe] Sugestie do profiles.json:', result.suggested);
    console.log(json);
    if (copied) console.log('[harness-probe] JSON skopiowany do schowka.');
    return result.suggested;
  }

  window.harnessProbe = probe;
  return probe();
})();
