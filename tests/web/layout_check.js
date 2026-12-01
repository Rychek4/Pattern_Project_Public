// Static layout smoke test: serve interface/web/ and verify the chat column
// geometry — composer aligned with messages, panels full height, no horizontal
// overflow. WebSocket/network will fail; we only check DOM/CSS.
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
  const ext = path.extname(file);
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' };
  res.writeHead(200, { 'Content-Type': types[ext] || 'application/octet-stream' });
  res.end(fs.readFileSync(file));
});

(async () => {
  await new Promise(r => server.listen(8931, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  await page.addInitScript(() => {
    // CDN libs are unreachable in the sandbox; stub the surface chat.js uses.
    window.marked = { setOptions: () => {}, parse: (t) => '<p>' + t + '</p>' };
    window.hljs = { getLanguage: () => null, highlight: () => ({value: ''}), highlightAuto: () => ({value: ''}), highlightElement: () => {} };
  });
  await page.goto('http://127.0.0.1:8931/', { waitUntil: 'load' });
  await page.waitForTimeout(400);

  const r = await page.evaluate(() => {
    const box = id => { const e = document.getElementById(id); return e ? e.getBoundingClientRect() : null; };
    const col = box('chat-column'), input = box('input-area'), row = box('input-row'),
          msgs = box('messages'), proc = box('process-panel'), pres = box('presence-panel'),
          main = box('main-content');
    return {
      colExists: !!col,
      inputInsideCol: input && col && input.left >= col.left - 1 && input.right <= col.right + 1,
      rowCenteredInCol: row && col && Math.abs((row.left - col.left) - (col.right - row.right)) < 2,
      msgsRowAligned: msgs && row && Math.abs(msgs.left - row.left) < 20,
      panelsFullHeight: proc && main && Math.abs(proc.bottom - main.bottom) < 2,
      presencePresent: !!pres,
      noHorizOverflow: document.documentElement.scrollWidth <= window.innerWidth,
      colBetweenPanels: col && proc && pres && col.left >= proc.right - 1 && col.right <= pres.left + 1,
    };
  });
  console.log(JSON.stringify(r, null, 2));

  // Simulate a turn: stamp a streaming bubble with a turn id and look it up.
  const turnOk = await page.evaluate(() => {
    Chat.streamStart(new Date().toISOString(), 't_abc123');
    Chat.streamChunk('hello world');
    const el = Chat.getMessageByTurn('t_abc123');
    return !!el && el.classList.contains('assistant');
  });
  console.log('turn anchor lookup:', turnOk);

  await page.screenshot({ path: '/tmp/claude-0/-home-user-Pattern-Project/c8e753ba-391f-5be7-bdc9-96656a9a98fd/scratchpad/layout_after.png' });
  await browser.close();
  server.close();
})().catch(e => { console.error(e); process.exit(1); });
