// Canvas E2E: open/replace/back/close, presence auto-collapse and
// user-choice precedence, calendar/reminder cards, pulse-source anchoring,
// and mobile overlay behavior. Same fake-WebSocket harness as cards_check.
//
// Also covers the document substrate: documents render into a shadow root
// with the document stylesheet adopted, markdown lead-in labels get tagged,
// and the wide toggle persists. Those assertions reach through
// `.shadowRoot` deliberately — that boundary is the contract, so a test
// that only queried the light DOM would pass on a broken renderer.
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
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript',
                  '.woff2': 'font/woff2' };
  res.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream' });
  res.end(fs.readFileSync(file));
});

const initStub = () => {
  // Enough of a markdown parser to exercise what the canvas renderer post-
  // processes: headings, paragraphs, bold (which the lead-in pass keys off),
  // and — critically — RAW HTML PASSED THROUGH VERBATIM.
  //
  // That last part is not a convenience. Real marked ships with no sanitizer
  // and passes <script> straight to the caller; a stub that escaped HTML
  // would make every sanitizer assertion below pass for the wrong reason,
  // testing the stub instead of the code. Blocks starting with '<' are
  // emitted untouched, exactly as marked does.
  window.marked = {
    setOptions: () => {},
    parse: (t) => String(t).split(/\n{2,}/).map(block => {
      const b = block.trim();
      if (!b) return '';
      if (b.startsWith('<')) return b;                 // raw HTML, verbatim
      if (b.startsWith('# ')) return '<h1>' + b.slice(2) + '</h1>';
      if (b.startsWith('## ')) return '<h2>' + b.slice(3) + '</h2>';
      if (b.startsWith('### ')) return '<h3>' + b.slice(4) + '</h3>';
      // `breaks: true`, like the real config: single newlines become <br>,
      // which is what puts several label lines in one paragraph.
      return '<p>' + b.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
                      .replace(/\n/g, '<br>') + '</p>';
    }).join('\n')
  };
  window.hljs = { getLanguage: () => null, highlight: () => ({value:''}), highlightAuto: () => ({value:''}), highlightElement: () => {} };
  window.WebSocket = class {
    constructor() { window.__ws = this; setTimeout(() => this.onopen && this.onopen(), 0); }
    send() {} close() {}
  };
  window.__recv = (obj) => window.__ws.onmessage({ data: JSON.stringify(obj) });
};

