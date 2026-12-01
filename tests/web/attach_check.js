// Attach (+) button: the tap-reachable half of file attachment. Covers the
// picker path end-to-end (button → hidden <input type="file"> → image slot or
// drawer upload → the outgoing chat payload), the answer an unsupported pick
// gets, re-picking the same file, and that drag-drop/paste still route through
// the same shared attachFile() after the refactor.
//
// Same harness as the other suites: interface/web served statically, real
// Connection/app wiring, a stubbed WebSocket. /api/upload is answered here so
// the upload path runs for real (FormData → fetch → preview → file_ref).
const { chromium } = require('playwright-core');
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..', 'interface', 'web');

// Filenames the fake /api/upload was asked to store, in order.
const uploads = [];

const server = http.createServer((req, res) => {
  if (req.method === 'POST' && req.url.split('?')[0] === '/api/upload') {
    const chunks = [];
    req.on('data', c => chunks.push(c));
    req.on('end', () => {
      const body = Buffer.concat(chunks).toString('latin1');
      const m = body.match(/filename="([^"]*)"/);
      const name = m ? m[1] : 'unknown';
      uploads.push(name);
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        ok: true, path: `recent_downloads/${name}`, name, size: 2048,
      }));
    });
    return;
  }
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

// The socket stays closed until the test opens it, so the pre-connect state of
// the button (disabled, like the composer) is observable.
const initStub = () => {
  window.marked = { setOptions: () => {}, parse: (t) => '<div class="md">' + t.replace(/</g, '&lt;') + '</div>' };
  window.hljs = { getLanguage: () => null, highlight: () => ({ value: '' }), highlightAuto: () => ({ value: '' }), highlightElement: () => {} };
  window.__sent = [];
  window.WebSocket = class {
    constructor() { window.__ws = this; }
    send(data) { window.__sent.push(JSON.parse(data)); }
    close() {}
  };
  window.__open = () => window.__ws.onopen && window.__ws.onopen();
  window.__recv = (obj) => window.__ws.onmessage({ data: JSON.stringify(obj) });
};

// 1x1 PNG — the picker path only needs a decodable image/* File.
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64');

