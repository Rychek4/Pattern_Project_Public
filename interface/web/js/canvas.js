/**
 * Pattern Project - Canvas Pane
 *
 * Side workspace for substantial output: canvas-surface tool_display
 * payloads (today just the 'document' view, fed by the present_document
 * tool) render here instead of inline in chat. One document at a time,
 * with session-scoped back/forward stacks; the most recent document also
 * survives reload via history replay.
 *
 * The pane has three tabs: Document (this module's renderers), Desk (the
 * owner's own work in hand, rendered by desk.js) and The Shelf (the
 * standing inventory). This module owns the tab strip and which tab shows.
 *
 * Pane states: hidden (no content ever, display:none) → open → collapsed
 * (width-0 rail) / put away (close). Collapse and close both keep the
 * document and its navigation history and both leave the header canvas
 * button as the way back in — close is "put it away", never "destroy":
 * the document is persistent room state, so a dead-end close would just
 * force a page reload to get it back.
 *
 * On open the presence panel is asked to step aside transiently
 * (Presence.autoCollapse/autoRestore) so mid-width screens aren't cramped;
 * the user's own panel choice always wins over the automatic one.
 *
 * Documents render inside a SHADOW ROOT, not in the page. See _renderDocument
 * and css/canvas-document.css for why; the short version is that a document
 * deserves its own typography, and a shadow root is what lets it have one
 * without a class-prefix war against the app's own stylesheet. Theme custom
 * properties inherit through the boundary, so the light/dark toggle keeps
 * working inside a document with no extra machinery.
 */

