// Per-reply audio button: buttons render
// on assistant messages only, gated by the state payload's
// tts_replay_available (retroactive in both directions), on every reply
// origin (history, streamed, pulse, voice-style fallback). Clicking fetches
// /voice/replay/{id} and drives idle → loading → playing → idle; clicking
// again stops without a second fetch; a 204 flashes quietly.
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

  // Audio stub: replay.js creates ONE shared element inside the click
  // gesture; record it so the test can fire onended.
  window.__audios = [];
  window.Audio = class {
    constructor() { window.__audios.push(this); this.paused = true; }
    play() { this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
    removeAttribute() { this.src = ''; }
  };

  // fetch stub for /voice/replay/{id}: records calls, serves a canned
  // response per id from window.__replayResponses (default: 200 wav).
  window.__replayFetches = [];
  const realFetch = window.fetch.bind(window);
  window.__replayResponses = {};
  window.fetch = (url, opts) => {
    const m = /^\/voice\/replay\/(\d+)$/.exec(String(url));
    if (!m) return realFetch(url, opts);
    window.__replayFetches.push(String(url));
    const spec = window.__replayResponses[m[1]] || { status: 200 };
    const headers = spec.headers || {};
    return Promise.resolve({
      ok: spec.status >= 200 && spec.status < 300,
      status: spec.status,
      headers: { get: (h) => headers[h.toLowerCase()] || null },
      blob: async () => new Blob([new Uint8Array([82, 73, 70, 70])], { type: 'audio/wav' }),
      json: async () => ({ error: spec.error || 'nope' }),
    });
  };
};

const HISTORY = {
  type: 'history',
  messages: [
    { id: 201, role: 'user', text: 'read this back to me', timestamp: '2026-08-01T10:00:00Z', sender: 'Alex' },
    { id: 202, role: 'assistant', text: 'Of course.', timestamp: '2026-08-01T10:00:05Z', sender: 'Nova', model: 'claude-x' },
    { id: 203, role: 'assistant', text: 'A second reply.', timestamp: '2026-08-01T10:01:00Z', sender: 'Nova' },
  ],
};