(async () => {
  await new Promise(r => server.listen(8936, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const errors = [];
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8936/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const out = {};

  // -------- Before the socket opens: present, but not usable yet --------
  out.beforeConnect = await page.evaluate(() => {
    const btn = document.getElementById('attach-btn');
    const input = document.getElementById('file-input');
    return {
      exists: !!btn,
      disabled: btn.disabled,
      inputHidden: !!input && getComputedStyle(input).display === 'none',
      accept: input && input.accept,
    };
  });

  await page.evaluate(() => window.__open());
  await page.waitForTimeout(50);
  out.afterConnect = await page.evaluate(() => ({
    disabled: document.getElementById('attach-btn').disabled,
  }));

  // -------- Click → OS picker → a whitelisted document --------
  const fc = await Promise.all([
    page.waitForEvent('filechooser', { timeout: 5000 }),
    page.click('#attach-btn'),
  ]).then(([chooser]) => chooser).catch(() => null);
  out.picker = { opened: !!fc };
  if (fc) {
    await fc.setFiles({ name: 'notes.md', mimeType: 'text/markdown', buffer: Buffer.from('# hi') });
    await page.waitForTimeout(200);
  }
  out.docPicked = await page.evaluate(() => ({
    previewShown: !document.getElementById('file-preview').classList.contains('hidden'),
    text: document.getElementById('file-preview-text').textContent,
    // The control is cleared so the same file can be picked again.
    inputCleared: document.getElementById('file-input').value === '',
  }));

  // The attachment rides out with the next message.
  out.sentWithFile = await page.evaluate(async () => {
    const input = document.getElementById('chat-input');
    input.value = 'here it is';
    document.getElementById('send-btn').click();
    await new Promise(r => setTimeout(r, 50));
    const msg = window.__sent[window.__sent.length - 1];
    return {
      type: msg.type, file_ref: msg.file_ref,
      previewCleared: document.getElementById('file-preview').classList.contains('hidden'),
    };
  });

  // -------- Picking the same file again still uploads --------
  await page.setInputFiles('#file-input', { name: 'notes.md', mimeType: 'text/markdown', buffer: Buffer.from('# hi') });
  await page.waitForTimeout(200);
  out.repick = { uploads: uploads.slice() };

  // -------- An image goes to the inline image slot, not the drawer --------
  await page.setInputFiles('#file-input', { name: 'shot.png', mimeType: 'image/png', buffer: PNG });
  await page.waitForTimeout(200);
  out.imagePicked = await page.evaluate(async () => {
    const shown = !document.getElementById('image-preview').classList.contains('hidden');
    const text = document.getElementById('image-preview-text').textContent;
    document.getElementById('chat-input').value = 'look';
    document.getElementById('send-btn').click();
    await new Promise(r => setTimeout(r, 50));
    const msg = window.__sent[window.__sent.length - 1];
    return { shown, text, hasImage: !!msg.image, mediaType: msg.image_media_type };
  });

  // -------- A type we can't take gets an answer, not silence --------
  const uploadsBeforeBadPick = uploads.length;
  await page.setInputFiles('#file-input', { name: 'contract.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4') });
  await page.waitForTimeout(200);
  out.badPick = await page.evaluate(async () => {
    const text = document.getElementById('file-preview-text').textContent;
    document.getElementById('chat-input').value = 'and this';
    document.getElementById('send-btn').click();
    await new Promise(r => setTimeout(r, 50));
    const msg = window.__sent[window.__sent.length - 1];
    return { text, fileRef: msg.file_ref === undefined ? null : msg.file_ref };
  });
  out.badPick.uploadAttempted = uploads.length !== uploadsBeforeBadPick;

  // -------- Drop and paste still route through the same code --------
  out.drop = await page.evaluate(async () => {
    const dt = new DataTransfer();
    dt.items.add(new File(['plain text'], 'log.txt', { type: 'text/plain' }));
    const el = document.getElementById('chat-input');
    el.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }));
    await new Promise(r => setTimeout(r, 200));
    return { text: document.getElementById('file-preview-text').textContent };
  });

  out.paste = await page.evaluate(async () => {
    const dt = new DataTransfer();
    dt.items.add(new File([new Uint8Array([137, 80, 78, 71])], 'clip.png', { type: 'image/png' }));
    const el = document.getElementById('chat-input');
    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
    document.getElementById('image-preview-clear').click();
    el.dispatchEvent(ev);
    await new Promise(r => setTimeout(r, 150));
    return {
      shown: !document.getElementById('image-preview').classList.contains('hidden'),
      defaultPrevented: ev.defaultPrevented,
    };
  });

  // -------- While Nova is thinking, attaching is off with the composer --------
  out.processing = await page.evaluate(async () => {
    __recv({ type: 'processing_started' });
    await new Promise(r => setTimeout(r, 30));
    const during = document.getElementById('attach-btn').disabled;
    __recv({ type: 'processing_complete' });
    await new Promise(r => setTimeout(r, 30));
    return { during, after: document.getElementById('attach-btn').disabled };
  });

  await page.screenshot({ path: path.join(__dirname, 'attach_desktop.png') });

  // -------- Phone: the whole point. Visible, tappable, no overflow --------
  const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  phone.on('pageerror', e => errors.push(String(e)));
  await phone.addInitScript(initStub);
  await phone.goto('http://127.0.0.1:8936/', { waitUntil: 'load' });
  await phone.waitForTimeout(300);
  out.mobile = await phone.evaluate(() => {
    window.__open();
    const btn = document.getElementById('attach-btn');
    const b = btn.getBoundingClientRect();
    const input = document.getElementById('chat-input').getBoundingClientRect();
    const row = document.getElementById('input-row').getBoundingClientRect();
    return {
      visible: getComputedStyle(btn).display !== 'none' && b.width > 0,
      width: Math.round(b.width), height: Math.round(b.height),
      leftOfInput: b.right <= input.left + 1,
      insideRow: b.left >= row.left - 1 && b.right <= row.right + 1,
      inputRoomy: input.width > 150,
      noHorizOverflow: document.documentElement.scrollWidth <= window.innerWidth,
    };
  });
  await phone.screenshot({ path: path.join(__dirname, 'attach_mobile.png') });

  await browser.close();
  server.close();

  const checks = {
    buttonPresentAndInputHidden: out.beforeConnect.exists && out.beforeConnect.inputHidden,
    acceptsImagesAndWhitelist: out.beforeConnect.accept === 'image/*,.txt,.md,.json,.csv',
    disabledUntilConnected: out.beforeConnect.disabled && !out.afterConnect.disabled,
    clickOpensPicker: out.picker.opened,
    pickedDocUploads: uploads[0] === 'notes.md' && /notes\.md added to drawer/.test(out.docPicked.text),
    pickedDocRidesOut: out.sentWithFile.type === 'chat'
      && out.sentWithFile.file_ref === 'recent_downloads/notes.md'
      && out.sentWithFile.previewCleared,
    inputClearedForRepick: out.docPicked.inputCleared && out.repick.uploads.length === 2,
    pickedImageGoesToImageSlot: out.imagePicked.shown && out.imagePicked.hasImage
      && out.imagePicked.mediaType === 'image/png',
    unsupportedPickExplained: /isn't accepted/.test(out.badPick.text)
      && !out.badPick.uploadAttempted && out.badPick.fileRef === null,
    dropStillWorks: /log\.txt added to drawer/.test(out.drop.text),
    pasteStillWorks: out.paste.shown && out.paste.defaultPrevented,
    offWhileProcessing: out.processing.during && !out.processing.after,
    mobileReachable: out.mobile.visible && out.mobile.height >= 36 && out.mobile.width >= 36
      && out.mobile.leftOfInput && out.mobile.insideRow && out.mobile.inputRoomy,
    mobileNoHorizOverflow: out.mobile.noHorizOverflow,
    noPageErrors: errors.length === 0,
  };

  console.log(JSON.stringify({ out, uploads, errors, checks }, null, 2));
  const ok = Object.values(checks).every(Boolean);
  console.log(ok ? 'ATTACH_OK' : 'ATTACH_FAIL');
  process.exit(ok ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
