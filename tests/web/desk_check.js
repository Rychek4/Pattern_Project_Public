// The Desk E2E: the canvas pane's third tab (js/desk.js, the tab strip in
// canvas.js). Same fake-WebSocket harness as the other suites, plus a fetch stub for /api/desk/* that plays the
// server: it records each call, applies the write to an in-memory desk,
// and answers with a desk_state (which the socket then echoes, as the real
// server does).
//
// Covers: a desk_state alone waits behind the header button, unbadged, and
// opens on the Desk tab; the tray paste → POST → scrap rendered, with the
// textarea cleared and never re-rendered; cards with kind, name, Now/Next
// lines, author marks (the AI under its configured name, in its color),
// link chips (http(s) only,
// opening in a new tab), a collapsed scrap pile; inline edit (click, type,
// Enter → PUT; Escape reverts); a snapshot arriving mid-edit holds the
// edited card and refreshes the rest; pasted markup stays text; a refused
// write shows its message; the Desk never opens the pane; a document still
// takes the Document tab, the tabs switch freely, and a later shelf_state
// does not yank the user off the Desk; mobile opens the overlay with the
// tray first; a viewer never sent a desk_state has no Desk tab.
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

const initStub = () => {
  window.marked = { setOptions: () => {}, parse: (t) => '<div class="md">' + t.replace(/</g,'&lt;') + '</div>' };
  window.hljs = { getLanguage: () => null, highlight: () => ({value:''}), highlightAuto: () => ({value:''}), highlightElement: () => {} };
  window.WebSocket = class {
    constructor() { window.__ws = this; setTimeout(() => this.onopen && this.onopen(), 0); }
    send() {} close() {}
  };
  window.__recv = (obj) => window.__ws.onmessage({ data: JSON.stringify(obj) });

  // A tiny in-memory desk server behind fetch.
  window.__calls = [];
  window.__desk = { owner: 'alex', tray: [], quick_links: [], threads: [] };
  window.__nextId = 100;
  window.__refuseNext = null;   // a message to answer the next write with (400)
  const state = () => ({ type: 'desk_state', ...JSON.parse(JSON.stringify(window.__desk)) });
  const realFetch = window.fetch.bind(window);
  window.fetch = async (url, opts) => {
    const u = String(url);
    if (!u.startsWith('/api/desk')) return realFetch(url, opts);
    const method = (opts && opts.method) || 'GET';
    let body = {};
    if (opts && opts.body instanceof FormData) {
      const f = opts.body.get('file');
      body = { file: f ? { name: f.name, size: f.size } : null, thread_id: opts.body.get('thread_id') };
    } else if (opts && opts.body) {
      body = JSON.parse(opts.body);
    }
    window.__calls.push({ method, url: u, body });
    if (window.__refuseNext) {
      const msg = window.__refuseNext; window.__refuseNext = null;
      return { ok: false, status: 400, json: async () => ({ error: msg }) };
    }
    const d = window.__desk;
    let m;
    if (method === 'POST' && u === '/api/desk/tray') {
      d.tray.push({ id: window.__nextId++, thread_id: null, text: body.text.trim(), source: 'paste',
                    meta: null, created_at: new Date().toISOString(), age: 'just now', filed_by: null });
    } else if (method === 'POST' && u === '/api/desk/threads') {
      d.threads.push({ id: window.__nextId++, name: body.name, kind: body.kind || 'other',
                       state: { text: '', author: null, at: null, age: null },
                       next: { text: '', author: null, at: null, age: null },
                       links: [], scraps: [], scrap_count: 0, last_activity_at: new Date().toISOString(),
                       age: 'just now', stale: false, archived: false });
    } else if (method === 'PUT' && (m = /^\/api\/desk\/threads\/(\d+)$/.exec(u))) {
      const t = d.threads.find(t => t.id === Number(m[1]));
      if (body.state !== undefined) t.state = { text: body.state, author: 'alex', at: new Date().toISOString(), age: 'just now' };
      if (body.next !== undefined) t.next = { text: body.next, author: 'alex', at: new Date().toISOString(), age: 'just now' };
      if (body.name !== undefined) t.name = body.name;
    } else if (method === 'POST' && (m = /^\/api\/desk\/scraps\/(\d+)\/file$/.exec(u))) {
      const id = Number(m[1]);
      let scrap = d.tray.find(s => s.id === id);
      if (scrap) d.tray = d.tray.filter(s => s !== scrap);
      d.threads.forEach(t => { const i = t.scraps.findIndex(s => s.id === id); if (i >= 0) { scrap = t.scraps.splice(i, 1)[0]; t.scrap_count--; } });
      if (body.thread_id === null) { scrap.thread_id = null; scrap.filed_by = null; d.tray.push(scrap); }
      else { const t = d.threads.find(t => t.id === body.thread_id); scrap.thread_id = t.id; scrap.filed_by = 'alex'; t.scraps.unshift(scrap); t.scrap_count++; }
    } else if (method === 'POST' && u === '/api/desk/links') {
      const link = { id: window.__nextId++, thread_id: body.thread_id, url: body.url, label: body.label || body.url, kind: 'url', status: null };
      if (body.thread_id == null) d.quick_links.push(link);
      else d.threads.find(t => t.id === body.thread_id).links.push(link);
    } else if (method === 'DELETE' && (m = /^\/api\/desk\/links\/(\d+)$/.exec(u))) {
      const id = Number(m[1]);
      d.quick_links = d.quick_links.filter(l => l.id !== id);
      d.threads.forEach(t => { t.links = t.links.filter(l => l.id !== id); });
    } else if (method === 'DELETE' && (m = /^\/api\/desk\/scraps\/(\d+)$/.exec(u))) {
      const id = Number(m[1]);
      d.tray = d.tray.filter(s => s.id !== id);
      d.threads.forEach(t => { const n = t.scraps.length; t.scraps = t.scraps.filter(s => s.id !== id); t.scrap_count -= n - t.scraps.length; });
    } else if (method === 'POST' && (m = /^\/api\/desk\/threads\/(\d+)\/archive$/.exec(u))) {
      const id = Number(m[1]);
      d.archived = d.archived || [];
      if (body.archived === false) {
        const t = d.archived.find(t => t.id === id);
        d.archived = d.archived.filter(t => t.id !== id);
        if (t) { t.archived = false; d.threads.push(t); }
      } else {
        const t = d.threads.find(t => t.id === id);
        d.threads = d.threads.filter(t => t.id !== id);
        if (t) { t.archived = true; d.archived.push(t); }
      }
    } else if (method === 'POST' && u === '/api/desk/files') {
      const scrap = { id: window.__nextId++, thread_id: null, text: `File: ${body.file.name} (${body.file.size} B)`,
                      source: 'file', meta: { file: 'desk/' + body.file.name, name: body.file.name, size: body.file.size },
                      created_at: new Date().toISOString(), age: 'just now', filed_by: null };
      if (body.thread_id == null || body.thread_id === '') { d.tray.push(scrap); }
      else { const t = d.threads.find(t => t.id === Number(body.thread_id)); scrap.thread_id = t.id; scrap.filed_by = 'alex'; t.scraps.unshift(scrap); t.scrap_count++; }
    } else if (method === 'POST' && (m = /^\/api\/desk\/items\/(scrap|link)\/(\d+)\/archive$/.exec(u))) {
      const id = Number(m[2]);
      d.threads.forEach(t => {
        const item = (t.archived_items || []).find(i => i.id === id);
        // Back on the card, as far as the fold can tell: out of the put-away list.
        if (item && body.archived === false) t.archived_items = t.archived_items.filter(i => i !== item);
      });
    } else if (method === 'PUT' && u === '/api/desk/threads/order') {
      const byId = Object.fromEntries(d.threads.map(t => [t.id, t]));
      d.threads = body.ids.map(id => byId[id]).filter(Boolean);
    }
    const s = state();
    // The real server pushes the same state over the socket too.
    setTimeout(() => window.__recv(s), 0);
    return { ok: true, status: 200, json: async () => s };
  };
};