(async () => {
  await new Promise(r => server.listen(8941, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const errors = [];

  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8941/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const out = await page.evaluate(async (HISTORY) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const o = {};
    const btns = () => document.querySelectorAll('.message-replay').length;

    // -------- Gating: no flag → no buttons, even with ids stamped --------
    __recv({ type: 'state', tts_replay_available: false });
    __recv(HISTORY);
    await sleep(50);
    o.gatedOff = { buttons: btns() };

    // -------- Enabling retroactively adds buttons (assistant-only) --------
    __recv({ type: 'state', tts_replay_available: true });
    await sleep(20);
    o.gatedOn = {
      buttons: btns(),
      onUser: document.querySelectorAll('.message.user .message-replay').length,
      on202: !!Chat.getMessageByTurn('h_202').querySelector('.message-replay'),
    };

    // -------- Live streamed reply: id arrives at response_complete --------
    __recv({ type: 'stream_start', timestamp: '2026-08-01T10:02:00Z', turn_id: 't_live1' });
    __recv({ type: 'stream_chunk', text: 'Streaming words.' });
    __recv({ type: 'response_complete', source: 'user', text: 'Streaming words.',
             model: 'claude-x', turn_id: 't_live1', message_id: 301 });
    __recv({ type: 'processing_complete' });
    await sleep(150);
    const live = Chat.getMessageByTurn('t_live1');
    o.streamed = {
      hasButton: !!live.querySelector('.message-replay'),
      messageId: live.dataset.messageId,
    };

    // -------- Pulse reply (non-streamed addMessage path) --------
    __recv({ type: 'response_complete', source: 'pulse', text: 'A pulse thought.',
             turn_id: 't_pulse1', message_id: 302 });
    await sleep(20);
    o.pulse = { hasButton: !!Chat.getMessageByTurn('t_pulse1').querySelector('.message-replay') };

    // -------- Voice-style reply: no open bubble, no turn_id --------
    __recv({ type: 'response_complete', source: 'user', text: 'Spoken reply.', message_id: 303 });
    await sleep(20);
    const voiceMsg = document.querySelector('.message.assistant[data-message-id="303"]');
    o.voice = { hasButton: !!(voiceMsg && voiceMsg.querySelector('.message-replay')) };

    // -------- Click: fetch → playing → ended → idle --------
    const btn = Chat.getMessageByTurn('h_202').querySelector('.message-replay');
    btn.click();
    await sleep(80);
    o.play = {
      fetched: window.__replayFetches.slice(),
      state: btn.dataset.state,
      audioLive: window.__audios.length === 1 && !window.__audios[0].paused,
    };
    window.__audios[0].onended();
    await sleep(20);
    o.play.idleAfterEnded = btn.dataset.state === 'idle';

    // -------- Click twice: second click stops, no second fetch --------
    btn.click();
    await sleep(80);
    btn.click();
    await sleep(20);
    o.stop = {
      state: btn.dataset.state,
      fetches: window.__replayFetches.length,   // 2 total (play + replay)
      paused: window.__audios[0].paused,
    };

    // -------- One at a time: starting B stops A --------
    const btnA = Chat.getMessageByTurn('h_202').querySelector('.message-replay');
    const btnB = Chat.getMessageByTurn('h_203').querySelector('.message-replay');
    btnA.click();
    await sleep(80);
    btnB.click();
    await sleep(80);
    o.oneAtATime = { a: btnA.dataset.state, b: btnB.dataset.state };
    btnB.click(); // quiesce

    // -------- 204: quiet flash, still idle, no crash --------
    window.__replayResponses['302'] = { status: 204 };
    const pulseBtn = Chat.getMessageByTurn('t_pulse1').querySelector('.message-replay');
    pulseBtn.click();
    await sleep(80);
    o.empty = {
      state: pulseBtn.dataset.state,
      flashed: pulseBtn.classList.contains('error'),
    };

    // -------- Disabling removes buttons and stops playback --------
    __recv({ type: 'state', tts_replay_available: false });
    await sleep(20);
    o.gatedOffAgain = { buttons: btns() };
    return o;
  }, HISTORY);

  await page.screenshot({ path: path.join(__dirname, 'replay_desktop.png') });
  await browser.close();
  server.close();

  const checks = {
    noButtonsWhenUnavailable: out.gatedOff.buttons === 0,
    retroactiveEnable: out.gatedOn.buttons === 2 && out.gatedOn.on202,
    neverOnUserMessages: out.gatedOn.onUser === 0,
    streamedReplyGetsButton: out.streamed.hasButton && out.streamed.messageId === '301',
    pulseReplyGetsButton: out.pulse.hasButton,
    voiceReplyGetsButton: out.voice.hasButton,
    clickFetchesRightUrl: out.play.fetched.length === 1 && out.play.fetched[0] === '/voice/replay/202',
    playsThenIdles: out.play.state === 'playing' && out.play.audioLive && out.play.idleAfterEnded,
    secondClickStops: out.stop.state === 'idle' && out.stop.fetches === 2 && out.stop.paused,
    oneAtATime: out.oneAtATime.a === 'idle' && out.oneAtATime.b === 'playing',
    emptyReplyFlashesQuietly: out.empty.state === 'idle' && out.empty.flashed,
    retroactiveDisable: out.gatedOffAgain.buttons === 0,
    noPageErrors: errors.length === 0,
  };

  console.log(JSON.stringify({ out, errors, checks }, null, 2));
  const ok = Object.values(checks).every(Boolean);
  console.log(ok ? 'REPLAY_OK' : 'REPLAY_FAIL');
  process.exit(ok ? 0 : 1);
})();
