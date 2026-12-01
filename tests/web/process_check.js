// Process panel pipeline test (docs/reference/PROCESS_PANEL.md): stub
// window.WebSocket so app.js's real Connection.connect() gets a fake socket,
// feed the exact server message JSON, and assert on the panel's DOM.
//
// What it pins down: one group per turn_id (a voice turn beside a typed
// turn keeps its own group); the speaker's name on a typed turn; pulse and
// telegram turns opened by processing_started and filled by their own
// event; tool_error as a marked step that does not end the turn; the
// delegation detail parse; tool-loop continuation rounds; a background
// watch check in its own group; unanchored events landing in the latest turn; a
// mid-turn join opening a group; inert markup; the bounded window; the
// collapse toggle.
const { chromium } = require('playwright-core');
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..', 'interface', 'web');
const server = http.createServer((req, res) => {
  let p = req.url.split('?')[0];
  if (p === '/') p = '/index.html';
  p = p.replace(/^\/static\//, '/');
  const file = path.join(ROOT, p);
  if (!file.startsWith(ROOT) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404); res.end(); return;
  }
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' };
  res.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream' });
  res.end(fs.readFileSync(file));
});

(async () => {
  await new Promise(r => server.listen(8939, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(() => {
    window.marked = { setOptions: () => {}, parse: (t) => '<p>' + t + '</p>' };
    window.hljs = { getLanguage: () => null, highlight: () => ({value:''}), highlightAuto: () => ({value:''}), highlightElement: () => {} };
    window.WebSocket = class {
      constructor() { window.__ws = this; setTimeout(() => this.onopen && this.onopen(), 0); }
      send() {} close() {}
    };
    window.__recv = (obj) => window.__ws.onmessage({ data: JSON.stringify(obj) });
  });
  await page.goto('http://127.0.0.1:8939/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const results = await page.evaluate(async () => {
    const out = {};
    const content = document.getElementById('process-panel-content');
    const groups = () => Array.from(content.querySelectorAll('.process-message-group'));
    const groupWith = (text) => groups().find(g => g.textContent.includes(text));
    const labels = (g) => Array.from(g.querySelectorAll('.process-label')).map(l => l.textContent);

    // --- A: a typed turn by Jordan, two rounds, a tool and a failed tool ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_a', from_user: 'jordan', from_user_display: 'Jordan' });
    __recv({ type: 'prompt_assembled', turn_id: 't_a' });
    __recv({ type: 'memories_injected', turn_id: 't_a' });
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_a' });
    __recv({ type: 'stream_chunk', text: 'x'.repeat(40), turn_id: 't_a' });
    __recv({ type: 'stream_complete', text: '', tokens_in: 100, tokens_out: 10, turn_id: 't_a' });
    __recv({ type: 'tool_invoked', tool_name: 'search_memories', detail: 'search_memories: garden', turn_id: 't_a' });
    __recv({ type: 'tool_error', detail: 'read_file: <img src=x onerror="window.__pwned=1">', turn_id: 't_a' });
    // Round 2 as the engine really sends it: a tool-loop continuation, not
    // a second stream.
    __recv({ type: 'continuation_start', turn_id: 't_a' });
    const aMidRound = groups()[0].querySelectorAll('.process-round').length;
    const aMidActive = Array.from(groups()[0].querySelectorAll('.is-active .process-label')).map(l => l.textContent);
    __recv({ type: 'continuation_complete', detail: '', cache_read: 800, cache_creation: 0, tokens_in: 200, tokens_out: 50, turn_id: 't_a' });
    __recv({ type: 'processing_complete', turn_id: 't_a' });
    const a = groups()[0];
    const errNode = a.querySelector('.process-node.is-error');
    out.a = {
      origin: a.getAttribute('data-origin'),
      who: a.querySelector('.pg-who').textContent,
      labels: labels(a),
      rounds: a.querySelectorAll('.process-round').length,
      errorLabel: errNode ? errNode.querySelector('.process-label').textContent : null,
      errorDetailInert: errNode ? (errNode.querySelector('img') === null && errNode.querySelector('.process-detail').textContent.includes('<img')) : false,
      pwned: !!window.__pwned,
      settledDetail: Array.from(a.querySelectorAll('.process-node')).pop().querySelector('.process-detail')?.textContent || '',
      cacheLine: Array.from(a.querySelectorAll('.process-detail')).map(d => d.textContent).find(t => t.includes('read 800')) || '',
      noActiveLeft: a.querySelectorAll('.is-active').length === 0,
      groupCount: groups().length,
      midRound: aMidRound,
      midActive: aMidActive,
    };

    // --- B: a voice turn lands while a typed turn is mid-stream ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_b', from_user: 'alex', from_user_display: 'Alex' });
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_b' });
    __recv({ type: 'voice_turn_started', turn_id: 'v_1', from_user: 'jordan', from_user_display: 'Jordan' });
    // typed turn keeps going -- its events must stay in its own group
    __recv({ type: 'tool_invoked', tool_name: 'list_files', detail: 'list_files: ~', turn_id: 't_b' });
    __recv({ type: 'voice_turn_complete', turn_id: 'v_1', model: 'm', message_id: 7, error: null });
    const b = groups().find(g => g !== a && g.querySelector('.pg-who').textContent === 'Alex');
    const v = groups().find(g => g.querySelector('.pg-who').textContent === 'Jordan' && g !== a);
    out.b = {
      groupCount: groups().length,
      typedLabels: labels(b),
      typedStillActive: b.querySelectorAll('.is-active').length === 1,
      voiceLabels: labels(v),
      voiceSettled: v.querySelectorAll('.is-active').length === 0,
      voiceOrigin: v.getAttribute('data-origin'),
    };
    __recv({ type: 'stream_complete', text: '', turn_id: 't_b' });
    __recv({ type: 'processing_complete', turn_id: 't_b' });
    out.b.typedSettled = b.querySelectorAll('.is-active').length === 0 && labels(b).includes('Settled');

    // --- C: a voice turn that produced no reply ---
    __recv({ type: 'voice_turn_started', turn_id: 'v_2', from_user: 'alex', from_user_display: 'Alex' });
    __recv({ type: 'voice_turn_complete', turn_id: 'v_2', model: null, message_id: null, error: 'LLM returned no text' });
    const c = groupWith('Voice reply failed');
    out.c = {
      found: !!c,
      isError: c ? c.querySelector('.process-node.is-error') !== null : false,
      detail: c ? c.querySelector('.is-error .process-detail').textContent : '',
      noActive: c ? c.querySelectorAll('.is-active').length === 0 : false,
    };

    // --- D: pulse -- opened by processing_started, filled by pulse_fired ---
    // The group is headed with the AI's configured name, which the server
    // sends in `state` (App.aiName); the static panel header takes it too.
    out.nameBefore = { accessor: App.aiName(), header: document.querySelector('.process-panel-header [data-ai-name]').textContent };
    __recv({ type: 'state', ai_name: 'Nova' });
    __recv({ type: 'state', pulse_globally_on: true });   // partial state: the name stays
    out.nameAfter = { accessor: App.aiName(), header: document.querySelector('.process-panel-header [data-ai-name]').textContent };
    const before = groups().length;
    __recv({ type: 'processing_started', source: 'pulse', turn_id: 't_p' });
    __recv({ type: 'pulse_fired', pulse_type: 'action', turn_id: 't_p' });
    __recv({ type: 'processing_complete', turn_id: 't_p' });
    const d = groupWith('Checking in');
    out.d = {
      opened: groups().length - before,
      origin: d.getAttribute('data-origin'),
      who: d.querySelector('.pg-who').textContent,
      detail: d.querySelector('.process-detail').textContent,
    };

    // --- E: telegram names its sender; an unanchored event joins the latest turn ---
    __recv({ type: 'processing_started', source: 'telegram', turn_id: 't_t' });
    __recv({ type: 'telegram_received', text: 'hi', from_user: 'alex', turn_id: 't_t' });
    __recv({ type: 'memory_extraction', detail: 'Deciding what matters...', turn_id: null });
    const e = groupWith('Sent a Telegram');
    out.e = {
      who: e.querySelector('.pg-who').textContent,
      origin: e.getAttribute('data-origin'),
      extractionJoined: labels(e).includes('Reflecting on what to remember'),
    };

    // --- F: delegation detail parse ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_f', from_user_display: 'Alex' });
    __recv({ type: 'stream_start', turn_id: 't_f' });
    __recv({ type: 'delegation_start', detail: '[reader] read the page (max 6 rounds)', turn_id: 't_f' });
    __recv({ type: 'delegation_tool', detail: 'navigate: https://example.org/a:b', turn_id: 't_f' });
    __recv({ type: 'delegation_tool', detail: 'no tool call — nudged (2)', turn_id: 't_f' });
    __recv({ type: 'delegation_complete', detail: '3 round(s), 1200ms', turn_id: 't_f' });
    const f = groupWith('Asking for help');
    const delegateNodes = Array.from(f.querySelectorAll('.process-node')).filter(n => n.textContent.includes('Delegate:'));
    out.f = {
      inRound: f.querySelector('.process-round').contains(delegateNodes[0]),
      first: { label: delegateNodes[0].querySelector('.process-label').textContent, detail: delegateNodes[0].querySelector('.process-detail')?.textContent },
      second: { label: delegateNodes[1].querySelector('.process-label').textContent, detail: delegateNodes[1].querySelector('.process-detail')?.textContent },
    };
    __recv({ type: 'processing_complete', turn_id: 't_f' });

    // --- K: a pulse's first call never sends stream_complete; the next
    // call starting closes it. A nudge round names itself. ---
    __recv({ type: 'processing_started', source: 'pulse', turn_id: 't_k' });
    __recv({ type: 'stream_start', turn_id: 't_k' });
    __recv({ type: 'tool_invoked', tool_name: 'list_watches', detail: 'list_watches', turn_id: 't_k' });
    __recv({ type: 'continuation_start', turn_id: 't_k' });
    const k = groupWith('Tool: list_watches');
    const kMid = { labels: labels(k), active: k.querySelectorAll('.is-active').length };
    __recv({ type: 'continuation_complete', detail: 'thought-buffer nudge', tokens_in: 900, tokens_out: 12, turn_id: 't_k' });
    __recv({ type: 'processing_complete', turn_id: 't_k' });
    out.k = {
      mid: kMid,
      labels: labels(k),
      rounds: k.querySelectorAll('.process-round').length,
      details: Array.from(k.querySelectorAll('.process-detail')).map(d => d.textContent),
    };

    // --- L: a background watch check gets its own group, and does not
    // become the turn that unanchored events fall into ---
    const beforeL = groups().length;
    __recv({ type: 'delegation_start', detail: 'watch [14] check (structured, max 1 rounds)', turn_id: 'bg_1', group_label: 'Watch W-14' });
    __recv({ type: 'memory_extraction', detail: 'late', turn_id: null });
    __recv({ type: 'delegation_complete', detail: '1 round(s), 4970ms', turn_id: 'bg_1', group_label: 'Watch W-14' });
    const l = groupWith('Background check started');
    out.l = {
      opened: groups().length - beforeL,
      origin: l ? l.getAttribute('data-origin') : null,
      who: l ? l.querySelector('.pg-who').textContent : null,
      labels: l ? labels(l) : [],
      pulseKeptClean: !labels(k).some(t => t.includes('Background')),
      extractionWentToTurn: labels(k).includes('Reflecting on what to remember'),
    };

    // --- G: joining mid-turn (panel loaded after processing_started) ---
    const beforeG = groups().length;
    __recv({ type: 'tool_invoked', tool_name: 'web_search', detail: 'web_search: moss', turn_id: 't_late' });
    __recv({ type: 'processing_complete', turn_id: 't_late' });
    out.g = { opened: groups().length - beforeG, has: !!groupWith('Tool: web_search') };

    // --- J: prompt injections (admin-only chip strip) ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_j', from_user_display: 'Alex' });
    __recv({ type: 'prompt_assembled', turn_id: 't_j' });
    __recv({ type: 'prompt_injections', turn_id: 't_j',
             all: ['core_memory', 'region_page', 'briefing:desk', '<b>x</b>'],
             fired: ['core_memory', 'briefing:desk'] });
    const j = groupWith('Injected 2 of 4');
    const jWrap = j ? j.querySelector('.process-injections') : null;
    const jChips = jWrap ? Array.from(jWrap.querySelectorAll('.inj-chip')) : [];
    const jHead = jWrap ? jWrap.querySelector('.inj-head') : null;
    if (jHead) jHead.click();
    const jCollapsed = jWrap ? jWrap.querySelector('.inj-chips').hidden : false;
    if (jHead) jHead.click();
    out.j = {
      found: !!jWrap,
      afterGathering: !!jWrap && jWrap.previousElementSibling
        && jWrap.previousElementSibling.textContent.includes('Gathering thoughts'),
      chips: jChips.map(c => [c.textContent, c.classList.contains('on')]),
      inert: !!jWrap && jWrap.querySelector('b') === null,
      collapsed: jCollapsed,
      reopened: jWrap ? !jWrap.querySelector('.inj-chips').hidden : false,
    };

    // --- H: bounded window ---
    for (let i = 0; i < 80; i++) {
      __recv({ type: 'processing_started', source: 'user', turn_id: 't_many_' + i, from_user_display: 'Alex' });
      __recv({ type: 'processing_complete', turn_id: 't_many_' + i });
    }
    out.h = {
      size: Process.size(),
      groups: groups().length,
      separators: content.querySelectorAll('.process-separator').length,
      oldestGone: !groups().includes(a),
      firstChildIsGroup: content.firstElementChild.classList.contains('process-message-group'),
    };

    // --- I: collapse toggle persists ---
    document.getElementById('process-panel-toggle').click();
    out.i = {
      collapsed: document.getElementById('process-panel').classList.contains('collapsed'),
      saved: localStorage.getItem('pattern-process-panel'),
      expandShown: !document.getElementById('process-panel-expand').classList.contains('hidden'),
    };
    document.getElementById('process-panel-expand').click();
    out.i.reexpanded = !document.getElementById('process-panel').classList.contains('collapsed');

    return out;
  });

  await browser.close();
  server.close();

  const checks = [
    ['A origin user', results.a.origin === 'user'],
    ['A named by speaker', results.a.who === 'Jordan'],
    ['A step order', JSON.stringify(results.a.labels) === JSON.stringify([
      'Sent a message', 'Gathering thoughts', 'Recalling past conversations',
      'Responded', 'Tool: search_memories', 'Tool failed', 'Responded', 'Settled'])],
    ['A two rounds', results.a.rounds === 2],
    ['A round 2 opens at continuation_start', results.a.midRound === 2
      && JSON.stringify(results.a.midActive) === JSON.stringify(['Thinking further...'])],
    ['A tool error marked', results.a.errorLabel === 'Tool failed'],
    ['A markup inert', results.a.errorDetailInert && !results.a.pwned],
    ['A settled counts rounds', results.a.settledDetail === '2 rounds'],
    ['A cache line', results.a.cacheLine.startsWith('read 800 / wrote 0 / uncached 200')],
    ['A no active left', results.a.noActiveLeft],
    ['A one group', results.a.groupCount === 1],
    ['B two more groups', results.b.groupCount === 3],
    ['B typed keeps its tool', JSON.stringify(results.b.typedLabels) === JSON.stringify(['Sent a message', 'Thinking...', 'Tool: list_files'])],
    ['B typed still active', results.b.typedStillActive],
    ['B voice group', JSON.stringify(results.b.voiceLabels) === JSON.stringify(['Spoke', 'Responded aloud'])],
    ['B voice settled', results.b.voiceSettled && results.b.voiceOrigin === 'user'],
    ['B typed settles later', results.b.typedSettled],
    ['C voice failure marked', results.c.found && results.c.isError && results.c.noActive],
    ['C voice failure detail', results.c.detail === 'LLM returned no text'],
    ['D pulse one group', results.d.opened === 1],
    ['AI name falls back before state', results.nameBefore.accessor === 'AI' && results.nameBefore.header === 'AI'],
    ['AI name from state', results.nameAfter.accessor === 'Nova' && results.nameAfter.header === 'Nova'],
    ['D pulse origin', results.d.origin === 'ai' && results.d.who === 'Nova'],
    ['D pulse kind', results.d.detail === 'action pulse'],
    ['E telegram sender', results.e.who === 'alex (Telegram)' && results.e.origin === 'user'],
    ['E unanchored joins latest', results.e.extractionJoined],
    ['F delegate in round', results.f.inRound],
    ['F delegate tool parse', results.f.first.label === 'Delegate: navigate' && results.f.first.detail === 'https://example.org/a:b'],
    ['F delegate sentence kept whole', results.f.second.label === 'Delegate: no tool call — nudged (2)' && results.f.second.detail === undefined],
    ['K continuation closes an unstreamed round', results.k.mid.active === 1
      && JSON.stringify(results.k.mid.labels) === JSON.stringify(['Responded', 'Tool: list_watches', 'Thinking further...'])],
    ['K two rounds settled', results.k.rounds === 2 && results.k.details.includes('2 rounds')],
    ['K nudge round named with counts', results.k.details.includes('thought-buffer nudge · 900 in / 12 out')],
    ['L background own group', results.l.opened === 1 && results.l.origin === 'system' && results.l.who === 'Watch W-14'],
    ['L background wording', JSON.stringify(results.l.labels) === JSON.stringify(['Background check started', 'Background check finished'])],
    ['L turn untouched', results.l.pulseKeptClean && results.l.extractionWentToTurn],
    ['G mid-turn join opens group', results.g.opened === 1 && results.g.has],
    ['J chips render', results.j.found && results.j.afterGathering],
    ['J green only where fired', JSON.stringify(results.j.chips) === JSON.stringify([
      ['core memory', true], ['region page', false], ['brief: desk', true], ['<b>x</b>', false]])],
    ['J markup inert', results.j.inert],
    ['J header toggles', results.j.collapsed && results.j.reopened],
    ['H bounded', results.h.size === 60 && results.h.groups === 60],
    ['H separators', results.h.separators === 59 && results.h.firstChildIsGroup],
    ['H oldest pruned', results.h.oldestGone],
    ['I collapse', results.i.collapsed && results.i.saved === 'collapsed' && results.i.expandShown],
    ['I expand', results.i.reexpanded],
    ['no page errors', errors.length === 0],
  ];
  let failed = 0;
  for (const [name, ok] of checks) {
    console.log((ok ? 'PASS ' : 'FAIL ') + name);
    if (!ok) failed++;
  }
  if (failed) {
    console.log(JSON.stringify(results, null, 2));
    if (errors.length) console.log('page errors:', errors);
    process.exit(1);
  }
  console.log(`process panel: ${checks.length} checks passed`);
})();
