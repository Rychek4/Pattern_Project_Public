// Persistence E2E: history replay with attachments — cards reattach to replayed
// messages, canvas restores (desktop opens, mobile stays out of the way),
// reconnect replay does not duplicate, mobile live docs badge instead of
// hijacking the screen.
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
};

const HISTORY = {
  type: 'history',
  messages: [
    { id: 101, role: 'user', text: 'what did we plan?', timestamp: '2026-07-30T18:00:00Z', sender: 'Alex' },
    { id: 102, role: 'assistant', text: 'Here is what I found.', timestamp: '2026-07-30T18:00:10Z', sender: 'Nova', model: 'claude-x',
      attachments: [
        { view: 'memory_results', version: 1, surface: 'card', data: { query: 'plans', items: [{ id: 5, snippet: 'garden beds', score: 0.8 }] } },
      ]},
    { id: 103, role: 'assistant', text: 'And the plan itself is on the canvas.', timestamp: '2026-07-30T18:01:00Z', sender: 'Nova',
      attachments: [
        { view: 'document', version: 1, surface: 'canvas', data: { title: 'Garden Plan', content: '# The plan\n\nBeds, soil, water.' } },
        { view: 'not_yet_built', version: 3, surface: 'card', data: { x: 1 } },
      ]},
  ],
};

const CANVAS_STATE = {
  type: 'canvas_state', recent: true,
  payload: { view: 'document', version: 1, surface: 'canvas',
    data: { title: 'Garden Plan', content: '# The plan\n\nBeds, soil, water.' } },
};

(async () => {
  await new Promise(r => server.listen(8934, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const errors = [];

  // ---------------- Desktop: restore + no-dup reconnect ----------------
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8934/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const d = await page.evaluate(async ({ HISTORY, CANVAS_STATE }) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    __recv(HISTORY);
    __recv(CANVAS_STATE);
    await sleep(50);

    const m102 = Chat.getMessageByTurn('h_102');
    const panel = document.getElementById('canvas-panel');
    out.restore = {
      cardOn102: m102 ? m102.querySelectorAll('.tool-card').length : -1,
      memorySnippet: m102 ? m102.querySelector('.memory-card-snippet')?.textContent : null,
      unknownViewDropped: document.querySelectorAll('.tool-card').length === 1,
      canvasOpen: !panel.classList.contains('hidden') && !panel.classList.contains('collapsed'),
      canvasTitle: document.getElementById('canvas-title').textContent,
      presenceSteppedAside: document.getElementById('presence-panel').classList.contains('collapsed'),
    };

    // Reconnect replay: server re-sends identical history + canvas state.
    __recv(HISTORY);
    __recv(CANVAS_STATE);
    await sleep(50);
    out.reconnect = {
      noDuplicateCards: m102.querySelectorAll('.tool-card').length === 1,
      totalCardsStill: document.querySelectorAll('.tool-card').length === 1,
    };

    // User closes canvas; another replay must not resurrect it.
    document.getElementById('canvas-close').click();
    __recv(HISTORY);
    __recv(CANVAS_STATE);
    await sleep(50);
    out.closedStaysClosed = panel.classList.contains('hidden');
    return out;
  }, { HISTORY, CANVAS_STATE });
  await page.screenshot({ path: require('path').join(__dirname, 'persist_desktop.png') });

  // ------- Desktop, out-of-window: button offers the document -------
  const late = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  late.on('pageerror', e => errors.push('late: ' + String(e)));
  await late.addInitScript(initStub);
  await late.goto('http://127.0.0.1:8934/', { waitUntil: 'load' });
  await late.waitForTimeout(300);
  const lw = await late.evaluate(async (CANVAS_STATE) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    __recv({ type: 'history', messages: [
      { id: 900, role: 'user', text: 'much later chatter', timestamp: '2026-07-31T10:00:00Z', sender: 'Alex' },
    ]});
    __recv({ ...CANVAS_STATE, recent: false });
    await sleep(50);
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    const out = {
      notOpen: panel.classList.contains('collapsed'),
      buttonVisible: !btn.classList.contains('hidden'),
      unbadged: !btn.classList.contains('has-new'),
    };
    btn.click();
    await sleep(20);
    out.opensOnClick = !panel.classList.contains('collapsed') && !panel.classList.contains('hidden');
    out.title = document.getElementById('canvas-title').textContent;
    return out;
  }, CANVAS_STATE);
  await late.close();

  // ---------------- Mobile: restore is quiet, live is badged ----------------
  const mob = await browser.newPage({ viewport: { width: 390, height: 844 } });
  mob.on('pageerror', e => errors.push('mobile: ' + String(e)));
  await mob.addInitScript(initStub);
  await mob.goto('http://127.0.0.1:8934/', { waitUntil: 'load' });
  await mob.waitForTimeout(300);

  const m = await mob.evaluate(async ({ HISTORY, CANVAS_STATE }) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    __recv(HISTORY);
    __recv(CANVAS_STATE);
    await sleep(50);
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    const panelRect = () => panel.getBoundingClientRect();
    out.restore = {
      notOpen: panel.classList.contains('collapsed') && panelRect().width === 0 || getComputedStyle(panel).display === 'none',
      buttonAvailable: !btn.classList.contains('hidden'),
      noNewBadge: !btn.classList.contains('has-new'),
      chatStillVisible: getComputedStyle(document.getElementById('chat-container')).display !== 'none',
    };

    // Live presentation mid-conversation (e.g. during a voice session):
    __recv({ type: 'tool_display', turn_id: 't_live', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Fresh Doc', content: 'New thing.' }}});
    await sleep(30);
    out.live = {
      stillNotOpen: getComputedStyle(panel).display === 'none',
      badged: btn.classList.contains('has-new'),
    };

    // User taps the button when ready:
    btn.click();
    await sleep(30);
    const r = panel.getBoundingClientRect();
    out.opened = {
      fullscreen: getComputedStyle(panel).display !== 'none' && r.width >= window.innerWidth - 1,
      title: document.getElementById('canvas-title').textContent,
      badgeCleared: !btn.classList.contains('has-new'),
      backAvailable: !document.getElementById('canvas-back').classList.contains('hidden'),
    };
    return out;
  }, { HISTORY, CANVAS_STATE });
  await mob.screenshot({ path: require('path').join(__dirname, 'persist_mobile.png') });
  await browser.close();
  server.close();

  console.log(JSON.stringify({ desktop: d, lateJoin: lw, mobile: m }, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');
  const ok = d.restore.cardOn102 === 1 && d.restore.memorySnippet === 'garden beds'
    && d.restore.unknownViewDropped && d.restore.canvasOpen
    && d.restore.canvasTitle === 'Garden Plan' && d.restore.presenceSteppedAside
    && d.reconnect.noDuplicateCards && d.reconnect.totalCardsStill && d.closedStaysClosed
    && lw.notOpen && lw.buttonVisible && lw.unbadged && lw.opensOnClick && lw.title === 'Garden Plan'
    && m.restore.notOpen && m.restore.buttonAvailable && m.restore.noNewBadge && m.restore.chatStillVisible
    && m.live.stillNotOpen && m.live.badged
    && m.opened.fullscreen && m.opened.title === 'Fresh Doc' && m.opened.badgeCleared && m.opened.backAvailable
    && errors.length === 0;
  console.log(ok ? 'PERSIST_E2E_OK' : 'PERSIST_E2E_FAIL');
  process.exit(ok ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