(async () => {
  await new Promise(r => server.listen(8933, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });

  // ---------------- Desktop scenario ----------------
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 },
                                       acceptDownloads: true });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(initStub);
  await page.goto('http://127.0.0.1:8933/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const r = await page.evaluate(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    const panel = () => document.getElementById('canvas-panel');
    const presence = () => document.getElementById('presence-panel');

    out.initiallyHidden = panel().classList.contains('hidden');

    // Document 1 arrives mid-turn. The body exercises the lead-in label
    // pass in both markdown spellings — colon inside the bold and colon
    // after it — plus a paragraph whose bold opener is too long to be a
    // label, which must be left alone.
    __recv({ type: 'processing_started', source: 'user', turn_id: 't_c1' });
    __recv({ type: 'stream_start', timestamp: new Date().toISOString(), turn_id: 't_c1' });
    __recv({ type: 'tool_display', turn_id: 't_c1', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Garden Plan', content:
        '# Plan\n\nRaised beds first.\n\n**Soil:** compost and leaf mould.\n\n'
        + '**Water**: drip line along the north edge.\n\n'
        + '**This opening clause is far too long to be read as a label:** and so it stays bold.\n\n'
        // A <br>-separated label block: the header shape of a report. Every
        // line must get the label treatment, not just the first.
        + '**Bed:** north wall\n**Aspect:** full sun\n\n'
        // Bold mid-sentence is not a label and must be left alone.
        + 'The **compost heap:** sits behind the shed.' }}});
    __recv({ type: 'response_complete', source: 'user', text: 'Plan is on the canvas.', turn_id: 't_c1' });
    __recv({ type: 'processing_complete' });
    await sleep(60);

    // The document lives behind a shadow boundary now; reach through it.
    const host = () => document.querySelector('#canvas-content .canvas-doc-host');
    const docRoot = () => (host() && host().shadowRoot) || null;

    const leadIns = docRoot()
      ? [...docRoot().querySelectorAll('.doc .doc-lead-in')].map(e => e.textContent) : [];
    // The colon is removed by the tagging pass — the visual break replaces it.
    const paraText = docRoot()
      ? [...docRoot().querySelectorAll('.doc p')].map(e => e.textContent.trim()) : [];

    out.doc1 = {
      open: !panel().classList.contains('hidden') && !panel().classList.contains('collapsed'),
      title: document.getElementById('canvas-title').textContent,
      hasContent: !!(docRoot() && docRoot().querySelector('.doc h1')),
      backHidden: document.getElementById('canvas-back').classList.contains('hidden'),
      presenceAutoCollapsed: presence().classList.contains('collapsed'),
    };

    out.shadow = {
      // Styles are adopted (or inlined, on engines without constructable
      // sheets) — either way the document must not be naked.
      styled: !!docRoot()
        && (docRoot().adoptedStyleSheets.length > 0
            || docRoot().querySelectorAll('style').length > 0),
      // The document stylesheet must NOT have leaked into the app.
      noLeak: getComputedStyle(document.body).fontFamily.indexOf('Source Serif') === -1,
      // Theme tokens cross the boundary: the document inherits the app's
      // primary text color rather than falling back to black.
      inheritsTokens: !!docRoot()
        && getComputedStyle(docRoot().querySelector('.doc')).color
           === getComputedStyle(document.body).color,
    };

    out.leadIns = {
      tagged: leadIns,        // expect ['Soil','Water','Bed','Aspect']
      colonStripped: paraText.some(t => t.startsWith('Soil compost')),
      longBoldLeftAlone: paraText.some(t => t.startsWith('This opening clause is far too long')),
      // Bold that does not open a line is ordinary emphasis, not a label.
      midSentenceLeftAlone: paraText.some(t => t.indexOf('The compost heap: sits') === 0),
    };

    // Wide toggle: class lands on both the panel and the shadow host (the
    // stylesheet reads it via :host(.wide)) and survives a re-render.
    document.getElementById('canvas-wide').click();
    out.wide = {
      panel: panel().classList.contains('wide'),
      hostTagged: !!host() && host().classList.contains('wide'),
      persisted: localStorage.getItem('pattern-canvas-width') === 'wide',
    };
    document.getElementById('canvas-wide').click();
    out.wideOff = {
      panel: !panel().classList.contains('wide'),
      persisted: localStorage.getItem('pattern-canvas-width') === 'default',
    };

    // Document 2 replaces it; back appears
    __recv({ type: 'tool_display', turn_id: 't_c2', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Soil Notes', content: 'Compost ratios...' }}});
    await sleep(10);
    out.doc2 = {
      title: document.getElementById('canvas-title').textContent,
      backVisible: !document.getElementById('canvas-back').classList.contains('hidden'),
    };

    // Back returns to doc 1; forward appears and returns to doc 2
    document.getElementById('canvas-back').click();
    out.afterBack = {
      title: document.getElementById('canvas-title').textContent,
      backHidden: document.getElementById('canvas-back').classList.contains('hidden'),
      forwardVisible: !document.getElementById('canvas-forward').classList.contains('hidden'),
    };
    document.getElementById('canvas-forward').click();
    out.afterForward = {
      title: document.getElementById('canvas-title').textContent,
      forwardHidden: document.getElementById('canvas-forward').classList.contains('hidden'),
      backVisible: !document.getElementById('canvas-back').classList.contains('hidden'),
    };
    document.getElementById('canvas-back').click(); // back on doc 1 for the rest

    // Collapse -> header button appears, presence restored
    document.getElementById('canvas-collapse').click();
    out.collapsed = {
      railState: panel().classList.contains('collapsed'),
      headerBtnVisible: !document.getElementById('canvas-expand').classList.contains('hidden'),
      presenceRestored: !presence().classList.contains('collapsed'),
    };

    // Header button reopens; presence steps aside again
    document.getElementById('canvas-expand').click();
    out.reopened = {
      open: !panel().classList.contains('collapsed'),
      presenceAutoCollapsed: presence().classList.contains('collapsed'),
    };

    // User expands presence manually while canvas open — user choice wins:
    document.getElementById('presence-panel-expand').click();
    out.userExpandWins = !presence().classList.contains('collapsed');

    // Close = put away, not destroy: pane hides, the header button stays as
    // the way back in, and reopening shows the same document.
    document.getElementById('canvas-close').click();
    out.closed = {
      hidden: panel().classList.contains('hidden'),
      reopenBtnVisible: !document.getElementById('canvas-expand').classList.contains('hidden'),
      presenceStillExpanded: !presence().classList.contains('collapsed'),
    };
    document.getElementById('canvas-expand').click();
    out.reopenedAfterClose = {
      open: !panel().classList.contains('hidden') && !panel().classList.contains('collapsed'),
      sameDoc: document.getElementById('canvas-title').textContent === 'Garden Plan',
    };
    document.getElementById('canvas-close').click(); // put away again for the pulse test

    // Calendar + reminder cards on a PULSE-source turn (non-streamed anchor)
    __recv({ type: 'processing_started', source: 'pulse', turn_id: 't_p1' });
    __recv({ type: 'tool_display', turn_id: 't_p1', payload: {
      view: 'calendar_events', version: 1, surface: 'card',
      data: { range_label: 'this week', items: [
        { title: 'Dentist', start: '2026-08-03T14:00:00', end: '', location: 'Downtown', recurring: false },
        { title: 'Standup', start: '2026-08-04T09:00:00', end: '', location: null, recurring: true },
      ]}}});
    __recv({ type: 'tool_display', turn_id: 't_p1', payload: {
      view: 'reminders', version: 1, surface: 'card',
      data: { items: [
        { id: 3, text: 'water the plants', when: 'due in 2 hours', status: 'pending' },
        { id: 9, text: 'call the vet', when: 'set 2 days ago', status: 'due' },
      ]}}});
    __recv({ type: 'response_complete', source: 'pulse', text: 'Checked the week.', turn_id: 't_p1', model: 'claude-x' });
    __recv({ type: 'processing_complete' });
    await sleep(30);

    const pulseMsg = Chat.getMessageByTurn('t_p1');
    out.pulseCards = {
      anchored: !!pulseMsg,
      calendarItems: pulseMsg ? pulseMsg.querySelectorAll('.calendar-card-item').length : -1,
      reminderItems: pulseMsg ? pulseMsg.querySelectorAll('.reminder-card-item').length : -1,
      dueHighlighted: pulseMsg ? pulseMsg.querySelectorAll('.reminder-card-item.due').length : -1,
      canvasStayedClosed: panel().classList.contains('hidden'),
    };
    // ---- Sanitizer ----
    // The threat model is laundering, not authorship: a document assembled
    // from web-fetched content can carry markup Nova never really wrote.
    // Everything below is asserted on the RENDERED document, so a pass means
    // the payload could not have acted even if it reached a live DOM.
    window.__scriptRan = false;
    __recv({ type: 'tool_display', turn_id: 't_sec', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Hostile', mode: 'book', content:
          '<script>window.__scriptRan = true;<\/script>\n\n'
        + '<p onclick="window.__scriptRan = true" onerror="window.__scriptRan = true">handler</p>\n\n'
        + '<a href="javascript:window.__scriptRan = true">bad link</a>\n\n'
        + '<a href="https://example.com/ok">good link</a>\n\n'
        + '<iframe src="https://example.com"></iframe>\n\n'
        + '<img src="https://example.com/x.png" alt="a stadium">\n\n'
        + '<style>@import url("https://example.com/x.css"); .doc { color: red; }<\/style>\n\n'
        + '<form><input value="x"><button>go</button></form>\n\n'
        + 'Surviving prose.' }}});
    await sleep(60);

    const sec = docRoot();
    out.sanitize = {
      scriptNeverRan: window.__scriptRan === false,
      noScriptEl: sec.querySelectorAll('script').length === 0,
      noIframe: sec.querySelectorAll('iframe').length === 0,
      noForm: sec.querySelectorAll('form, input, button').length === 0,
      noHandlerAttrs: [...sec.querySelectorAll('*')]
        .every(el => ![...el.attributes].some(a => a.name.toLowerCase().startsWith('on'))),
      // A javascript: link loses its href; a real one keeps it.
      jsHrefStripped: !!sec.querySelector('a:not([href])'),
      safeHrefKept: !!sec.querySelector('a[href="https://example.com/ok"]'),
      // Images aren't supported yet — the alt text stands in for them so the
      // document still says what was meant to be there.
      imgReplacedByAlt: (sec.querySelector('.doc-image-omitted') || {}).textContent === 'a stadium',
      // Authored <style> is allowed on purpose (it is the point of letting
      // the AI design) but must not be able to phone home.
      styleKept: sec.querySelectorAll('style').length === 1,
      importStripped: sec.querySelector('style')
        && sec.querySelector('style').textContent.indexOf('@import') === -1,
      // Nothing above cost the reader the actual document.
      proseSurvived: sec.textContent.indexOf('Surviving prose.') !== -1,
    };

    // ---- Authored CSS actually wins ----
    // A shadow root orders its own <style> elements FIRST and
    // adoptedStyleSheets LAST, so an adopted base sheet beats authored CSS at
    // equal specificity by default. The base is wrapped in a cascade layer to
    // invert that — otherwise "you may write a <style> block" is a half-truth
    // and Nova can only add rules, never override ours.
    //
    // The collision has to be REAL, and getting it right took three tries —
    // both earlier versions passed with the layer removed, which is the only
    // reason they were caught:
    //   1. `color` proved nothing: the base never sets color on p, so the
    //      authored rule won by default rather than by cascade.
    //   2. A single paragraph proved nothing either: it matched
    //      `.doc > p:last-child { margin-bottom: 0 }`, so the 0 being
    //      measured came from the base, not from the author.
    // Hence TWO paragraphs, asserting on the first, against `margin` — a
    // property the base sets on `.doc p` at identical specificity.
    __recv({ type: 'tool_display', turn_id: 't_css', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Authored CSS', mode: 'book', content:
          '<style>.doc p { margin: 0px; }<\/style>\n\nFirst para.\n\nSecond para.' }}});
    await sleep(50);
    const cssRoot = docRoot();
    const firstP = cssRoot.querySelectorAll('.doc p')[0];
    out.authoredCss = {
      // Base gives a non-last paragraph margin-bottom: var(--doc-rhythm)
      // (24px). If the authored rule wins, it is 0.
      overridesBase: getComputedStyle(firstP).marginBottom === '0px',
      // ...and the base is still doing its job for everything untouched.
      baseStillApplies:
        getComputedStyle(cssRoot.querySelector('.doc')).fontFamily
          .indexOf('Source Serif') !== -1,
    };

    // ---- Components and mode ----
    const COMPONENTS =
        '<callout>\n\nThe thing that matters.\n\n</callout>\n\n'
      + '<stat-row>\n\n<stat value="30" label="goals conceded" note="in 17 matches"></stat>\n'
      + '<stat value="3W-3D-11L" label="record"></stat>\n\n</stat-row>\n\n'
      + '<aside>\n\nA margin note.\n\n</aside>\n\nBody text.';

    __recv({ type: 'tool_display', turn_id: 't_book', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Book', mode: 'book', content: COMPONENTS }}});
    await sleep(40);
    const bk = docRoot();
    out.book = {
      isBook: !!bk.querySelector('.doc--book'),
      callout: bk.querySelectorAll('.doc-callout').length === 1,
      // Book mode gets callouts and nothing else — but stats and asides are
      // DEMOTED, never dropped: choosing the quieter mode must not lose text.
      statsDemoted: bk.querySelectorAll('.doc-stat-row.doc-demoted').length === 1,
      asideDemoted: bk.querySelectorAll('.doc-aside.doc-demoted').length === 1,
      statTextKept: bk.textContent.indexOf('goals conceded') !== -1,
      asideTextKept: bk.textContent.indexOf('A margin note.') !== -1,
      // Both stats survived being hoisted out of the <p> marked wrapped them in.
      bothStats: bk.querySelectorAll('.doc-stat').length === 2,
      valueKept: bk.textContent.indexOf('3W-3D-11L') !== -1,
    };

    __recv({ type: 'tool_display', turn_id: 't_mag', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Magazine', mode: 'magazine', content: COMPONENTS }}});
    await sleep(40);
    const mg = docRoot();
    out.magazine = {
      isMagazine: !!mg.querySelector('.doc--magazine'),
      nothingDemoted: mg.querySelectorAll('.doc-demoted').length === 0,
      // Same DOM as book mode — only CSS differs. That identity is what makes
      // degradation (phone, print, archive) work with no separate layout.
      sameStatCount: mg.querySelectorAll('.doc-stat').length === 2,
      statAtDisplayScale:
        parseFloat(getComputedStyle(mg.querySelector('.doc-stat-value')).fontSize) > 30,
    };

    // Newspaper mode: the edition arrangement (docs/reference/NEWSPAPER.md).
    // Same DOM contract as the other modes — rich blocks stay live like
    // magazine — plus the mode's own grammar: masthead flag, agate folio,
    // square corners, and a generated end-mark so every edition concludes.
    __recv({ type: 'tool_display', turn_id: 't_np', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Newspaper', mode: 'newspaper', content:
        '# The Masthead\n\nWednesday, August 6, 2026 · No. 1\n\n'
        + '## First Section\n\n' + COMPONENTS
        + '\n\n<section class="np-colophon">\n\nAuctions run on your attention: 0.\n\n</section>' }}});
    await sleep(40);
    const np = docRoot();
    const npDoc = np.querySelector('.doc--newspaper');
    const npH1 = np.querySelector('h1');
    const npFolio = np.querySelector('h1 + p');
    out.newspaper = {
      isNewspaper: !!npDoc,
      // Rich blocks live, as in magazine — the ticker is a stat-row's home.
      nothingDemoted: np.querySelectorAll('.doc-demoted').length === 0,
      sameStatCount: np.querySelectorAll('.doc-stat').length === 2,
      mastheadCentered: getComputedStyle(npH1).textAlign === 'center',
      mastheadFlagged: getComputedStyle(npH1).borderBottomStyle === 'double',
      folioAgate: getComputedStyle(npFolio).textTransform === 'uppercase',
      calloutSquare:
        getComputedStyle(np.querySelector('.doc-callout')).borderRadius === '0px',
      colophonMono: /mono/i.test(
        getComputedStyle(np.querySelector('.np-colophon')).fontFamily),
      endMark: getComputedStyle(npDoc, '::after').content.indexOf('∎') !== -1,
    };


    // Personal insert (Newspaper PR 8): an insert payload overlays the
    // standing document rather than replacing it — appended inside the doc
    // element (so it precedes the generated end-mark), labeled, with its
    // own wrapper classes stripped so it can't nest a second arrangement.
    // A new main document drops it. (The server filters by viewer; by the
    // time a payload reaches this code it is always the viewer's own.)
    __recv({ type: 'tool_display', turn_id: 't_ins', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'The Record — For Alex', mode: 'newspaper',
              insert_for: 'alex',
              content: '## Yours\n\nAn item matched to your standing interest.' }}});
    await sleep(40);
    const withIns = docRoot();
    const insRegion = withIns.querySelector('.np-insert');
    out.insert = {
      mainDocKept: withIns.querySelector('h1')
        && withIns.querySelector('h1').textContent === 'The Masthead',
      regionAppended: !!insRegion,
      insideDoc: !!withIns.querySelector('.doc .np-insert'),
      labeled: insRegion && insRegion.querySelector('.np-insert-label')
        .textContent === 'The Record — For Alex',
      bodyDeclassed: insRegion
        && insRegion.querySelector('.np-insert-body')
        && !insRegion.querySelector('.np-insert-body.doc'),
      contentRendered: insRegion
        && insRegion.textContent.indexOf('standing interest') !== -1,
    };

    __recv({ type: 'tool_display', turn_id: 't_after_ins', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Fresh Doc', mode: 'book', content: '# Fresh\n\nNew day.' }}});
    await sleep(40);
    out.insertCleared = {
      newDocShown: docRoot().querySelector('h1').textContent === 'Fresh',
      insertGone: !docRoot().querySelector('.np-insert'),
    };

    // Headline hierarchy (the 70s newsroom pass): a page is scannable
    // because its headlines are NOT all one size. With two dozen stories a
    // flat run is a wall, so the lead must actually dominate — assert the
    // sizes are ordered, not merely present.
    __recv({ type: 'tool_display', turn_id: 't_np2', payload: {
      view: 'document', version: 2, surface: 'canvas',
      data: { title: 'Hierarchy', mode: 'newspaper', content:
        '# The Record\n\nThursday, August 7, 2026 · No. 3\n\n'
        + '<section class="np-lead">\n\n<p class="np-kicker">Media consolidation</p>\n\n'
        + '### The lead headline owns the page\n\n'
        + '<p class="np-deck">And the deck finishes the thought it started.</p>\n\n'
        + '<p><span class="np-dateline">Springfield —</span> The story opens here.</p>\n\n'
        + '</section>\n\n'
        + '<section class="np-major">\n\n### A second-tier headline\n\n<p>Body.</p>\n\n</section>\n\n'
        + '### An ordinary headline\n\n<p>Body.</p>\n\n'
        + '<div class="np-briefs">\n\n### A brief\n\n<p>One line.</p>\n\n### Another brief\n\n<p>One line.</p>\n\n</div>' }}});
    await sleep(40);
    const np2 = docRoot();
    const px = (el) => parseFloat(getComputedStyle(el).fontSize);
    const leadH = np2.querySelector('.np-lead h3');
    const majorH = np2.querySelector('.np-major h3');
    const plainH = [...np2.querySelectorAll('h3')].find(
      (h) => !h.closest('.np-lead') && !h.closest('.np-major')
              && !h.closest('.np-briefs'));
    const briefH = np2.querySelector('.np-briefs h3');
    out.hierarchy = {
      leadBeatsMajor: px(leadH) > px(majorH),
      majorBeatsPlain: px(majorH) > px(plainH),
      plainBeatsBrief: px(plainH) > px(briefH),
      leadIsCentred: getComputedStyle(leadH).textAlign === 'center',
      leadRuledOff: getComputedStyle(
        np2.querySelector('.np-lead')).borderBottomStyle === 'double',
      kickerCaps: getComputedStyle(
        np2.querySelector('.np-kicker')).textTransform === 'uppercase',
      deckItalic: getComputedStyle(
        np2.querySelector('.np-deck')).fontStyle === 'italic',
      datelineCaps: getComputedStyle(
        np2.querySelector('.np-dateline')).textTransform === 'uppercase',
      briefsRuled: getComputedStyle(
        np2.querySelectorAll('.np-briefs h3')[1]).borderTopStyle === 'solid',
      // Degradation contract: the same DOM in book mode is still readable
      // prose — no hierarchy class may depend on the newspaper stylesheet
      // to avoid being invisible.
      hierarchyIsPlainDom: !!leadH && !!majorH && !!briefH,
    };

    // An unknown mode, and a v1 payload with no mode at all, both normalize
    // to book rather than erroring or rendering unstyled.
    __recv({ type: 'tool_display', turn_id: 't_v1', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Legacy', content: '# Old\n\nNo mode field.' }}});
    await sleep(30);
    out.v1Compat = {
      renders: !!docRoot().querySelector('.doc h1'),
      normalizedToBook: !!docRoot().querySelector('.doc--book'),
    };

    return out;
  });
  await page.screenshot({ path: require('path').join(__dirname, 'canvas_desktop.png') });

  // Reopen a doc for the visual screenshot
  await page.evaluate(() => {
    __recv({ type: 'tool_display', turn_id: 't_c9', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Garden Plan', content: '# Plan\n\nRaised beds first, then soil, then irrigation.' }}});
  });
  await page.waitForTimeout(100);
  await page.screenshot({ path: require('path').join(__dirname, 'canvas_open.png') });

  // ---------------- Download scenario ----------------
  // The header's download button serializes the RENDERED document — the
  // sanitized shadow DOM, never the raw payload — into one self-contained
  // HTML file: base stylesheets inlined with :host rewritten onto the
  // wrapper, the active theme's tokens snapshotted into :root, and the
  // vendored document face embedded as a data URI. 'Garden Plan' (v1, so
  // normalized to book) is still on the canvas from the screenshot above.
  const [ dl ] = await Promise.all([
    page.waitForEvent('download'),
    page.click('#canvas-download'),
  ]);
  const dlHtml = fs.readFileSync(await dl.path(), 'utf8');
  const d = {
    filename: dl.suggestedFilename(),
    renderedDoc: dlHtml.indexOf('class="doc doc--book"') !== -1,
    contentKept: dlHtml.indexOf('Raised beds first') !== -1,
    tokensSnapshotted: dlHtml.indexOf('--text-primary:') !== -1,
    baseCssInlined: dlHtml.indexOf('--doc-measure') !== -1,
    dehosted: dlHtml.indexOf('.canvas-doc-host') !== -1
      && dlHtml.indexOf(':host') === -1,
    fontEmbedded: dlHtml.indexOf('data:font/woff2;base64,') !== -1,
    noScript: dlHtml.indexOf('<script') === -1,
  };

  // ---------------- Mobile scenario ----------------
  const mob = await browser.newPage({ viewport: { width: 390, height: 844 } });
  mob.on('pageerror', e => errors.push('mobile: ' + String(e)));
  await mob.addInitScript(initStub);
  // Wide mode is per-browser, so a phone can inherit it from a desktop
  // session on the same profile. It must not survive as a literal width
  // here: the mobile overlay is the whole screen, and `.canvas-panel.wide`
  // outranks the mobile rule on specificity unless that rule names it.
  await mob.addInitScript(() => localStorage.setItem('pattern-canvas-width', 'wide'));
  await mob.goto('http://127.0.0.1:8933/', { waitUntil: 'load' });
  await mob.waitForTimeout(300);
  // The mobile contract: a live document never auto-opens (the
  // full-screen overlay would hijack a voice conversation); it lands
  // "available" behind the badged header button and opens on tap.
  const m = await mob.evaluate(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    __recv({ type: 'tool_display', turn_id: 't_m1', payload: {
      view: 'document', version: 1, surface: 'canvas',
      data: { title: 'Mobile Doc', content: 'Hello phone.' }}});
    await sleep(30);
    const panel = document.getElementById('canvas-panel');
    const btn = document.getElementById('canvas-expand');
    const notOpen = getComputedStyle(panel).display === 'none';
    const badged = btn.classList.contains('has-new');
    btn.click();
    await sleep(30);
    const rect = panel.getBoundingClientRect();
    const fullscreen = getComputedStyle(panel).display !== 'none'
      && rect.width >= window.innerWidth - 1 && rect.height >= window.innerHeight - 1;
    const wideStillFullscreen = panel.classList.contains('wide')
      && rect.width >= window.innerWidth - 1;
    document.getElementById('canvas-close').click();
    return { notOpen, badged, fullscreen, wideStillFullscreen,
             closedHidden: panel.classList.contains('hidden') };
  });
  await browser.close();
  server.close();

  console.log(JSON.stringify({ desktop: r, download: d, mobile: m }, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');

  const ok = r.initiallyHidden
    && r.doc1.open && r.doc1.title === 'Garden Plan' && r.doc1.hasContent && r.doc1.backHidden && r.doc1.presenceAutoCollapsed
    && r.shadow.styled && r.shadow.noLeak && r.shadow.inheritsTokens
    && r.leadIns.tagged.join(',') === 'Soil,Water,Bed,Aspect'
    && r.leadIns.colonStripped && r.leadIns.longBoldLeftAlone
    && r.leadIns.midSentenceLeftAlone
    && Object.values(r.sanitize).every(Boolean)
    && Object.values(r.authoredCss).every(Boolean)
    && Object.values(r.book).every(Boolean)
    && Object.values(r.magazine).every(Boolean)
    && Object.values(r.newspaper).every(Boolean)
    && Object.values(r.hierarchy).every(Boolean)
    && Object.values(r.insert).every(Boolean)
    && Object.values(r.insertCleared).every(Boolean)
    && Object.values(r.v1Compat).every(Boolean)
    && r.wide.panel && r.wide.hostTagged && r.wide.persisted
    && r.wideOff.panel && r.wideOff.persisted
    && r.doc2.title === 'Soil Notes' && r.doc2.backVisible
    && r.afterBack.title === 'Garden Plan' && r.afterBack.backHidden && r.afterBack.forwardVisible
    && r.afterForward.title === 'Soil Notes' && r.afterForward.forwardHidden && r.afterForward.backVisible
    && r.collapsed.railState && r.collapsed.headerBtnVisible && r.collapsed.presenceRestored
    && r.reopened.open && r.reopened.presenceAutoCollapsed
    && r.userExpandWins
    && r.closed.hidden && r.closed.reopenBtnVisible && r.closed.presenceStillExpanded
    && r.reopenedAfterClose.open && r.reopenedAfterClose.sameDoc
    && r.pulseCards.anchored && r.pulseCards.calendarItems === 2 && r.pulseCards.reminderItems === 2
    && r.pulseCards.dueHighlighted === 1 && r.pulseCards.canvasStayedClosed
    && d.filename === 'garden-plan.html'
    && d.renderedDoc && d.contentKept && d.tokensSnapshotted && d.baseCssInlined
    && d.dehosted && d.fontEmbedded && d.noScript
    && m.notOpen && m.badged && m.fullscreen && m.wideStillFullscreen && m.closedHidden
    && errors.length === 0;
  console.log(ok ? 'CANVAS_E2E_OK' : 'CANVAS_E2E_FAIL');
  process.exit(ok ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
