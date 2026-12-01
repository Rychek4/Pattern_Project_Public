// End-to-end card pipeline test: stub window.WebSocket so app.js's real
// Connection.connect() gets a fake socket, then drive the exact server
// message JSON through onmessage and assert on the resulting DOM.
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

(async () => {
  await new Promise(r => server.listen(8932, r));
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
  await page.goto('http://127.0.0.1:8932/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const results = await page.evaluate(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};

    // The server names the AI in `state`, first thing on connect. Every
    // place the transcript names it reads that (App.aiName).
    __recv({ type: 'state', ai_name: 'Nova' });
    __recv({ type: 'user_message', text: 'a whisper', from_user_display: 'Alex', private: true, voice: true });
    const whisper = document.querySelector('.message.user.private');
    out.names = { whisperBadge: whisper ? whisper.querySelector('.message-private-badge').textContent : null };

    // --- Turn 1: normal flow (anchor exists before cards arrive) ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_aaa' });
    out.names.status = document.getElementById('status-text').textContent;
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_aaa' });
    __recv({ type: 'stream_chunk', text: 'Let me check my memories...' });
    __recv({ type: 'tool_display', turn_id: 't_aaa', payload: {
      view: 'memory_results', version: 1, surface: 'card',
      data: { query: 'the garden', items: [
        { id: 42, type: 'episodic', snippet: 'planted tomatoes together', when: '3 weeks ago', score: 0.91 },
        { id: 87, type: 'memory', snippet: 'you prefer raised beds', when: '2 months ago', score: 0.74 },
      ]}}});
    __recv({ type: 'tool_display', turn_id: 't_aaa', payload: {
      view: 'file_share', version: 1, surface: 'card',
      data: { filename: 'garden_plan.md', url: '/files/dl/tok123', expires_label: '2026-07-30 18:00' }}});
    __recv({ type: 'tool_display', turn_id: 't_aaa', payload: {
      view: 'search_receipt', version: 1, surface: 'card',
      data: { kind: 'memories', query: 'the garden', count: 6 }}});
    // unknown view must drop silently
    __recv({ type: 'tool_display', turn_id: 't_aaa', payload: {
      view: 'not_a_view', version: 1, surface: 'card', data: { x: 1 } }});
    // future version must drop silently
    __recv({ type: 'tool_display', turn_id: 't_aaa', payload: {
      view: 'memory_results', version: 9, surface: 'card', data: { items: [{id:1}] } }});
    __recv({ type: 'response_complete', source: 'user', text: 'Found it — we planted tomatoes.', model: 'claude-x', turn_id: 't_aaa' });
    __recv({ type: 'processing_complete' });
    await sleep(50);

    const msg1 = Chat.getMessageByTurn('t_aaa');
    out.turn1 = {
      anchored: !!msg1,
      cardCount: msg1 ? msg1.querySelectorAll('.tool-card').length : -1,
      memoryItems: msg1 ? msg1.querySelectorAll('.memory-card-item').length : -1,
      receiptText: msg1 ? (msg1.querySelector('.receipt-card-line') || {}).textContent || '' : '',
      bodyText: msg1 ? msg1.querySelector('.message-body').textContent : null,
      cardsAfterBody: msg1 ? msg1.querySelector('.message-body').nextElementSibling?.classList.contains('message-cards') : false,
    };
    out.names.streamedSender = msg1 ? msg1.querySelector('.message-sender').textContent : null;
    out.turn1.fileHref = msg1 ? msg1.querySelector('.file-card-link').getAttribute('href') : null;

    // --- Turn 2: cards defer to response_complete (never mid-stream) ---
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_bbb' });
    __recv({ type: 'tool_display', turn_id: 't_bbb', payload: {
      view: 'memory_results', version: 1, surface: 'card',
      data: { query: 'early bird', items: [ { id: 7, snippet: 'arrived before the bubble', score: 0.5 } ] }}});
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_bbb' });
    await sleep(30);
    const msg2mid = Chat.getMessageByTurn('t_bbb');
    // Payloads queue until the reply completes — nothing attaches mid-stream.
    out.turn2 = {
      anchored: !!msg2mid,
      noCardMidStream: msg2mid ? msg2mid.querySelectorAll('.tool-card').length === 0 : false,
    };
    __recv({ type: 'response_complete', source: 'user', text: 'done', turn_id: 't_bbb' });
    __recv({ type: 'processing_complete' });
    await sleep(30);
    const msg2 = Chat.getMessageByTurn('t_bbb');
    out.turn2.cardAttached = msg2 ? msg2.querySelectorAll('.tool-card').length === 1 : false;

    // XSS discipline: snippet with markup must land as text, not elements
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_ccc' });
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_ccc' });
    __recv({ type: 'tool_display', turn_id: 't_ccc', payload: {
      view: 'memory_results', version: 1, surface: 'card',
      data: { query: 'x', items: [ { id: 1, snippet: '<img src=x onerror=window.__pwned=1>' } ] }}});
    __recv({ type: 'response_complete', source: 'user', text: 'ok', turn_id: 't_ccc' });
    __recv({ type: 'processing_complete' });
    await sleep(30);
    const msg3 = Chat.getMessageByTurn('t_ccc');
    out.xss = {
      renderedAsText: msg3 ? msg3.querySelector('.memory-card-snippet').textContent.includes('<img') : false,
      noImgElement: msg3 ? !msg3.querySelector('.memory-card-snippet img') : false,
      notPwned: !window.__pwned,
    };

    // --- Turn 4: pulse-shaped cycle. stream_start stamps a streaming bubble
    // that never streams; response_complete drops it (Chat.discardStream)
    // and adds the reply under the same turn_id — the card must land on
    // that reply, and email subjects must obey the same XSS discipline. ---
    __recv({ type: 'processing_started', source: 'pulse', turn_id: 't_ddd' });
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_ddd' });
    __recv({ type: 'tool_display', turn_id: 't_ddd', payload: {
      view: 'email_results', version: 1, surface: 'card',
      data: { query: 'from:robin', items: [
        { subject: 'Soccer Saturday!', from: 'Robin Hale <robin@example.com>', date: 'Thu, 04 Jun 2026 14:23:11 -0400', unread: true },
        { subject: '<img src=x onerror=window.__pwned2=1>', from: 'Evil <e@x.com>', date: '', unread: false },
      ]}}});
    __recv({ type: 'response_complete', source: 'pulse', text: 'checked the inbox', turn_id: 't_ddd' });
    __recv({ type: 'processing_complete' });
    await sleep(30);
    const holders = document.querySelectorAll('.message[data-turn-id="t_ddd"]');
    const lastHolder = holders[holders.length - 1];
    out.turn4 = {
      emptyBubbleDropped: holders.length === 1,
      cardOnLast: lastHolder ? lastHolder.querySelectorAll('.email-card').length === 1 : false,
      replyHasText: lastHolder ? lastHolder.querySelector('.message-body').textContent.includes('checked the inbox') : false,
      fromName: lastHolder ? (lastHolder.querySelector('.email-card-from') || {}).textContent : null,
      unreadRows: lastHolder ? lastHolder.querySelectorAll('.email-card-item.unread').length : -1,
      subjectAsText: lastHolder ? [...lastHolder.querySelectorAll('.email-card-subject')].some(s => s.textContent.includes('<img')) : false,
      noImgInCard: lastHolder ? !lastHolder.querySelector('.email-card img') : false,
      notPwned2: !window.__pwned2,
    };

    // --- Tool activity strip: consecutive tool_invoked fold into ONE strip;
    // a message breaks adjacency and the next call starts a new strip. ---
    const stripsBefore = document.querySelectorAll('.tool-strip').length;
    __recv({ type: 'tool_invoked', tool_name: 'search_emails', detail: 'search_emails: from:robin' });
    __recv({ type: 'tool_invoked', tool_name: 'read_email', detail: 'read_email' });
    __recv({ type: 'tool_invoked', tool_name: 'search_emails', detail: 'search_emails: soccer' });
    const strips1 = document.querySelectorAll('.tool-strip');
    const strip = strips1[strips1.length - 1];
    const header = strip.querySelector('.tool-strip-header');
    const itemsEl = strip.querySelector('.tool-strip-items');
    out.strip = {
      oneStripForBurst: strips1.length === stripsBefore + 1,
      itemCount: strip.querySelectorAll('.tool-strip-item').length,
      headerText: header.textContent,
      collapsedByDefault: itemsEl.hidden === true,
    };
    header.click();
    out.strip.expandsOnClick = itemsEl.hidden === false && strip.classList.contains('expanded');
    out.strip.firstItemText = strip.querySelector('.tool-strip-item').textContent;
    header.click();
    out.strip.collapsesAgain = itemsEl.hidden === true;
    // A non-tool message ends the burst; the next call starts a new strip.
    __recv({ type: 'user_message', from_user_display: 'Alex', text: 'hi', timestamp: new Date().toISOString() });
    __recv({ type: 'tool_invoked', tool_name: 'list_files', detail: 'list_files: projects' });
    out.strip.newStripAfterMessage =
      document.querySelectorAll('.tool-strip').length === stripsBefore + 2;
    return out;
  });

  console.log(JSON.stringify(results, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');
  await page.screenshot({ path: require('path').join(__dirname, 'cards_after.png'), fullPage: false });
  await browser.close();
  server.close();

  const t1 = results.turn1, t2 = results.turn2, x = results.xss;
  const t4 = results.turn4, st = results.strip;
  const nm = results.names;
  const pass = nm.streamedSender === 'Nova' && nm.status === 'Nova is thinking...' &&
    nm.whisperBadge === '🔒 private — only Nova sees this' &&
    t1.anchored && t1.cardCount === 3 && t1.memoryItems === 2 &&
    t1.fileHref === '/files/dl/tok123' && t1.cardsAfterBody &&
    t1.receiptText.includes('6 found') && t1.receiptText.includes('the garden') &&
    t2.anchored && t2.noCardMidStream && t2.cardAttached &&
    x.renderedAsText && x.noImgElement && x.notPwned &&
    t4.emptyBubbleDropped && t4.cardOnLast && t4.replyHasText &&
    t4.fromName === 'Robin Hale' && t4.unreadRows === 1 &&
    t4.subjectAsText && t4.noImgInCard && t4.notPwned2 &&
    st.oneStripForBurst && st.itemCount === 3 &&
    st.headerText.includes('3 tool calls') &&
    st.headerText.includes('search_emails, read_email') &&
    st.collapsedByDefault && st.expandsOnClick && st.collapsesAgain &&
    st.firstItemText === 'search_emails: from:robin' &&
    st.newStripAfterMessage;
  console.log(pass ? 'CARDS_E2E_OK' : 'CARDS_E2E_FAIL');
  process.exit(pass ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