const DESK = {
  type: 'desk_state', owner: 'alex',
  tray: [
    { id: 1, thread_id: null, text: 'pasted <b>markup</b>\nsecond line', source: 'paste', meta: null,
      created_at: '2026-10-27T09:00:00-04:00', age: '2 hours ago', filed_by: null },
  ],
  quick_links: [
    { id: 50, thread_id: null, url: 'https://docs.google.com/document/d/x', label: 'Google Doc', kind: 'gdoc', status: null },
    { id: 60, thread_id: null, url: 'https://github.com/example/Pattern_Project/pull/530', label: 'Pattern_Project #530', kind: 'github_pr',
      status: { state: 'merged', checks: 'none', title: 'Old work', reason: null }, done: true },
  ],
  threads: [
    { id: 10, name: 'Pattern', kind: 'code',
      state: { text: 'Desk Part 1 in progress', author: 'alex', at: '2026-10-27T09:00:00-04:00', age: '2 hours ago' },
      next: { text: 'Part 2: the clerk', author: 'ai', at: '2026-10-27T10:00:00-04:00', age: '1 hour ago' },
      links: [
        { id: 51, thread_id: 10, url: 'https://github.com/example/Pattern_Project/pull/552', label: 'Pattern_Project #552', kind: 'github_pr',
          status: { state: 'open', checks: 'green', title: 'Add the Desk', reason: null, fetched_at: '2026-10-27T10:50:00-04:00' } },
        { id: 52, thread_id: 10, url: 'javascript:alert(1)', label: 'bad', kind: 'url', status: null },
        { id: 57, thread_id: 10, url: 'https://github.com/example/Pattern_Project/pull/540', label: 'Pattern_Project #540', kind: 'github_pr',
          status: { state: 'unavailable', checks: null, title: null, reason: 'token', fetched_at: '2026-10-27T10:50:00-04:00' } },
        { id: 58, thread_id: 10, url: 'https://claude.ai/code/session_01XYZ', label: 'Claude Code session', kind: 'session',
          status: { state: 'reported', title: 'Done', age: '20 minutes ago', reported_at: '2026-10-27T10:40:00-04:00' } },
        { id: 59, thread_id: 10, url: 'https://github.com/example/Pattern_Project/pull/551', label: 'Pattern_Project #551', kind: 'github_pr',
          status: { state: 'merged', checks: 'green', title: 'Shipped work', reason: null }, done: true },
      ],
      archived_items: [
        { type: 'scrap', id: 9, label: 'an <b>old</b> note', kind: 'paste', archived: true },
      ],
      scraps: [
        { id: 2, thread_id: 10, text: 'a filed scrap', source: 'paste', meta: null,
          created_at: '2026-10-26T09:00:00-04:00', age: 'yesterday', filed_by: 'ai' },
        { id: 5, thread_id: 10, text: 'File: notes.md (1.2 KB)', source: 'file',
          meta: { file: 'desk/notes.md', name: 'notes <b>x</b>.md', size: 1234 },
          created_at: '2026-10-26T10:00:00-04:00', age: 'yesterday', filed_by: 'alex' },
        { id: 6, thread_id: 10, text: 'Done: tests <b>green</b>, pushed.\n\n**What changed.** The `desk.py` module grew a *clerk*.',
          source: 'report', meta: { source: 'claude code', title: 'Done: tests <b>green</b>, pushed.', turns: 3,
          url: 'https://claude.ai/code/session_01XYZ', branch: 'claude/feature-x', session_id: 'session_01XYZ' },
          created_at: '2026-10-27T10:40:00-04:00', age: '20 minutes ago', filed_by: 'report' },
      ],
      scrap_count: 3, last_activity_at: '2026-10-27T10:00:00-04:00', age: '1 hour ago', stale: false, archived: false,
      latest_report: { source: 'claude code', title: 'Done: tests <b>green</b>, pushed.', url: 'https://claude.ai/code/session_01XYZ',
                       repo: 'example/Pattern_Project', branch: 'claude/feature-x', session_id: 'session_01XYZ', turns: 3,
                       scrap_id: 6, age: '20 minutes ago', created_at: '2026-10-27T10:40:00-04:00' } },
    { id: 11, name: 'The Lighthouse Book', kind: 'book',
      state: { text: '', author: null, at: null, age: null },
      next: { text: '', author: null, at: null, age: null },
      links: [], scraps: [], scrap_count: 0,
      last_activity_at: '2026-10-07T09:00:00-04:00', age: '20 days ago', stale: true, archived: false },
    { id: 12, name: 'Story_narrator', kind: 'code',
      state: { text: 'Previously: the bard interrupts mid-sentence; the fix is to hold the last clause.', author: 'ai', at: '2026-10-20T09:00:00-04:00', age: '7 days ago' },
      next: { text: 'Hold the last clause until the player stops', author: 'alex', at: '2026-10-10T09:00:00-04:00', age: '17 days ago' },
      links: [], scraps: [], scrap_count: 0,
      last_activity_at: '2026-10-10T09:00:00-04:00', age: '17 days ago', stale: true, archived: false },
  ],
  archived: [
    { id: 13, name: 'Old Idea', kind: 'other',
      state: { text: 'shelved', author: 'alex', at: '2026-09-01T09:00:00-04:00', age: '56 days ago' },
      next: { text: '', author: null, at: null, age: null },
      links: [], scraps: [], scrap_count: 0,
      last_activity_at: '2026-09-01T09:00:00-04:00', age: '56 days ago', stale: true, archived: true },
  ],
  rounds_at: '2026-10-27T08:00:00-04:00', rounds_age: '3 hours ago',
};