const Canvas = (() => {
    const _panel    = () => document.getElementById('canvas-panel');
    const _titleEl  = () => document.getElementById('canvas-title');
    const _content  = () => document.getElementById('canvas-content');
    const _backBtn  = () => document.getElementById('canvas-back');
    const _fwdBtn   = () => document.getElementById('canvas-forward');
    const _wideBtn  = () => document.getElementById('canvas-wide');
    const _headerExpandBtn = () => document.getElementById('canvas-expand');
    const _shelfEl  = () => document.getElementById('canvas-shelf');
    const _docTab   = () => document.getElementById('canvas-tab-document');
    const _shelfTab = () => document.getElementById('canvas-tab-shelf');
    const _deskEl   = () => document.getElementById('canvas-desk');
    const _deskTab  = () => document.getElementById('canvas-tab-desk');

    let _current = null;    // payload currently displayed
    const _stack = [];      // older payloads (session only, oldest first)
    const _fwdStack = [];   // payloads backed away from (browser semantics:
                            // a NEW document truncates forward history)
    let _host = null;       // shadow host of the document currently rendered
    let _insert = null;     // this viewer's personal insert (Newspaper Mode);
                            // server-filtered — only ever our own
    let _shelfItems = [];   // the Shelf: standing inventory from shelf_state
    let _shelfSeen = false; // any shelf_state yet? Until then there is no
                            // Shelf tab at all: the server sends the shelf
                            // only to viewers allowed to see it
                            // (config.SHELF_VISIBILITY), and a tab that
                            // would always be empty is a tell, not a feature.
    let _deskSeen = false;  // any desk_state yet? Same rule as the shelf: the
                            // server sends the Desk only to its owner (the
                            // admin), so no desk_state means no tab.
    let _userPickedTab = false; // the user clicked a tab this page load;
                                // after that, arrivals never switch tabs
                                // for them (a new document still does)
    let _tab = 'document';  // which tab the pane shows: 'document' | 'desk' | 'shelf'
    const _hasShelf = () => _shelfItems.length > 0;
    // An empty Desk is still a place to paste into, so it counts as content
    // the moment it has been sent; an empty Shelf does not.
    const _hasContent = () => Boolean(_current) || _hasShelf() || _deskSeen;

    const WIDE_KEY = 'pattern-canvas-width';

    // Mobile = the canvas renders as a full-screen overlay (style.css), and
    // mobile is the primary voice surface — so the canvas must NEVER open
    // itself there: a pulse presenting a document mid-voice-conversation
    // would hijack the whole screen. On mobile, new content lands in the
    // "available" state instead: loaded, collapsed, reachable through the
    // header canvas button (badged when the content is new).
    function _isMobile() {
        return window.matchMedia('(max-width: 768px)').matches;
    }

    function _onToolDisplay(msg) {
        const payload = msg.payload;
        if (!payload || !payload.view) return;
        // Only payloads with a canvas renderer belong here; everything else
        // is cards.js territory (or silently dropped by both — by design).
        if (!Views.resolve(payload.view, payload.version, 'canvas')) return;

        // A personal insert (Newspaper Mode) overlays the standing document
        // rather than replacing it. The server already filtered by viewer —
        // an insert arriving here is OURS. It attaches to the document that
        // is current when it arrives; navigating away drops it.
        const data = payload.data || {};
        if (data.insert_for) {
            _insert = payload;
            _render();
            if (_isMobile()) _makeAvailable(true);
            else _open();
            return;
        }

        if (_current) _stack.push(_current);
        _fwdStack.length = 0;
        _current = payload;
        _insert = null;   // an insert never rides a newer document
        _render();
        _selectTab('document');   // a new document is the news, whatever tab was up
        if (_isMobile()) _makeAvailable(true);
        else _open();
    }

    /**
     * Restore the room's standing canvas document, sent by the server on
     * connect (after history). Server-side it's the newest canvas
     * attachment in the database — independent of the history replay
     * window, so the header button can offer the document even on a fresh
     * login whose transcript no longer shows the presenting turn.
     * `recent` means that turn IS in the replayed window: only then does
     * desktop auto-open (canvas matches the visible transcript); older
     * documents — and everything on mobile — wait behind the header
     * button, unbadged: a restored document is furniture, not news.
     */
    let _stateDone = false;

    function _onCanvasState(msg) {
        // Once per page load (matching Chat/Cards): a reconnect's re-send
        // must not resurrect a canvas the user closed mid-session.
        if (_stateDone) return;
        _stateDone = true;
        if (_current) return; // never clobber live content
        const payload = msg.payload;
        if (!payload || !payload.view) return;
        if (!Views.resolve(payload.view, payload.version, 'canvas')) return;
        _current = payload;
        // The viewer's personal insert rides along on restore (already
        // server-filtered to this connection's user).
        _insert = (msg.insert && msg.insert.view) ? msg.insert : null;
        _render();
        _selectTab('document');
        if (!_isMobile() && msg.recent) _open();
        else _makeAvailable(false);
    }

    // ------------------------------------------------------------------
    // The Shelf
    //
    // The pane's second tab: the standing inventory (projects, reading
    // sessions, watches) the server reads straight from SQLite and sends
    // on connect and after every cycle. It is a snapshot, so every receipt
    // re-renders — unlike canvas_state there is no once-per-load guard,
    // because a stale shelf is exactly the thing this exists to prevent.
    //
    // The shelf never opens the pane. Furniture, not news: when it is the
    // only content, it waits behind the header canvas button, unbadged.
    //
    // Read-only, deliberately. The cards carry no actions: the human sees
    // a project paused for sixteen days and says so in chat. A button
    // that fills the composer would be plumbing to replace copy and paste.
    // ------------------------------------------------------------------

    function _onShelfState(msg) {
        _shelfSeen = true;
        _shelfItems = Array.isArray(msg.items) ? msg.items : [];
        _renderShelf();
        _updateTabs();
        // Nothing presented and nothing chosen: the shelf shows itself, but
        // never over the Desk (the owner's own tab) or a tab the user picked.
        if (!_current && _tab === 'document') _selectTab('shelf');

        const panel = _panel();
        const btn = _headerExpandBtn();
        if (panel.classList.contains('hidden')) {
            // Pane put away or never shown: the button is the way in, and
            // it should exist exactly when there is something to open.
            btn.classList.toggle('hidden', !_hasContent());
        }
    }

    // ------------------------------------------------------------------
    // The Desk
    //
    // The pane's third tab (desk.js owns its contents; this module owns
    // the tab). The owner's own work in hand, so when nothing has been
    // presented it is the tab the pane opens on — ahead of the Shelf,
    // which is the AI's inventory. Like the Shelf it never opens the pane:
    // furniture, not news.
    // ------------------------------------------------------------------

    function _onDeskState() {
        const first = !_deskSeen;
        _deskSeen = true;
        _updateTabs();
        if (first && !_current && !_userPickedTab) _selectTab('desk');

        const panel = _panel();
        const btn = _headerExpandBtn();
        if (panel.classList.contains('hidden')) {
            btn.classList.toggle('hidden', !_hasContent());
        }
    }

    const TAB_TITLES = { desk: 'The Desk', shelf: 'The Shelf' };

    function _selectTab(name) {
        if (name === 'document' && !_current) name = _deskSeen ? 'desk' : 'shelf';
        _tab = name;
        const onShelf = name === 'shelf';
        const onDesk = name === 'desk';
        const onDoc = !onShelf && !onDesk;
        _panel().classList.toggle('shelf-active', onShelf);
        _panel().classList.toggle('desk-active', onDesk);
        _content().classList.toggle('hidden', !onDoc);
        _shelfEl().classList.toggle('hidden', !onShelf);
        const desk = _deskEl();
        if (desk) desk.classList.toggle('hidden', !onDesk);
        const pairs = [[_docTab(), onDoc], [_deskTab(), onDesk], [_shelfTab(), onShelf]];
        pairs.forEach(([tab, on]) => {
            if (!tab) return;
            tab.classList.toggle('active', on);
            tab.setAttribute('aria-selected', String(on));
        });
        _titleEl().textContent = TAB_TITLES[name]
            || ((_current && _current.data && _current.data.title) || '');
    }

    function _updateTabs() {
        const tabs = document.getElementById('canvas-tabs');
        if (tabs) tabs.classList.toggle('hidden', !(_shelfSeen || _deskSeen));
        const doc = _docTab(), shelf = _shelfTab(), desk = _deskTab();
        if (shelf) {
            shelf.classList.toggle('hidden', !_shelfSeen);
            shelf.textContent = _hasShelf()
                ? `The Shelf (${_shelfItems.length})` : 'The Shelf';
        }
        if (desk) desk.classList.toggle('hidden', !_deskSeen);
        if (doc) {
            // No document yet: the tab is shown but inert, so the header
            // reads the same whether or not something has been presented.
            doc.classList.toggle('disabled', !_current);
            doc.setAttribute('aria-disabled', String(!_current));
        }
    }

    // Shelf order (mirrors agency/shelf.py): things to act on first, the
    // record last.
    const SHELF_GROUPS = [
        ['project',   'Projects'],
        ['reading',   'Reading'],
        ['intention', 'Reminders'],
        ['growth',    'Growth threads'],
        ['blog',      'Blog drafts'],
        ['watch',     'Watches'],
        ['document',  'Documents'],
    ];
    const SHELF_KIND_LABEL = {
        project: 'Project', reading: 'Reading', intention: 'Reminder',
        growth: 'Thread', blog: 'Draft', watch: 'Watch', document: 'Document',
    };

    // DOM via createElement/textContent only, like the cards: titles,
    // questions and last answers are tool-written text, never markup.
    function _renderShelf() {
        const root = _shelfEl();
        if (!root) return;
        root.innerHTML = '';
        if (!_hasShelf()) {
            const empty = document.createElement('div');
            empty.className = 'shelf-empty';
            empty.textContent = 'Nothing on the shelf.';
            root.appendChild(empty);
            return;
        }
        for (const [kind, label] of SHELF_GROUPS) {
            const items = _shelfItems.filter(i => i && i.kind === kind);
            if (!items.length) continue;
            const heading = document.createElement('div');
            heading.className = 'shelf-section-title';
            heading.textContent = label;
            root.appendChild(heading);
            items.forEach(item => root.appendChild(_shelfCard(item)));
        }
    }

    function _shelfCard(item) {
        // A document card is the one card that does something: it opens
        // that document on the canvas. A real <button>, so it is reachable
        // by keyboard and announced as a control. Everything else is a div.
        const isDoc = item.kind === 'document' && item.attachment_id != null;
        const card = document.createElement(isDoc ? 'button' : 'div');
        card.className = 'shelf-card';
        if (isDoc) {
            card.type = 'button';
            card.classList.add('shelf-doc');
            card.title = 'Open on the canvas';
            card.addEventListener('click', () => _openArchived(item, card));
        }
        if (item.stale) card.classList.add('stale');
        card.dataset.kind = item.kind;
        card.dataset.id = String(item.id);

        const head = document.createElement('div');
        head.className = 'shelf-card-head';
        const chip = document.createElement('span');
        chip.className = 'shelf-kind';
        chip.textContent = SHELF_KIND_LABEL[item.kind] || item.kind || '';
        head.appendChild(chip);
        const title = document.createElement('span');
        title.className = 'shelf-title';
        title.textContent = item.title || '';
        head.appendChild(title);
        card.appendChild(head);

        if (item.detail) {
            const detail = document.createElement('div');
            detail.className = 'shelf-detail';
            detail.textContent = item.detail;
            card.appendChild(detail);
        }

        const state = document.createElement('div');
        state.className = 'shelf-state';
        state.textContent = item.state || '';
        if (item.stamp) state.title = new Date(item.stamp).toLocaleString();
        card.appendChild(state);
        return card;
    }

    /**
     * Open a past canvas document from its shelf card. The payload comes
     * from /api/canvas/documents/{id} — the stored attachment, served with
     * the same visibility filter as replay — and lands on the canvas like
     * a presentation would (pushed onto the back stack), minus the pane
     * state changes: the pane is already open, the user is in it.
     */
    function _openArchived(item, card) {
        const url = `/api/canvas/documents/${encodeURIComponent(item.attachment_id)}`;
        card.classList.add('opening');
        fetch(url, { credentials: 'same-origin' })
            .then(resp => {
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                return resp.json();
            })
            .then(doc => {
                if (!_showDocument(doc && doc.payload)) {
                    throw new Error('no canvas renderer for payload');
                }
            })
            .catch(e => {
                console.warn('Shelf: could not open document:', e);
                const state = card.querySelector('.shelf-state');
                if (state) {
                    state.textContent = "Couldn't open that document.";
                    state.classList.add('shelf-error');
                }
            })
            .finally(() => card.classList.remove('opening'));
    }

    /** Make `payload` the current document. Returns false if it cannot
     *  render here (unknown view/version), leaving the canvas untouched. */
    function _showDocument(payload) {
        if (!payload || !payload.view) return false;
        if (!Views.resolve(payload.view, payload.version, 'canvas')) return false;
        if (_current) _stack.push(_current);
        _fwdStack.length = 0;
        _current = payload;
        _insert = null;
        _render();
        _selectTab('document');
        return true;
    }

    /**
     * Content is loaded but the pane stays out of the way: collapsed, with
     * the header canvas button as the way in. `isNew` adds the attention
     * badge, cleared when the user opens it.
     */
    function _makeAvailable(isNew) {
        const panel = _panel();
        panel.classList.remove('hidden');
        panel.classList.add('collapsed');
        const btn = _headerExpandBtn();
        btn.classList.remove('hidden');
        if (isNew) btn.classList.add('has-new');
    }

    function _render() {
        const render = _current
            && Views.resolve(_current.view, _current.version, 'canvas');
        const content = _content();
        content.innerHTML = '';
        _host = null;   // the old shadow host just went with the innerHTML
        if (!render) return;
        try {
            const node = render(_current.data || {});
            if (node) content.appendChild(node);
        } catch (e) {
            console.error(`Canvas render failed for view '${_current.view}':`, e);
        }
        _titleEl().textContent = (_current.data && _current.data.title) || '';
        _backBtn().classList.toggle('hidden', _stack.length === 0);
        _fwdBtn().classList.toggle('hidden', _fwdStack.length === 0);
        content.scrollTop = 0;
        _updateTabs();
    }

    // ------------------------------------------------------------------
    // Width
    //
    // Two widths, not a drag handle: the default is a reading column beside
    // the chat, and "wide" is a deliberate request for a page. The document
    // stylesheet does NOT widen its measure in wide mode — the extra space
    // becomes margin. Persisted per-browser, matching the other panels'
    // localStorage idiom; the rule is that presentation is shared and
    // navigation is local, and width is navigation.
    // ------------------------------------------------------------------

    function _isWide() {
        return localStorage.getItem(WIDE_KEY) === 'wide';
    }

    function _applyWide(wide) {
        _panel().classList.toggle('wide', wide);
        // The shadow host carries it too: :host(.wide) is how the document's
        // own stylesheet sees the state across the boundary.
        if (_host) _host.classList.toggle('wide', wide);
        const btn = _wideBtn();
        if (btn) {
            btn.textContent = wide ? '▷◁' : '◁▷';
            btn.title = wide ? 'Narrow the canvas' : 'Widen the canvas';
            btn.setAttribute('aria-pressed', String(wide));
        }
    }

    function _toggleWide() {
        const wide = !_isWide();
        localStorage.setItem(WIDE_KEY, wide ? 'wide' : 'default');
        _applyWide(wide);
    }

    function _open() {
        _panel().classList.remove('hidden', 'collapsed');
        _headerExpandBtn().classList.add('hidden');
        Presence.autoCollapse();
    }

    function _collapse() {
        _panel().classList.add('collapsed');
        _headerExpandBtn().classList.remove('hidden');
        Presence.autoRestore();
    }

    function _expand() {
        if (!_hasContent()) return;
        // Works from both tucked states: collapsed (rail) and put-away
        // (hidden via close). The user explicitly asked for it, so a full
        // open is right on mobile too.
        _panel().classList.remove('hidden', 'collapsed');
        const btn = _headerExpandBtn();
        btn.classList.add('hidden');
        btn.classList.remove('has-new');
        Presence.autoCollapse();
    }

    function _close() {
        // Put away, don't destroy: the document is persistent room state
        // (it comes back on reload anyway), so close keeps _current and the
        // nav stacks and leaves the header button as the way back in.
        _panel().classList.add('hidden');
        _panel().classList.remove('collapsed');
        const btn = _headerExpandBtn();
        btn.classList.remove('has-new');
        btn.classList.toggle('hidden', !_hasContent());
        Presence.autoRestore();
    }

    function _back() {
        if (!_stack.length) return;
        _fwdStack.push(_current);
        _current = _stack.pop();
        _insert = null;   // an insert belongs to the document it arrived on
        _render();
    }

    function _forward() {
        if (!_fwdStack.length) return;
        _stack.push(_current);
        _current = _fwdStack.pop();
        _insert = null;
        _render();
    }

    // ------------------------------------------------------------------
    // Canvas renderers (surface: 'canvas')
    // ------------------------------------------------------------------

    /**
     * Stylesheets adopted into every document's shadow root.
     *
     * Shadow roots inherit custom properties but not stylesheets, so the
     * document's CSS has to be applied per-root. Fetched once and shared as
     * constructed stylesheets: the CSS is parsed a single time no matter how
     * many documents are rendered, and every root points at the same object.
     *
     * URLs come off the <link> tags in index.html rather than being written
     * here, because the server stamps those hrefs with the file's mtime
     * (web_server._render_index_with_cachebust). Hardcoding the paths would
     * quietly opt the document's appearance out of cache-busting — the exact
     * class of bug where a CSS fix "doesn't deploy".
     */
    let _sheets = null;
    let _sheetsPromise = null;
    let _sheetTexts = null;   // the same CSS as raw text, for _download

    function _sheetUrls() {
        return ['canvas-doc-css', 'hljs-theme-css']
            .map(id => document.getElementById(id))
            .filter(Boolean)
            .map(el => el.href);
    }

    function _supportsConstructedSheets() {
        return typeof CSSStyleSheet !== 'undefined'
            && typeof CSSStyleSheet.prototype.replaceSync === 'function';
    }

    /**
     * The base stylesheets go into a CASCADE LAYER, and that is load-bearing
     * rather than tidy.
     *
     * A shadow root's style sheet order is its own <style> elements FIRST and
     * adoptedStyleSheets LAST — so an adopted base sheet beats a document's
     * authored <style> at equal specificity. That would have made "you may
     * write a <style> block" a half-truth: the AI could add rules but never
     * override ours without a specificity war or !important.
     *
     * Unlayered declarations outrank layered ones no matter what order they
     * appear in, so wrapping the base in a layer inverts the default and lets
     * plain authored CSS win — which is the contract the tool description
     * promises. Done here, at adoption, rather than in the .css files
     * themselves: highlight-theme.css is also linked into the main document,
     * where it has no competition and no business being layered.
     */
    const _BASE_LAYER = 'canvas-base';

    function _layered(css) {
        return `@layer ${_BASE_LAYER} {\n${css}\n}`;
    }

    /**
     * Fetch the document stylesheets. Resolves to an array of
     * CSSStyleSheet (preferred) or of raw CSS text (fallback for engines
     * without constructable stylesheets — Safari below 16.4). Never rejects:
     * a document with no stylesheet is unstyled but still readable, and a
     * failed fetch must not cost the reader the content.
     */
    function _loadSheets() {
        if (_sheetsPromise) return _sheetsPromise;
        _sheetsPromise = Promise.all(
            _sheetUrls().map(url =>
                fetch(url, { credentials: 'same-origin' })
                    .then(r => (r.ok ? r.text() : ''))
                    .catch(() => '')
            )
        ).then(texts => {
            const usable = texts.filter(t => t).map(_layered);
            _sheetTexts = usable;
            if (!_supportsConstructedSheets()) {
                _sheets = usable;   // raw text; _applySheets inlines it
                return _sheets;
            }
            _sheets = usable.map(text => {
                const sheet = new CSSStyleSheet();
                sheet.replaceSync(text);
                return sheet;
            });
            return _sheets;
        }).catch(() => {
            _sheets = [];
            _sheetTexts = [];
            return _sheets;
        });
        return _sheetsPromise;
    }

    function _applySheets(shadow, sheets) {
        if (!sheets || !sheets.length) return;
        if (_supportsConstructedSheets()) {
            shadow.adoptedStyleSheets = sheets;
            return;
        }
        sheets.forEach(text => {
            const style = document.createElement('style');
            style.textContent = text;
            shadow.appendChild(style);
        });
    }

    /**
     * document v1 {title, content} / v2 {title, content, mode}.
     *
     * This function owns the *container*: a shadow host carrying the pane's
     * width state, with the document stylesheets adopted into its root.
     * What a document IS — sanitizing, the component vocabulary, mode —
     * belongs to CanvasDoc.render.
     *
     * The shadow root is what makes the arrangement work: the document gets
     * real typography from bare element selectors instead of a class prefix
     * on every rule, nothing inside it can restyle the app, and an authored
     * <style> is contained by construction rather than by review. Theme
     * tokens are inherited properties, so they cross the boundary and both
     * themes keep working untouched.
     *
     * v1 payloads (archived attachments presented before modes existed)
     * carry no `mode` and normalize to book — which is what they were.
     */
    function _renderDocument(data) {
        const host = document.createElement('div');
        host.className = 'canvas-doc-host';
        if (_isWide()) host.classList.add('wide');

        const shadow = host.attachShadow({ mode: 'open' });

        if (_sheets) _applySheets(shadow, _sheets);
        else _loadSheets().then(sheets => _applySheets(shadow, sheets));

        const docEl = CanvasDoc.render(data || {});
        _appendInsert(docEl);
        shadow.appendChild(docEl);
        _host = host;
        return host;
    }

    /**
     * Append the viewer's personal insert (Newspaper Mode) INSIDE the
     * document element, so it sits in the page flow — before a newspaper
     * document's generated end-mark, which is a ::after on the same
     * element. The insert body goes through the full CanvasDoc pipeline
     * (sanitizer included); its own .doc wrapper classes are stripped so
     * the region can't nest a second arrangement (or a second end-mark).
     * Degradation: no insert, nothing appended — you just get the paper.
     */
    function _appendInsert(docEl) {
        if (!_insert || !_insert.data) return;
        try {
            const region = document.createElement('section');
            region.className = 'np-insert';
            const label = document.createElement('h3');
            label.className = 'np-insert-label';
            label.textContent = _insert.data.title
                || ('For ' + _insert.data.insert_for);
            region.appendChild(label);
            const body = CanvasDoc.render(_insert.data);
            body.className = 'np-insert-body';
            region.appendChild(body);
            docEl.appendChild(region);
        } catch (e) {
            console.error('Canvas insert render failed:', e);
        }
    }

    Views.register('document', { canvas: _renderDocument, maxVersion: 2 });

    // ------------------------------------------------------------------
    // Download
    //
    // One button, one file: the document as currently displayed, serialized
    // to a self-contained HTML file. Rendered form rather than markdown
    // source on purpose — the source already has a home (canvas_archive/,
    // and read_canvas returns it), while the *designed* document exists
    // nowhere outside this pane. Self-contained means self-contained: base
    // stylesheets inlined, the active theme's tokens snapshotted, and the
    // vendored document face embedded as a data URI, so the file needs no
    // server, no network, and no third party to render in a year — the
    // same longevity rule the archive follows.
    //
    // Serializing the sanitized shadow DOM (not the raw payload) means the
    // file can carry no script by construction: everything dangerous was
    // already stripped before this DOM existed. The viewer's personal
    // insert, if one is riding the document, is part of what they see and
    // so part of what they save.
    // ------------------------------------------------------------------

    const _downloadBtn = () => document.getElementById('canvas-download');

    function _escapeHtml(text) {
        return String(text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    /** Title → filename, same shape as canvas_archive._slugify (minus the
     *  timestamp — the browser already disambiguates repeat downloads). */
    function _downloadName() {
        const title = String((_current.data && _current.data.title) || '');
        const slug = title.toLowerCase()
            .replace(/[^a-z0-9]+/g, '-')
            .replace(/^-+|-+$/g, '')
            .slice(0, 60)
            .replace(/-+$/, '');
        return (slug || 'document') + '.html';
    }

    /** The base CSS is written against a shadow root; a standalone file has
     *  none. Rewriting :host onto the wrapper div is the entire translation
     *  — everything else in the stylesheet is bare element selectors that
     *  work anywhere. */
    function _dehost(css) {
        return css
            .replace(/:host\(([^)]*)\)/g, '.canvas-doc-host$1')
            .replace(/:host\b/g, '.canvas-doc-host');
    }

    /**
     * Snapshot the theme tokens the document actually references, as a
     * :root block. The live document inherits these through the shadow
     * boundary from the app's stylesheet; the downloaded file gets the
     * values in force at download time, so it keeps the theme it was read
     * in. Scanned from the CSS and the serialized DOM (an authored <style>
     * may reference tokens too) rather than hardcoded, so new tokens are
     * picked up without touching this list. --doc-* tokens are skipped:
     * the base stylesheet defines those itself.
     */
    function _themeTokensCss(scanText) {
        const names = new Set(['--bg-page']);   // the wrapper's page ground
        const re = /var\(\s*(--[A-Za-z0-9_-]+)/g;
        let m;
        while ((m = re.exec(scanText))) names.add(m[1]);
        const style = getComputedStyle(_host);
        const lines = [];
        Array.from(names).sort().forEach(name => {
            if (name.startsWith('--doc-')) return;
            const value = style.getPropertyValue(name).trim();
            if (value) lines.push(`    ${name}: ${value};`);
        });
        return ':root {\n' + lines.join('\n') + '\n}';
    }

    /**
     * The document face, embedded. @font-face lives in style.css (a shadow
     * root can't declare one), so the rules are read back out of
     * document.styleSheets — only the families the document CSS actually
     * names — and their url() sources are fetched and inlined as data URIs.
     * ~250KB across both faces: real weight, accepted, because a keepsake
     * file that phones home for its typeface isn't self-contained, and one
     * that silently falls back to Georgia forever isn't the document.
     * Fetched once and cached; any failure degrades to the fallback stack
     * (Charter/Georgia) rather than costing the download.
     */
    let _fontCssPromise = null;

    async function _inlineFontRule(rule) {
        const src = /url\(\s*["']?([^"')]+)["']?\s*\)/.exec(rule.cssText);
        if (!src) return null;
        const sheetHref = (rule.parentStyleSheet && rule.parentStyleSheet.href)
            || location.href;
        const resp = await fetch(new URL(src[1], sheetHref),
                                 { credentials: 'same-origin' });
        if (!resp.ok) return null;
        const bytes = new Uint8Array(await resp.arrayBuffer());
        let binary = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
        }
        const uri = 'data:font/woff2;base64,' + btoa(binary);
        return rule.cssText.replace(src[0], `url("${uri}")`);
    }

    function _embeddedFontCss() {
        if (_fontCssPromise) return _fontCssPromise;
        _fontCssPromise = (async () => {
            const base = (_sheetTexts || []).join('\n');
            const out = [];
            for (const sheet of Array.from(document.styleSheets)) {
                let rules;
                try { rules = sheet.cssRules; } catch (e) { continue; } // cross-origin (CDN)
                if (!rules) continue;
                for (const rule of Array.from(rules)) {
                    if (rule.type !== CSSRule.FONT_FACE_RULE) continue;
                    const family = (rule.style.getPropertyValue('font-family') || '')
                        .replace(/["']/g, '').trim();
                    if (!family || base.indexOf(family) === -1) continue;
                    const inlined = await _inlineFontRule(rule).catch(() => null);
                    if (inlined) out.push(inlined);
                }
            }
            return out.join('\n');
        })().catch(() => '');
        return _fontCssPromise;
    }

    function _standaloneHtml(docEl, fontCss) {
        const title = (_current.data && _current.data.title) || 'Document';
        const body = docEl.outerHTML;
        const base = (_sheetTexts || []).map(_dehost).join('\n\n');
        // The base keeps its cascade layer, so an authored <style> riding in
        // the serialized DOM still outranks it — same contract as the pane.
        return [
            '<!DOCTYPE html>',
            '<html lang="en">',
            '<head>',
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            '<title>' + _escapeHtml(title) + '</title>',
            '<style>',
            _themeTokensCss(base + body),
            fontCss,
            'html { background: var(--bg-page, #fff); }',
            'body { margin: 0; }',
            '.canvas-doc-host { padding: 3rem 1.25rem 4rem; box-sizing: border-box; }',
            '</style>',
            '<style>',
            base,
            '</style>',
            '</head>',
            '<body>',
            '<div class="canvas-doc-host">',
            body,
            '</div>',
            '</body>',
            '</html>',
            '',
        ].join('\n');
    }

    async function _download() {
        if (!_current || !_host || !_host.shadowRoot) return;
        const docEl = _host.shadowRoot.querySelector('.doc');
        if (!docEl) return;
        await _loadSheets();
        const fontCss = await _embeddedFontCss();
        const blob = new Blob([_standaloneHtml(docEl, fontCss)],
                              { type: 'text/html' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = _downloadName();
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    // ------------------------------------------------------------------
    // Init
    // ------------------------------------------------------------------

    function init() {
        const back = _backBtn();
        const fwd = _fwdBtn();
        const collapse = document.getElementById('canvas-collapse');
        const close = document.getElementById('canvas-close');
        const expand = _headerExpandBtn();
        const wide = _wideBtn();
        const download = _downloadBtn();
        if (back) back.addEventListener('click', _back);
        if (fwd) fwd.addEventListener('click', _forward);
        if (collapse) collapse.addEventListener('click', _collapse);
        if (close) close.addEventListener('click', _close);
        if (expand) expand.addEventListener('click', _expand);
        if (wide) wide.addEventListener('click', _toggleWide);
        if (download) download.addEventListener('click', () => {
            _download().catch(e => console.error('Canvas download failed:', e));
        });
        const docTab = _docTab(), shelfTab = _shelfTab(), deskTab = _deskTab();
        const pick = name => () => { _userPickedTab = true; _selectTab(name); };
        if (docTab) docTab.addEventListener('click', pick('document'));
        if (shelfTab) shelfTab.addEventListener('click', pick('shelf'));
        if (deskTab) deskTab.addEventListener('click', pick('desk'));
        _updateTabs();
        _applyWide(_isWide());

        // Warm the document stylesheets now rather than on first document:
        // the fetch is cheap, and a presentation that arrives mid-conversation
        // should render fully styled on the first paint.
        _loadSheets();
    }

    Connection.on('tool_display', _onToolDisplay);
    Connection.on('canvas_state', _onCanvasState);
    Connection.on('shelf_state', _onShelfState);
    Connection.on('desk_state', _onDeskState);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    return { init };
})();
