// The Shelf E2E: the canvas pane's second tab (standing inventory from the
// server's shelf_state message). Same fake-WebSocket harness as the other
// suites. Covers: the shelf alone waits behind the header button, unbadged
// (furniture, not news); the tab strip and count; cards grouped by kind with
// stale styling and no actions except the document card, which opens that
// document on the canvas through /api/canvas/documents/{id}; a live document
// takes the Document tab over and the tabs switch freely after; a later
// shelf_state re-renders (no once-per-load guard); an empty shelf with no
// document leaves the button hidden; and on mobile the shelf opens as the
// full-screen overlay from the header button.
const { chromium } = require('playwright-core');
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = require('path').join(__dirname, '..', '..', 'interface', 'web');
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
  // fetch stub for /api/canvas/documents/{id}: records calls, serves a
  // canned document per id from window.__docResponses (else 404).
  window.__docFetches = [];
  window.__docResponses = {};
  const realFetch = window.fetch.bind(window);
  window.fetch = (url, opts) => {
    const m = /^\/api\/canvas\/documents\/(\d+)$/.exec(String(url));
    if (!m) return realFetch(url, opts);
    window.__docFetches.push(String(url));
    const doc = window.__docResponses[m[1]];
    return Promise.resolve({
      ok: Boolean(doc), status: doc ? 200 : 404,
      json: async () => doc || { detail: 'Document not found.' },
    });
  };
};

const SHELF = {
  type: 'shelf_state',
  items: [
    { kind: 'project', id: 3, title: 'Garage Workshop', detail: '1/2 actions done · next: Sand the bench',
      status: 'paused', state: 'Paused 16 days ago', stale: true, stamp: '2026-07-14T09:00:00-04:00' },
    { kind: 'reading', id: 7, title: 'Middlemarch <b>bold</b>', detail: 'Chapter 4 of 86',
      status: 'reading', state: 'Last read 3 days ago', stale: false, stamp: '2026-07-27T21:00:00-04:00' },
    { kind: 'watch', id: 11, title: 'Latest Python release?', detail: 'Checked weekly · last answer: 3.14.1',
      status: 'active', state: 'Checked 3 hours ago', stale: false, stamp: '2026-07-30T15:00:00-04:00' },
    { kind: 'intention', id: 21, title: 'Call the dentist', detail: 'Jordan asked twice',
      status: 'pending', state: 'Due in 11 days · set 2 days ago', stale: false, stamp: '2026-07-29T09:00:00-04:00' },
    { kind: 'growth', id: 31, title: 'patience with silence', detail: 'Prose about waiting…',
      status: 'seed', state: 'Seed · in this stage since 20 days ago', stale: true, stamp: '2026-07-10T09:00:00-04:00' },
    { kind: 'blog', id: 'on-waiting', title: 'On Waiting', detail: 'A note about patience.',
      status: 'draft', state: 'Draft · edited 9 days ago', stale: false, stamp: '2026-07-21T09:00:00-04:00' },
    { kind: 'document', id: 41, attachment_id: 41, title: 'Workshop Layout', detail: '',
      status: 'presented', state: 'Presented 5 days ago', stale: false, stamp: '2026-07-25T09:00:00-04:00' },
    { kind: 'document', id: 40, attachment_id: 40, title: 'Vanished Doc', detail: '',
      status: 'presented', state: 'Presented 9 days ago', stale: false, stamp: '2026-07-21T09:00:00-04:00' },
  ],
};
const ARCHIVED = { id: 41, created_at: '2026-07-25 13:00:00', payload: {
  view: 'document', version: 1, surface: 'canvas',
  data: { title: 'Workshop Layout', content: '# Layout\n\nBench along the north wall.' } } };

const DOC = { type: 'tool_display', turn_id: 't_live', payload: {
  view: 'document', version: 1, surface: 'canvas',
  data: { title: 'Garden Plan', content: '# The plan\n\nBeds, soil, water.' } } };