const SHELF = { type: 'shelf_state', items: [
  { kind: 'project', id: 3, title: 'Garage Workshop', detail: '', status: 'paused',
    state: 'Paused 16 days ago', stale: true, stamp: '2026-07-14T09:00:00-04:00' } ] };

const DOC = { type: 'tool_display', turn_id: 't_live', payload: {
  view: 'document', version: 1, surface: 'canvas',
  data: { title: 'Garden Plan', content: '# The plan\n\nBeds, soil, water.' } } };

(async () => {
  await new Promise(r => server.listen(8938, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const errors = [];

  // ---------------- Desktop ----------------
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8938/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const d = await page.evaluate(async ({ DESK, SHELF, DOC }) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    const deskTab = document.getElementById('canvas-tab-desk');
    const shelfTab = document.getElementById('canvas-tab-shelf');
    const docTab = document.getElementById('canvas-tab-document');
    const desk = document.getElementById('canvas-desk');
    const shelf = document.getElementById('canvas-shelf');
    const content = document.getElementById('canvas-content');
    const title = document.getElementById('canvas-title');
    const visible = el => getComputedStyle(el).display !== 'none';

    // The server names the AI in `state`, first thing on connect; the desk
    // shows that name wherever a line or scrap carries the author key 'ai'.
    __recv({ type: 'state', ai_name: 'Nova' });
    __recv({ type: 'history', messages: [] });
    // Seed the fake server with the same desk the socket delivers, so the
    // first write answers from the same starting point.
    const seed = JSON.parse(JSON.stringify(DESK)); delete seed.type;
    window.__desk = seed;
    // The shelf arrives first on connect, then the desk: the desk wins.
    __recv(SHELF);
    __recv(DESK);
    await sleep(50);
    out.arrival = {
      paneStaysPutAway: panel.classList.contains('hidden'),
      buttonVisible: !btn.classList.contains('hidden'),
      unbadged: !btn.classList.contains('has-new'),
      deskTabShown: visible(deskTab),
      shelfTabShown: visible(shelfTab),
      docTabInert: docTab.getAttribute('aria-disabled') === 'true',
    };

    btn.click();
    await sleep(30);
    const cards = Array.from(desk.querySelectorAll('.desk-card'));
    const pattern = cards[0];
    const lines = f => pattern.querySelector(`.desk-line[data-field="${f}"]`);
    out.opened = {
      open: !panel.classList.contains('hidden') && !panel.classList.contains('collapsed'),
      title: title.textContent,
      deskShown: visible(desk) && !visible(shelf) && !visible(content),
      deskTabActive: deskTab.classList.contains('active'),
      downloadHidden: !visible(document.getElementById('canvas-download')),
      trayFirst: desk.firstElementChild.classList.contains('desk-tray'),
      noFlowSwitch: !document.getElementById('desk-modebar') && !desk.querySelector('.desk-mode-btn, .desk-ledger, .desk-lane'),
      trayCount: document.getElementById('desk-tray-count').textContent,
      trayScrapText: desk.querySelector('#desk-tray-list .desk-scrap-text').textContent,
      trayMarkupInert: desk.querySelector('#desk-tray-list b') === null,
      quickLink: document.querySelector('#desk-quick-links .desk-link-label').textContent,
      quickDone: (() => {
        const q = document.getElementById('desk-quick-links');
        const toggle = document.getElementById('desk-quick-done-toggle');
        const before = { labels: Array.from(q.querySelectorAll('.desk-link-label')).map(e => e.textContent), toggle: toggle.textContent };
        toggle.click();
        const after = { labels: Array.from(q.querySelectorAll('.desk-link-label')).map(e => e.textContent),
                        toggle: document.getElementById('desk-quick-done-toggle').textContent };
        document.getElementById('desk-quick-done-toggle').click();
        return { before, after };
      })(),
      done: (() => {
        const fold = pattern.querySelector('details.desk-done');
        const r = {
          summary: fold.querySelector('.desk-done-summary').textContent,
          closedAtRest: !fold.open,
          railLabels: Array.from(pattern.querySelectorAll('.desk-rail .desk-link-label')).map(e => e.textContent),
          foldLabels: Array.from(fold.querySelectorAll('.desk-link-label')).map(e => e.textContent),
          putAwayInert: fold.querySelector('.desk-putaway b') === null,
          onlyOnPattern: desk.querySelectorAll('details.desk-done').length === 1,
        };
        return r;
      })(),
      cardKinds: cards.map(c => c.dataset.kind),
      cardNames: cards.map(c => c.querySelector('.desk-name').textContent),
      staleFlags: cards.map(c => c.classList.contains('stale')),
      rounds: document.getElementById('desk-rounds').textContent,
      hint: desk.querySelector('.desk-tray-hint').textContent,
      chips: Array.from(pattern.querySelectorAll('.desk-rail .desk-link')).map(c => [c.dataset.state || null,
        (c.querySelector('.desk-link-state') || {}).textContent || null,
        (c.querySelector('.desk-link-checks') || { dataset: {} }).dataset.checks || null]),
      recap: {
        onQuietWithText: cards[2].classList.contains('has-recap')
          && cards[2].firstElementChild.classList.contains('desk-line-recap')
          && cards[2].querySelector('.desk-line-recap .desk-line-label').textContent === 'Previously'
          && cards[2].querySelector('.desk-line-recap .desk-line-text').textContent.startsWith('Previously: the bard')
          && cards[2].querySelector('.desk-line-recap .desk-by').classList.contains('desk-by-ai'),
        noDuplicateNow: cards[2].querySelectorAll('.desk-line[data-field="state"]').length === 1,
        notOnQuietEmpty: !cards[1].classList.contains('has-recap'),
        notOnFresh: !cards[0].classList.contains('has-recap'),
      },
      order: {
        firstUpInert: cards[0].querySelector('.desk-order-up').disabled && !cards[0].querySelector('.desk-order-down').disabled,
        lastDownInert: cards[2].querySelector('.desk-order-down').disabled,
      },
      archived: {
        toggle: document.getElementById('desk-archived-toggle').textContent,
        hiddenByDefault: document.getElementById('desk-archived-list') === null,
      },
      nowText: lines('state').querySelector('.desk-line-text').textContent,
      nowBy: lines('state').querySelector('.desk-by').textContent,
      nextBy: lines('next').querySelector('.desk-by').textContent,
      nextByAi: lines('next').querySelector('.desk-by').classList.contains('desk-by-ai'),
      nextByColor: getComputedStyle(lines('next').querySelector('.desk-by')).color
        !== getComputedStyle(lines('state').querySelector('.desk-by')).color,
      placeholderOnEmpty: cards[1].querySelector('.desk-line[data-field="state"] .desk-placeholder') !== null,
      linkLabels: Array.from(pattern.querySelectorAll('.desk-rail .desk-link-label')).map(e => e.textContent),
      linkHrefs: Array.from(pattern.querySelectorAll('.desk-rail .desk-link-a')).map(a => a.getAttribute('href')),
      linkTargets: Array.from(pattern.querySelectorAll('.desk-rail .desk-link-a[href]')).map(a => a.target + '|' + a.rel),
      strip: (() => {
        const strip = pattern.querySelector('.desk-strip');
        const view = strip.querySelector('.desk-strip-view');
        const body = strip.querySelector('.desk-strip-body');
        const hiddenAtRest = body.classList.contains('hidden');
        view.click();
        const shownAfterClick = !body.classList.contains('hidden') && view.textContent === 'Hide report ▴';
        return {
          source: strip.querySelector('.desk-strip-source').textContent,
          branch: strip.querySelector('.desk-strip-branch').textContent,
          title: strip.querySelector('.desk-strip-title').textContent,
          titleIsNotALink: strip.querySelector('a.desk-strip-title') === null,
          openHref: strip.querySelector('a.desk-strip-open').getAttribute('href'),
          turns: strip.querySelector('.desk-chip').textContent,
          titleInert: strip.querySelector('.desk-strip-title b') === null,
          hiddenAtRest, shownAfterClick,
          bold: body.querySelector('strong') && body.querySelector('strong').textContent,
          code: body.querySelector('code') && body.querySelector('code').textContent,
          em: body.querySelector('em') && body.querySelector('em').textContent,
          noRawStars: !body.textContent.includes('**'),
          bodyInert: body.querySelector('b') === null,
          noneOnBook: cards[1].querySelector('.desk-strip') === null,
        };
      })(),
      files: {
        chip: (() => { const c = pattern.querySelector('.desk-link-file'); return c && [c.querySelector('.desk-link-kind').textContent,
                        c.querySelector('.desk-link-label').textContent, c.querySelector('a').getAttribute('href'), c.querySelector('b') === null]; })(),
        noRowInPile: pattern.querySelector('.desk-pile .desk-scrap[data-source="file"]') === null,
        tooltip: pattern.querySelector('.desk-link-file .desk-link-a').title,
        sheet: (() => { const c = pattern.querySelector('.desk-link-file'); const sheet = c.querySelector('.desk-file-sheet');
                        const hidden = sheet.classList.contains('hidden'); c.querySelector('.desk-file-more').click();
                        return [hidden, !sheet.classList.contains('hidden'), sheet.querySelector('.desk-file-facts').textContent,
                                sheet.querySelector('.desk-move') !== null, sheet.querySelector('.desk-x').textContent]; })(),
        pickers: document.querySelectorAll('.desk-file-btn').length,   // tray + 3 cards
        inputsAccept: Array.from(document.querySelectorAll('.desk-file-input')).every(i => i.accept === '.txt,.md,.json,.csv' && i.hidden),
      },
      controls: (() => {
        const scrap = pattern.querySelector('.desk-pile .desk-scrap[data-source="paste"]');
        const ctl = scrap.querySelector('.desk-scrap-ctl');
        const atRest = getComputedStyle(ctl).visibility === 'hidden';
        scrap.querySelector('.desk-scrap-text').click();
        const afterTap = scrap.classList.contains('active') && getComputedStyle(ctl).visibility === 'visible';
        scrap.querySelector('.desk-scrap-text').click();
        const afterSecondTap = !scrap.classList.contains('active');
        return { atRest, afterTap, afterSecondTap, hasMove: ctl.querySelector('.desk-move') !== null };
      })(),
      tray: (() => {
        const ta = document.getElementById('desk-tray-input');
        const rowsAtRest = ta.rows;
        ta.focus();
        const rowsFocused = ta.rows;
        ta.blur();
        return { rowsAtRest, rowsFocused, rowsAfterBlurEmpty: ta.rows,
                 kbd: document.querySelector('.desk-tray-field .desk-kbd').textContent,
                 quickInHead: document.querySelector('.desk-tray-head #desk-quick-links') !== null,
                 noLinksTitle: !Array.from(desk.querySelectorAll('.desk-section-title')).some(e => e.textContent === 'Links'),
                 dot: document.querySelector('#desk-rounds .desk-dot.on') !== null };
      })(),
      promote: (() => {
        const line = cards[2].querySelector('.desk-line[data-field="next"]');
        return { button: line.querySelector('.desk-promote') !== null,
                 noneOnEmptyNext: cards[1].querySelector('.desk-line[data-field="next"] .desk-promote') === null };
      })(),
      pileClosed: !pattern.querySelector('.desk-pile').open,
      pileSummary: pattern.querySelector('.desk-pile-summary').textContent,
      filedBy: pattern.querySelector('.desk-pile .desk-by').textContent,
    };

    // Open the fold, restore the put-away scrap: one POST, the item leaves
    // the fold, and the fold is still open after the snapshot re-renders.
    {
      const fold = desk.querySelector('.desk-card[data-id="10"] details.desk-done');
      fold.open = true;
      await sleep(10);
      fold.querySelector('.desk-restore-item').click();
      await sleep(40);
      const after = desk.querySelector('.desk-card[data-id="10"] details.desk-done');
      out.restore = {
        call: window.__calls.some(c => c.method === 'POST' && c.url === '/api/desk/items/scrap/9/archive'
                                       && c.body.archived === false),
        gone: after.querySelector('.desk-putaway') === null
              && after.querySelector('.desk-done-summary').textContent === '1 done',
        foldSurvives: after.open,
      };
      after.open = false;
      await sleep(10);
    }

    // Promote: Next becomes Now (PUT both), under the owner's name.
    cards[2].querySelector('.desk-line[data-field="next"] .desk-promote').click();
    await sleep(40);
    out.promoted = {
      put: window.__calls.filter(c => c.url === '/api/desk/threads/12').map(c => c.body),
      now: desk.querySelector('.desk-card[data-id="12"] .desk-line[data-field="state"] .desk-line-text').textContent,
      nextCleared: desk.querySelector('.desk-card[data-id="12"] .desk-line[data-field="next"] .desk-placeholder') !== null,
    };

    // Paste into the tray: POST, scrap appears, textarea cleared and the
    // same textarea node survives the re-render.
    const ta = document.getElementById('desk-tray-input');
    ta.value = 'a new <i>scrap</i>';
    document.getElementById('desk-tray-add').click();
    await sleep(40);
    out.paste = {
      posted: window.__calls.filter(c => c.url === '/api/desk/tray').map(c => c.body.text),
      cleared: ta.value === '',
      sameNode: document.getElementById('desk-tray-input') === ta,
      trayTexts: Array.from(desk.querySelectorAll('#desk-tray-list .desk-scrap-text')).map(e => e.textContent),
      count: document.getElementById('desk-tray-count').textContent,
      inert: desk.querySelector('#desk-tray-list i') === null,
    };

    // Inline edit of the Now line: click, type, Enter → PUT. The paste
    // re-rendered the cards, so take the live card, not the one from before.
    const live = desk.querySelector('.desk-card[data-id="10"]');
    const nowText = () => live.querySelector('.desk-line[data-field="state"] .desk-line-text');
    nowText().click();
    await sleep(10);
    const input = live.querySelector('.desk-line[data-field="state"] input');
    out.edit = { inputShown: input !== null && document.activeElement === input, value: input && input.value };
    input.value = 'Part 1 nearly done';
    // A snapshot arrives mid-edit: the edited card holds, the rest refreshes.
    // (Nova renamed a thread and filed the tray, say.) The fake server
    // learns the same so later writes answer consistently.
    window.__desk.threads[1].name = 'The Lighthouse Book (renamed)';
    window.__desk.tray = [];
    const mid = { type: 'desk_state', ...JSON.parse(JSON.stringify(window.__desk)) };
    __recv(mid);
    await sleep(20);
    out.midEdit = {
      inputStillThere: live.querySelector('.desk-line[data-field="state"] input') === input,
      inputValueKept: input.value === 'Part 1 nearly done',
      sameCardNode: desk.querySelector('.desk-card[data-id="10"]') === live,
      otherCardRefreshed: desk.querySelector('.desk-card[data-id="11"] .desk-name').textContent === 'The Lighthouse Book (renamed)',
      trayRefreshed: desk.querySelectorAll('#desk-tray-list .desk-scrap').length === 0,
    };
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await sleep(40);
    out.saved = {
      put: window.__calls.filter(c => c.method === 'PUT' && c.url === '/api/desk/threads/10').map(c => c.url + ' ' + JSON.stringify(c.body)),
      nowText: desk.querySelector('.desk-card[data-id="10"] .desk-line[data-field="state"] .desk-line-text').textContent,
      heldCardCaughtUp: desk.querySelector('.desk-card[data-id="11"] .desk-name').textContent === 'The Lighthouse Book (renamed)',
      noInputLeft: desk.querySelector('.desk-line input') === null,
    };

    // Escape reverts without a call.
    const callsBefore = window.__calls.length;
    const nextText = () => desk.querySelector('.desk-card[data-id="10"] .desk-line[data-field="next"] .desk-line-text');
    nextText().click();
    await sleep(10);
    const input2 = desk.querySelector('.desk-line[data-field="next"] input');
    input2.value = 'thrown away';
    input2.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await sleep(20);
    out.escape = {
      noCall: window.__calls.length === callsBefore,
      reverted: nextText().textContent === 'Part 2: the clerk',
    };

    // A refused write shows its message.
    window.__refuseNext = "That's too long for a scrap (20000 characters at most).";
    ta.value = 'x';
    document.getElementById('desk-tray-add').click();
    await sleep(40);
    out.refused = {
      note: document.getElementById('desk-note').textContent,
      noteShown: visible(document.getElementById('desk-note')),
      textKept: ta.value === 'x',
    };

    // New thread form.
    const name = document.getElementById('desk-new-name');
    name.value = 'Story_narrator';
    document.getElementById('desk-new-kind').value = 'code';
    document.getElementById('desk-new-add').click();
    await sleep(40);
    out.newThread = {
      posted: window.__calls.filter(c => c.url === '/api/desk/threads').map(c => c.body),
      names: Array.from(desk.querySelectorAll('#desk-threads > .desk-card .desk-name')).map(e => e.textContent),
    };

    // Drop a file on the tray: multipart POST, a file row appears in the tray.
    const mkFile = (name, text) => new File([text], name, { type: 'text/plain' });
    const dropOn = (el, file) => {
      const dt = new DataTransfer(); dt.items.add(file);
      el.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
      const over = el.classList.contains('desk-drop-over');
      el.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
      return over;
    };
    const trayBox = desk.querySelector('.desk-tray');
    const highlighted = dropOn(trayBox, mkFile('dropped.txt', 'hello'));
    await sleep(60);
    out.dropTray = {
      highlighted,
      cleared: !trayBox.classList.contains('desk-drop-over'),
      call: window.__calls.filter(c => c.url === '/api/desk/files').map(c => c.body),
      row: Array.from(desk.querySelectorAll('#desk-tray-list .desk-file-link')).map(a => a.textContent),
    };
    // Drop on a card: goes to that thread; the chip appears on its rail.
    dropOn(desk.querySelector('.desk-card[data-id="10"]'), mkFile('spec.md', '# spec'));
    await sleep(60);
    out.dropCard = {
      call: window.__calls.filter(c => c.url === '/api/desk/files').map(c => c.body).slice(-1),
      chips: Array.from(desk.querySelectorAll('.desk-card[data-id="10"] .desk-link-file .desk-link-label')).map(e => e.textContent),
      pile: desk.querySelector('.desk-card[data-id="10"] .desk-pile-summary').textContent,
    };
    // The picker: a chosen file goes up the same way.
    const picker = desk.querySelector('.desk-card[data-id="11"] .desk-file-input');
    const dt2 = new DataTransfer(); dt2.items.add(mkFile('idea.json', '{}'));
    picker.files = dt2.files;
    picker.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(60);
    out.picked = {
      call: window.__calls.filter(c => c.url === '/api/desk/files').map(c => c.body).slice(-1),
      chip: Array.from(desk.querySelectorAll('.desk-card[data-id="11"] .desk-link-file .desk-link-label')).map(e => e.textContent),
    };

    // The scrap × is two-step: first click asks, a click elsewhere resets,
    // a second click deletes. A file scrap asks about the file.
    const trayFile = desk.querySelector('#desk-tray-list .desk-scrap[data-source="file"]');
    const fx = trayFile.querySelector('.desk-x');
    const deletesBefore = window.__calls.filter(c => c.method === 'DELETE').length;
    fx.click();
    await sleep(10);
    out.confirm = { asks: fx.textContent === 'Delete file?' && fx.classList.contains('armed') };
    document.body.click();
    await sleep(10);
    out.confirm.resetByOutsideClick = fx.textContent === '×' && !fx.classList.contains('armed');
    out.confirm.noDeleteYet = window.__calls.filter(c => c.method === 'DELETE').length === deletesBefore;
    fx.click(); await sleep(10); fx.click();
    await sleep(40);
    out.confirm.deleted = window.__calls.filter(c => c.method === 'DELETE').map(c => c.url).slice(-1);
    out.confirm.rowGone = desk.querySelector('#desk-tray-list .desk-scrap[data-source="file"]') === null;
    const px = desk.querySelector('.desk-card[data-id="10"] .desk-scrap[data-source="paste"] .desk-x');
    px.click(); await sleep(10);
    out.confirm.pasteAsks = px.textContent === 'Delete?';
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await sleep(10);
    out.confirm.resetByEscape = px.textContent === '×';

    // Reorder: the second card's up button swaps it with the first (PUT order).
    desk.querySelectorAll('#desk-threads > .desk-card')[1].querySelector('.desk-order-up').click();
    await sleep(40);
    out.reorder = {
      put: window.__calls.filter(c => c.url === '/api/desk/threads/order').map(c => c.body.ids),
      names: Array.from(desk.querySelectorAll('#desk-threads > .desk-card .desk-name')).map(e => e.textContent),
    };

    // Put away and restore.
    document.getElementById('desk-archived-toggle').click();
    await sleep(10);
    const putAway = desk.querySelector('#desk-archived-list .desk-card');
    out.archived = {
      listShown: putAway !== null && putAway.dataset.id === '13' && putAway.classList.contains('archived'),
      noOrderButtons: putAway.querySelector('.desk-order') === null,
      toggleText: document.getElementById('desk-archived-toggle').textContent,
    };
    putAway.querySelector('.desk-restore').click();
    await sleep(40);
    out.archived.restored = window.__calls.filter(c => /\/13\/archive$/.test(c.url)).map(c => c.body);
    out.archived.backOnDesk = Array.from(desk.querySelectorAll('#desk-threads > .desk-card .desk-name')).map(e => e.textContent).includes('Old Idea');
    out.archived.sectionGone = document.getElementById('desk-archived-toggle') === null;

    // File a tray scrap under a thread via the select.
    ta.value = 'to be filed';
    document.getElementById('desk-tray-add').click();
    await sleep(40);
    const sel = desk.querySelector('#desk-tray-list .desk-scrap[data-source="paste"] .desk-file-select');
    sel.value = '10';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(40);
    out.filed = {
      call: window.__calls.filter(c => /\/file$/.test(c.url)).map(c => c.body),
      trayLeft: Array.from(desk.querySelectorAll('#desk-tray-list .desk-scrap')).map(n => n.dataset.source),
      pileSummary: desk.querySelector('.desk-card[data-id="10"] .desk-pile-summary').textContent,
    };

    // A document takes the Document tab; tabs switch freely; a later
    // shelf_state does not yank the user back off the Desk.
    __recv(DOC);
    await sleep(30);
    out.doc = { docShown: visible(content) && !visible(desk), title: title.textContent };
    deskTab.click();
    await sleep(10);
    __recv(SHELF);
    await sleep(20);
    out.stayOnDesk = { deskShown: visible(desk) && !visible(shelf) && !visible(content), title: title.textContent };
    shelfTab.click();
    await sleep(10);
    out.toShelf = { shelfShown: visible(shelf) && !visible(desk), title: title.textContent };
    docTab.click();
    await sleep(10);
    out.toDoc = { docShown: visible(content), title: title.textContent };
    return out;
  }, { DESK, SHELF, DOC });
  await page.screenshot({ path: path.join(__dirname, 'desk_desktop.png') });

  // ------- Desktop, never sent a desk_state (not the owner) -------
  const lone = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  lone.on('pageerror', e => errors.push('lone: ' + String(e)));
  await lone.addInitScript(initStub);
  await lone.goto('http://127.0.0.1:8938/', { waitUntil: 'load' });
  await lone.waitForTimeout(300);
  const l = await lone.evaluate(async ({ SHELF, DOC }) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const visible = el => getComputedStyle(el).display !== 'none';
    __recv({ type: 'history', messages: [] });
    __recv(SHELF);
    __recv(DOC);
    await sleep(30);
    return {
      noDeskTab: !visible(document.getElementById('canvas-tab-desk')),
      shelfTab: visible(document.getElementById('canvas-tab-shelf')),
      noDeskPanel: !visible(document.getElementById('canvas-desk')),
    };
  }, { SHELF, DOC });

  // ---------------- Mobile ----------------
  const mob = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  mob.on('pageerror', e => errors.push('mobile: ' + String(e)));
  await mob.addInitScript(initStub);
  await mob.goto('http://127.0.0.1:8938/', { waitUntil: 'load' });
  await mob.waitForTimeout(300);
  const m = await mob.evaluate(async (DESK) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    __recv({ type: 'history', messages: [] });
    __recv(DESK);
    await sleep(30);
    const out = {
      notOpen: getComputedStyle(panel).display === 'none',
      buttonVisible: !btn.classList.contains('hidden'),
      unbadged: !btn.classList.contains('has-new'),
    };
    btn.click();
    await sleep(30);
    const r = panel.getBoundingClientRect();
    const tray = document.querySelector('.desk-tray').getBoundingClientRect();
    out.opened = {
      fullscreen: getComputedStyle(panel).display !== 'none' && r.width >= window.innerWidth - 1,
      title: document.getElementById('canvas-title').textContent,
      trayAtTop: tray.top < 200,
      noHorizontalScroll: document.documentElement.scrollWidth <= window.innerWidth + 1,
      inputFontBig: parseFloat(getComputedStyle(document.getElementById('desk-tray-input')).fontSize) >= 16,
      tapTargets: Array.from(panel.querySelectorAll('.desk-x, .desk-order, .desk-btn, .desk-link-btn, .desk-promote, .desk-file-more'))
        .filter(b => b.getClientRects().length > 0)   // not inside a closed sheet
        .every(b => { const r = b.getBoundingClientRect(); return r.width >= 32 && r.height >= 32; }),
    };
    document.getElementById('canvas-close').click();
    await sleep(30);
    out.closed = { overlayGone: getComputedStyle(panel).display === 'none', buttonStillThere: !btn.classList.contains('hidden') };
    return out;
  }, DESK);
  await mob.screenshot({ path: path.join(__dirname, 'desk_mobile.png') });
  await browser.close();
  server.close();

  console.log(JSON.stringify({ desktop: d, lone: l, mobile: m }, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const ok = d.arrival.paneStaysPutAway && d.arrival.buttonVisible && d.arrival.unbadged
    && d.arrival.deskTabShown && d.arrival.shelfTabShown && d.arrival.docTabInert
    && d.opened.open && d.opened.title === 'The Desk' && d.opened.deskShown && d.opened.deskTabActive
    && d.opened.downloadHidden && d.opened.trayFirst && d.opened.noFlowSwitch && d.opened.trayCount === '1 unfiled'
    && same(d.opened.quickDone, { before: { labels: ['Google Doc'], toggle: '1 done ▸' },
                                  after: { labels: ['Google Doc', 'Pattern_Project #530'], toggle: 'hide 1 done' } })
    && same(d.opened.done, { summary: '1 done · 1 put away', closedAtRest: true,
                             railLabels: ['Pattern_Project #552', 'bad', 'Pattern_Project #540', 'Claude Code session', 'notes <b>x</b>.md'],
                             foldLabels: ['Pattern_Project #551', 'an <b>old</b> note'], putAwayInert: true, onlyOnPattern: true })
    && d.restore.call && d.restore.gone && d.restore.foldSurvives
    && d.opened.trayScrapText === 'pasted <b>markup</b>\nsecond line' && d.opened.trayMarkupInert
    && d.opened.quickLink === 'Google Doc'
    && same(d.opened.cardKinds, ['code', 'book', 'code']) && same(d.opened.cardNames, ['Pattern', 'The Lighthouse Book', 'Story_narrator'])
    && same(d.opened.staleFlags, [false, true, true])
    && d.opened.rounds === "Nova's last rounds: 3 hours ago"
    && d.opened.hint === 'Anything you paste or drop here is in front of Nova: the tray gets filed on its rounds.'
    && same(d.opened.chips, [['open', 'open', 'green'], [null, null, null], ['unavailable', 'status unavailable', null], ['reported', 'reported 20 minutes ago', null], [null, null, null]])
    && d.opened.recap.onQuietWithText && d.opened.recap.noDuplicateNow && d.opened.recap.notOnQuietEmpty && d.opened.recap.notOnFresh
    && d.opened.order.firstUpInert && d.opened.order.lastDownInert
    && d.opened.archived.toggle === 'Show 1 put away' && d.opened.archived.hiddenByDefault
    && d.opened.nowText === 'Desk Part 1 in progress' && d.opened.nowBy === 'alex · 2 hours ago'
    && d.opened.nextBy === 'Nova · 1 hour ago' && d.opened.nextByAi && d.opened.nextByColor
    && d.opened.placeholderOnEmpty
    && same(d.opened.linkLabels, ['Pattern_Project #552', 'bad', 'Pattern_Project #540', 'Claude Code session', 'notes <b>x</b>.md'])
    && same(d.opened.linkHrefs, ['https://github.com/example/Pattern_Project/pull/552', null, 'https://github.com/example/Pattern_Project/pull/540', 'https://claude.ai/code/session_01XYZ', '/api/desk/files/5'])
    && same(d.opened.linkTargets, ['_blank|noopener noreferrer', '_blank|noopener noreferrer', '_blank|noopener noreferrer', '_blank|noopener noreferrer'])
    && d.opened.strip.source === 'claude code' && d.opened.strip.branch === 'claude/feature-x'
    && d.opened.strip.title === 'Done: tests <b>green</b>, pushed.' && d.opened.strip.titleInert && d.opened.strip.titleIsNotALink
    && d.opened.strip.openHref === 'https://claude.ai/code/session_01XYZ' && d.opened.strip.turns === 'report · 3 turns'
    && d.opened.strip.hiddenAtRest && d.opened.strip.shownAfterClick && d.opened.strip.bold === 'What changed.'
    && d.opened.strip.code === 'desk.py' && d.opened.strip.em === 'clerk' && d.opened.strip.noRawStars && d.opened.strip.bodyInert
    && d.opened.strip.noneOnBook
    && same(d.opened.files.chip, ['File', 'notes <b>x</b>.md', '/api/desk/files/5', true])
    && d.opened.files.noRowInPile && d.opened.files.tooltip === 'notes <b>x</b>.md · 1.2 KB · filed by alex · yesterday'
    && same(d.opened.files.sheet, [true, true, '1.2 KB · filed by alex · yesterday', true, '×'])
    && d.opened.controls.atRest && d.opened.controls.afterTap && d.opened.controls.afterSecondTap && d.opened.controls.hasMove
    && d.opened.tray.rowsAtRest === 1 && d.opened.tray.rowsFocused === 3 && d.opened.tray.rowsAfterBlurEmpty === 1
    && d.opened.tray.kbd === 'Ctrl ⏎' && d.opened.tray.quickInHead && d.opened.tray.noLinksTitle && d.opened.tray.dot
    && d.opened.promote.button && d.opened.promote.noneOnEmptyNext
    && same(d.promoted.put, [{ state: 'Hold the last clause until the player stops', next: '' }])
    && d.promoted.now === 'Hold the last clause until the player stops' && d.promoted.nextCleared
    && d.opened.files.pickers === 4 && d.opened.files.inputsAccept
    && d.dropTray.highlighted && d.dropTray.cleared
    && same(d.dropTray.call, [{ file: { name: 'dropped.txt', size: 5 }, thread_id: null }])
    && same(d.dropTray.row, ['dropped.txt'])
    && same(d.dropCard.call, [{ file: { name: 'spec.md', size: 6 }, thread_id: '10' }])
    && same(d.dropCard.chips, ['spec.md', 'notes <b>x</b>.md']) && d.dropCard.pile === '1 scrap'
    && same(d.picked.call, [{ file: { name: 'idea.json', size: 2 }, thread_id: '11' }])
    && same(d.picked.chip, ['idea.json'])
    && d.opened.pileClosed && d.opened.pileSummary === '1 scrap' && d.opened.filedBy === 'filed by Nova'
    && same(d.paste.posted, ['a new <i>scrap</i>']) && d.paste.cleared && d.paste.sameNode
    && same(d.paste.trayTexts, ['pasted <b>markup</b>\nsecond line', 'a new <i>scrap</i>'])
    && d.paste.count === '2 unfiled' && d.paste.inert
    && d.edit.inputShown && d.edit.value === 'Desk Part 1 in progress'
    && d.midEdit.inputStillThere && d.midEdit.inputValueKept && d.midEdit.sameCardNode
    && d.midEdit.otherCardRefreshed && d.midEdit.trayRefreshed
    && same(d.saved.put, ['/api/desk/threads/10 {"state":"Part 1 nearly done"}'])
    && d.saved.nowText === 'Part 1 nearly done' && d.saved.heldCardCaughtUp && d.saved.noInputLeft
    && d.escape.noCall && d.escape.reverted
    && d.refused.note === "That's too long for a scrap (20000 characters at most)." && d.refused.noteShown && d.refused.textKept
    && same(d.newThread.posted, [{ name: 'Story_narrator', kind: 'code' }])
    && same(d.newThread.names, ['Pattern', 'The Lighthouse Book (renamed)', 'Story_narrator', 'Story_narrator'])
    && same(d.reorder.put, [[11, 10, 12, 101]])
    && same(d.reorder.names, ['The Lighthouse Book (renamed)', 'Pattern', 'Story_narrator', 'Story_narrator'])
    && d.archived.listShown && d.archived.noOrderButtons && d.archived.toggleText === 'Hide the 1 put away'
    && same(d.archived.restored, [{ archived: false }]) && d.archived.backOnDesk && d.archived.sectionGone
    && m.opened.tapTargets
    && same(d.filed.call, [{ thread_id: 10 }]) && same(d.filed.trayLeft, []) && d.filed.pileSummary === '2 scraps'
    && d.confirm.asks && d.confirm.resetByOutsideClick && d.confirm.noDeleteYet
    && same(d.confirm.deleted, ['/api/desk/scraps/102']) && d.confirm.rowGone
    && d.confirm.pasteAsks && d.confirm.resetByEscape
    && d.doc.docShown && d.doc.title === 'Garden Plan'
    && d.stayOnDesk.deskShown && d.stayOnDesk.title === 'The Desk'
    && d.toShelf.shelfShown && d.toShelf.title === 'The Shelf (1)'.replace(' (1)', '')
    && d.toDoc.docShown && d.toDoc.title === 'Garden Plan'
    && l.noDeskTab && l.shelfTab && l.noDeskPanel
    && m.notOpen && m.buttonVisible && m.unbadged
    && m.opened.fullscreen && m.opened.title === 'The Desk' && m.opened.trayAtTop
    && m.opened.noHorizontalScroll && m.opened.inputFontBig
    && m.closed.overlayGone && m.closed.buttonStillThere
    && errors.length === 0;
  console.log(ok ? 'DESK_E2E_OK' : 'DESK_E2E_FAIL');
  process.exit(ok ? 0 : 1);
})();