(async () => {
  await new Promise(r => server.listen(8937, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const errors = [];

  // ---------------- Desktop ----------------
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8937/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const d = await page.evaluate(async ({ SHELF, DOC, ARCHIVED }) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    const shelfTab = document.getElementById('canvas-tab-shelf');
    const docTab = document.getElementById('canvas-tab-document');
    const shelf = document.getElementById('canvas-shelf');
    const content = document.getElementById('canvas-content');
    const title = document.getElementById('canvas-title');
    const visible = el => getComputedStyle(el).display !== 'none';

    __recv({ type: 'history', messages: [] });
    __recv(SHELF);
    await sleep(50);
    out.arrival = {
      paneStaysPutAway: panel.classList.contains('hidden'),
      buttonVisible: !btn.classList.contains('hidden'),
      unbadged: !btn.classList.contains('has-new'),
      tabLabel: shelfTab.textContent,   // 'The Shelf (8)'
      docTabInert: docTab.getAttribute('aria-disabled') === 'true' && docTab.classList.contains('disabled'),
      tabsShown: !document.getElementById('canvas-tabs').classList.contains('hidden'),
    };

    btn.click();
    await sleep(30);
    const cards = Array.from(shelf.querySelectorAll('.shelf-card'));
    out.opened = {
      open: !panel.classList.contains('hidden') && !panel.classList.contains('collapsed'),
      title: title.textContent,
      shelfShown: visible(shelf) && !visible(content),
      sections: Array.from(shelf.querySelectorAll('.shelf-section-title')).map(e => e.textContent),
      cardKinds: cards.map(c => c.dataset.kind),
      staleFlags: cards.map(c => c.classList.contains('stale')),
      kindChips: cards.map(c => c.querySelector('.shelf-kind').textContent),
      states: cards.map(c => c.querySelector('.shelf-state').textContent),
      markupInert: shelf.querySelector('.shelf-title b') === null
        && cards[1].querySelector('.shelf-title').textContent === 'Middlemarch <b>bold</b>',
      downloadHidden: !visible(document.getElementById('canvas-download')),
      presenceSteppedAside: document.getElementById('presence-panel').classList.contains('collapsed'),
      onlyDocCardsAreControls: shelf.querySelectorAll('button, a, input').length === 2
        && Array.from(shelf.querySelectorAll('button')).every(b => b.classList.contains('shelf-doc') && b.dataset.kind === 'document'),
    };

    // A document card opens that document on the canvas.
    window.__docResponses['41'] = ARCHIVED;
    shelf.querySelector('.shelf-doc[data-id="41"]').click();
    await sleep(60);
    out.openDoc = {
      fetched: window.__docFetches.slice(),
      documentShown: visible(content) && !visible(shelf),
      title: title.textContent,
      docTabActive: docTab.classList.contains('active'),
      noBackYet: document.getElementById('canvas-back').classList.contains('hidden'),
    };
    // One that the server refuses stays put, with the card saying so.
    shelfTab.click();
    const gone = shelf.querySelector('.shelf-doc[data-id="40"]');
    gone.click();
    await sleep(60);
    out.openMissing = {
      stillOnShelf: visible(shelf) && !visible(content),
      cardSaysSo: gone.querySelector('.shelf-state').textContent === "Couldn't open that document."
        && gone.querySelector('.shelf-state').classList.contains('shelf-error'),
      currentUnchanged: title.textContent === 'The Shelf',
    };
    docTab.click();
    await sleep(10);
    out.openMissing.canvasKeptWorkshop = title.textContent === 'Workshop Layout';

    // A live document takes over the Document tab.
    __recv(DOC);
    await sleep(30);
    out.doc = {
      documentShown: visible(content) && !visible(shelf),
      title: title.textContent,
      docTabActive: docTab.classList.contains('active') && docTab.getAttribute('aria-disabled') === 'false',
      downloadBack: visible(document.getElementById('canvas-download')),
      backToArchived: !document.getElementById('canvas-back').classList.contains('hidden'),
    };
    shelfTab.click();
    await sleep(10);
    out.tabToShelf = { shelfShown: visible(shelf) && !visible(content), title: title.textContent };
    docTab.click();
    await sleep(10);
    out.tabToDoc = { docShown: visible(content) && !visible(shelf), title: title.textContent };

    // A later snapshot re-renders: no once-per-load guard.
    __recv({ type: 'shelf_state', items: SHELF.items.slice(0, 1) });
    await sleep(20);
    out.refresh = {
      tabLabel: shelfTab.textContent,
      cardCount: shelf.querySelectorAll('.shelf-card').length,
      stillOnDocument: visible(content) && !visible(shelf),
    };
    __recv({ type: 'shelf_state', items: [] });
    await sleep(20);
    out.emptied = {
      tabLabel: shelfTab.textContent,
      emptyNote: shelf.querySelector('.shelf-empty') !== null,
    };
    return out;
  }, { SHELF, DOC, ARCHIVED });
  await page.screenshot({ path: require('path').join(__dirname, 'shelf_desktop.png') });

  // ------- Desktop, nothing at all: button only when there is something -------
  const bare = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  bare.on('pageerror', e => errors.push('bare: ' + String(e)));
  await bare.addInitScript(initStub);
  await bare.goto('http://127.0.0.1:8937/', { waitUntil: 'load' });
  await bare.waitForTimeout(300);
  const b = await bare.evaluate(async (SHELF) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const btn = document.getElementById('canvas-expand');
    const panel = document.getElementById('canvas-panel');
    const tabs = document.getElementById('canvas-tabs');
    __recv({ type: 'history', messages: [] });
    // No shelf_state yet (a viewer the server does not show the shelf to):
    // no tab strip at all, even once a document is up.
    const out = { noTabsBeforeShelf: tabs.classList.contains('hidden') };
    __recv({ type: 'shelf_state', items: [] });
    await sleep(20);
    out.tabsAfterShelf = !tabs.classList.contains('hidden');
    out.emptyNoButton = btn.classList.contains('hidden') && panel.classList.contains('hidden');
    __recv(SHELF);
    await sleep(20);
    out.itemsShowButton = !btn.classList.contains('hidden');
    __recv({ type: 'shelf_state', items: [] });
    await sleep(20);
    out.emptiedHidesButtonAgain = btn.classList.contains('hidden');
    return out;
  }, SHELF);

  // ------- Desktop, never sent a shelf_state (not allowed to see it) -------
  const lone = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  lone.on('pageerror', e => errors.push('lone: ' + String(e)));
  await lone.addInitScript(initStub);
  await lone.goto('http://127.0.0.1:8937/', { waitUntil: 'load' });
  await lone.waitForTimeout(300);
  const l = await lone.evaluate(async (DOC) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const panel = document.getElementById('canvas-panel');
    const tabs = document.getElementById('canvas-tabs');
    __recv({ type: 'history', messages: [] });
    __recv(DOC);
    await sleep(30);
    return {
      docOpen: !panel.classList.contains('hidden') && !panel.classList.contains('collapsed'),
      noTabStrip: tabs.classList.contains('hidden'),
      noShelfInDom: getComputedStyle(document.getElementById('canvas-shelf')).display === 'none',
    };
  }, DOC);

  // ---------------- Mobile ----------------
  const mob = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  mob.on('pageerror', e => errors.push('mobile: ' + String(e)));
  await mob.addInitScript(initStub);
  await mob.goto('http://127.0.0.1:8937/', { waitUntil: 'load' });
  await mob.waitForTimeout(300);
  const m = await mob.evaluate(async (SHELF) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    __recv({ type: 'history', messages: [] });
    __recv(SHELF);
    await sleep(30);
    const out = {
      notOpen: getComputedStyle(panel).display === 'none',
      buttonVisible: !btn.classList.contains('hidden'),
      unbadged: !btn.classList.contains('has-new'),
    };
    btn.click();
    await sleep(30);
    const r = panel.getBoundingClientRect();
    out.opened = {
      fullscreen: getComputedStyle(panel).display !== 'none' && r.width >= window.innerWidth - 1,
      title: document.getElementById('canvas-title').textContent,
      cards: panel.querySelectorAll('.shelf-card').length,
    };
    document.getElementById('canvas-close').click();
    await sleep(30);
    out.closed = {
      overlayGone: getComputedStyle(panel).display === 'none',
      buttonStillThere: !btn.classList.contains('hidden'),
    };
    return out;
  }, SHELF);
  await mob.screenshot({ path: require('path').join(__dirname, 'shelf_mobile.png') });
  await browser.close();
  server.close();

  console.log(JSON.stringify({ desktop: d, bare: b, lone: l, mobile: m }, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const ok = d.arrival.paneStaysPutAway && d.arrival.buttonVisible && d.arrival.unbadged
    && d.arrival.tabLabel === 'The Shelf (8)' && d.arrival.docTabInert && d.arrival.tabsShown
    && d.opened.open && d.opened.title === 'The Shelf' && d.opened.shelfShown
    && same(d.opened.sections, ['Projects', 'Reading', 'Reminders', 'Growth threads', 'Blog drafts', 'Watches', 'Documents'])
    && same(d.opened.cardKinds, ['project', 'reading', 'intention', 'growth', 'blog', 'watch', 'document', 'document'])
    && same(d.opened.staleFlags, [true, false, false, true, false, false, false, false])
    && same(d.opened.kindChips, ['Project', 'Reading', 'Reminder', 'Thread', 'Draft', 'Watch', 'Document', 'Document'])
    && same(d.opened.states, ['Paused 16 days ago', 'Last read 3 days ago', 'Due in 11 days · set 2 days ago',
                              'Seed · in this stage since 20 days ago', 'Draft · edited 9 days ago',
                              'Checked 3 hours ago', 'Presented 5 days ago', 'Presented 9 days ago'])
    && d.opened.markupInert && d.opened.downloadHidden && d.opened.presenceSteppedAside
    && d.opened.onlyDocCardsAreControls
    && same(d.openDoc.fetched, ['/api/canvas/documents/41']) && d.openDoc.documentShown
    && d.openDoc.title === 'Workshop Layout' && d.openDoc.docTabActive && d.openDoc.noBackYet
    && d.openMissing.stillOnShelf && d.openMissing.cardSaysSo && d.openMissing.currentUnchanged
    && d.openMissing.canvasKeptWorkshop
    && d.doc.documentShown && d.doc.title === 'Garden Plan' && d.doc.docTabActive && d.doc.downloadBack
    && d.doc.backToArchived
    && d.tabToShelf.shelfShown && d.tabToShelf.title === 'The Shelf'
    && d.tabToDoc.docShown && d.tabToDoc.title === 'Garden Plan'
    && d.refresh.tabLabel === 'The Shelf (1)' && d.refresh.cardCount === 1 && d.refresh.stillOnDocument
    && d.emptied.tabLabel === 'The Shelf' && d.emptied.emptyNote
    && b.noTabsBeforeShelf && b.tabsAfterShelf
    && l.docOpen && l.noTabStrip && l.noShelfInDom
    && b.emptyNoButton && b.itemsShowButton && b.emptiedHidesButtonAgain
    && m.notOpen && m.buttonVisible && m.unbadged
    && m.opened.fullscreen && m.opened.title === 'The Shelf' && m.opened.cards === 8
    && m.closed.overlayGone && m.closed.buttonStillThere
    && errors.length === 0;
  console.log(ok ? 'SHELF_E2E_OK' : 'SHELF_E2E_FAIL');
  process.exit(ok ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
