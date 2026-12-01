/**
 * Pattern Project - The Desk
 *
 * The canvas pane's third tab: the human's own work in hand
 * (docs/guides/DESK_USER_GUIDE.md). canvas.js owns the pane and the tab
 * strip; this module owns what is INSIDE the Desk tab and the edits made
 * there.
 *
 * It renders from one message, desk_state, which the server sends on
 * connect and after every write (ours or the AI's). Every
 * edit here is an HTTP call to /api/desk/... that answers with the same
 * message, so the pane never guesses: it waits for the state and renders
 * it. A snapshot, re-rendered on every receipt, like the Shelf.
 *
 * Three design rules show up as code:
 *
 *   - The tray is the only free text. It is a textarea built ONCE and never
 *     re-rendered, so a snapshot arriving mid-paste cannot eat the paste.
 *   - Fields, not documents: a thread's name, state and next lines edit in
 *     place (click, Enter saves, Escape reverts). While one is being edited
 *     its CARD is held: a snapshot re-renders everything around it and
 *     leaves that card's node alone until the edit ends.
 *   - DOM via createElement/textContent only. Scrap text, labels and names
 *     are pasted text, never markup. Link hrefs are http(s) only (the server
 *     refuses anything else; the client checks again before it renders).
 */

const Desk = (() => {
    const _root = () => document.getElementById('canvas-desk');

    let _state = null;        // the last desk_state received
    let _pendingState = null; // a snapshot that arrived mid-edit, not yet shown
    let _editing = null;      // {threadId, input} while a field is being edited
    let _trayBox = null;      // the tray's textarea + button, built once
    let _threadsEl = null;    // where cards go
    let _trayList = null;     // where unfiled scraps go
    let _quickEl = null;      // the quick-links row
    let _noteEl = null;       // one line for errors ("That's too long for a scrap.")
    let _hintEl = null;       // the tray's one-line hint; names the AI
    let _showArchived = false; // the "put away" threads, shown on request

    // Finished work folds under each card ("N done"); which folds are
    // open, and whether the tray's done links show, survive re-renders.
    const _openDone = new Set();
    let _showQuickDone = false;

    const KIND_LABEL = { code: 'Code', book: 'Book', other: 'Other' };
    const LINK_LABEL = {
        session: 'Session', github_pr: 'PR', github_repo: 'Repo',
        gdoc: 'Doc', blog: 'Blog', url: 'Link',
    };
    const SCRAP_PREVIEW_CHARS = 280;
    const SAFE_HREF = /^https?:\/\//i;

    // ------------------------------------------------------------------
    // Server calls
    // ------------------------------------------------------------------

    function _call(method, path, body) {
        return fetch(path, {
            method,
            credentials: 'same-origin',
            headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
            body: body !== undefined ? JSON.stringify(body) : undefined,
        }).then(async resp => {
            let data = null;
            try { data = await resp.json(); } catch (e) { data = null; }
            if (!resp.ok) {
                const msg = (data && (data.error || data.detail)) || `HTTP ${resp.status}`;
                throw new Error(msg);
            }
            // The response IS a desk_state; render it now rather than waiting
            // on the socket echo (which also arrives, and is identical).
            if (data && data.type === 'desk_state') _onDeskState(data);
            return data;
        });
    }

    function _note(text) {
        if (!_noteEl) return;
        _noteEl.textContent = text || '';
        _noteEl.classList.toggle('hidden', !text);
        if (text) {
            clearTimeout(_note._t);
            _note._t = setTimeout(() => _note(''), 6000);
        }
    }

    function _try(promise) {
        return promise.catch(e => _note(String(e.message || e)));
    }

    // ------------------------------------------------------------------
    // Files
    //
    // A file dropped on the tray or on a card goes up as multipart to
    // /api/desk/files and comes back as a desk_state like any write. The
    // server keeps the file in its sandbox and records a scrap that points
    // at it; the card shows the scrap as a file row and a File chip. Only
    // the kinds the AI's file tools can open are accepted, and the server is
    // the one that says no.
    // ------------------------------------------------------------------

    const FILE_ACCEPT = '.txt,.md,.json,.csv';

    function _upload(files, threadId) {
        const list = Array.from(files || []).filter(f => f && f.size >= 0);
        if (!list.length) return Promise.resolve();
        // One at a time, so a refusal names the file that was refused.
        return list.reduce((chain, file) => chain.then(() => {
            const form = new FormData();
            form.append('file', file, file.name);
            if (threadId != null) form.append('thread_id', String(threadId));
            return fetch('/api/desk/files', { method: 'POST', credentials: 'same-origin', body: form })
                .then(async resp => {
                    let data = null;
                    try { data = await resp.json(); } catch (e) { data = null; }
                    if (!resp.ok) {
                        const msg = (data && (data.error || data.detail)) || `HTTP ${resp.status}`;
                        throw new Error(`${file.name}: ${msg}`);
                    }
                    if (data && data.type === 'desk_state') _onDeskState(data);
                })
                .catch(e => _note(String(e.message || e)));
        }), Promise.resolve());
    }

    /** Make `el` take dropped files for `threadId` (null = the tray). */
    function _dropTarget(el, threadId) {
        const hasFiles = e => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
        el.addEventListener('dragover', e => {
            if (!hasFiles(e)) return;
            e.preventDefault();
            e.stopPropagation();
            e.dataTransfer.dropEffect = 'copy';
            el.classList.add('desk-drop-over');
        });
        el.addEventListener('dragleave', e => {
            if (!el.contains(e.relatedTarget)) el.classList.remove('desk-drop-over');
        });
        el.addEventListener('drop', e => {
            if (!hasFiles(e)) return;
            e.preventDefault();
            e.stopPropagation();
            el.classList.remove('desk-drop-over');
            _upload(e.dataTransfer.files, threadId);
        });
    }

    /** A "+ file" button backed by a hidden picker, for phones and for
     *  anyone who would rather click than drag. */
    function _filePicker(threadId) {
        const wrap = _el('span', 'desk-file-add');
        const input = document.createElement('input');
        input.type = 'file';
        input.multiple = true;
        input.accept = FILE_ACCEPT;
        input.className = 'desk-file-input';
        input.hidden = true;
        input.addEventListener('change', () => {
            _upload(input.files, threadId).then(() => { input.value = ''; });
        });
        const btn = _button('+ file', 'desk-link-btn desk-file-btn', () => input.click(),
                            'Add a file (.txt, .md, .json, .csv)');
        wrap.appendChild(btn);
        wrap.appendChild(input);
        return wrap;
    }

    function _fileHref(scrap) {
        // Built here from the id, never from server text, so it is always
        // the desk's own route.
        return `/api/desk/files/${encodeURIComponent(scrap.id)}`;
    }

    // ------------------------------------------------------------------
    // State
    // ------------------------------------------------------------------

    function _onDeskState(msg) {
        const state = {
            owner: msg.owner || '',
            tray: Array.isArray(msg.tray) ? msg.tray : [],
            quick_links: Array.isArray(msg.quick_links) ? msg.quick_links : [],
            threads: Array.isArray(msg.threads) ? msg.threads : [],
            archived: Array.isArray(msg.archived) ? msg.archived : [],
            rounds_age: msg.rounds_age || null,
            rounds_at: msg.rounds_at || null,
        };
        if (_editing) {
            // Hold the card being edited; everything else refreshes now and
            // the held card catches up when the edit ends.
            _pendingState = state;
            _state = state;
            _render({ hold: _editing.threadId });
            return;
        }
        _state = state;
        _render({});
    }

    function hasState() { return _state !== null; }
    function threadCount() { return _state ? _state.threads.length : 0; }
    function trayCount() { return _state ? _state.tray.length : 0; }

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    function _el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        return node;
    }

    function _button(label, className, onClick, title) {
        const b = _el('button', className, label);
        b.type = 'button';
        if (title) b.title = title;
        if (onClick) b.addEventListener('click', onClick);
        return b;
    }

    // The server stores the AI's writes under the role key 'ai' (agency/desk.py
    // AI_AUTHOR); a human's under their username. The key is what the code
    // matches on; what the card shows is the configured name.
    const AI_KEY = 'ai';

    function _who(key) {
        return key === AI_KEY ? App.aiName() : key;
    }

    function _authorMark(field) {
        // "Nova · 3 days ago" / "alex · just now"; the AI in its own color.
        if (!field || !field.author) return null;
        const mark = _el('span', 'desk-by');
        if (field.author === AI_KEY) mark.classList.add('desk-by-ai');
        mark.textContent = _who(field.author) + (field.age ? ' · ' + field.age : '');
        if (field.at) mark.title = new Date(field.at).toLocaleString();
        return mark;
    }

    function _threadOptions(select, currentId) {
        select.innerHTML = '';
        const none = _el('option', null, 'Tray');
        none.value = '';
        select.appendChild(none);
        (_state ? _state.threads : []).forEach(t => {
            const opt = _el('option', null, t.name);
            opt.value = String(t.id);
            if (currentId != null && t.id === currentId) opt.selected = true;
            select.appendChild(opt);
        });
    }

    // ------------------------------------------------------------------
    // The tray (built once)
    // ------------------------------------------------------------------

    function _buildTray() {
        const box = _el('div', 'desk-tray');
        const head = _el('div', 'desk-tray-head');
        head.appendChild(_el('span', 'desk-section-title', 'Tray'));
        const count = _el('span', 'desk-tray-count');
        count.id = 'desk-tray-count';
        head.appendChild(count);
        // The clerk's note: when the AI last did its rounds, so a scrap still
        // here reads as its call rather than as a pulse that hasn't fired.
        const rounds = _el('span', 'desk-rounds');
        rounds.id = 'desk-rounds';
        head.appendChild(rounds);
        // The desk's own quick links live in the tray's header rather than
        // on a row of their own, which read as an orphan when empty.
        _quickEl = _el('span', 'desk-quick');
        _quickEl.id = 'desk-quick-links';
        head.appendChild(_quickEl);
        box.appendChild(head);

        // One line at rest; three while it has focus or holds text. The
        // empty tray used to take a quarter of the pane for a box with
        // nothing in it.
        const field = _el('div', 'desk-tray-field');
        const ta = document.createElement('textarea');
        ta.id = 'desk-tray-input';
        ta.className = 'desk-tray-input';
        ta.placeholder = 'Paste anything or drop a file here. It lands in the tray, unfiled.';
        ta.rows = 1;
        const grow = () => { ta.rows = 3; field.classList.add('expanded'); };
        const shrink = () => { if (!ta.value.trim()) { ta.rows = 1; field.classList.remove('expanded'); } };
        ta.addEventListener('focus', grow);
        ta.addEventListener('input', grow);
        ta.addEventListener('paste', grow);
        ta.addEventListener('blur', shrink);
        field.appendChild(ta);
        const kbd = _el('span', 'desk-kbd', 'Ctrl ⏎');
        kbd.title = 'Ctrl+Enter (or Cmd+Enter) adds to the tray';
        field.appendChild(kbd);
        box.appendChild(field);

        const row = _el('div', 'desk-tray-actions');
        const add = _button('Add to tray', 'desk-btn desk-btn-primary', () => _submitTray(ta),
                            'Add to tray (Ctrl+Enter)');
        add.id = 'desk-tray-add';
        row.appendChild(add);
        row.appendChild(_filePicker(null));
        // Text set in _renderTray: the tray is built before the first
        // `state` message, and the hint names the AI.
        _hintEl = _el('span', 'desk-tray-hint', _hintText());
        row.appendChild(_hintEl);
        box.appendChild(row);
        _dropTarget(box, null);

        ta.addEventListener('keydown', e => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                _submitTray(ta);
            }
        });

        _noteEl = _el('div', 'desk-note hidden');
        _noteEl.id = 'desk-note';
        box.appendChild(_noteEl);

        _trayList = _el('div', 'desk-tray-list');
        _trayList.id = 'desk-tray-list';
        box.appendChild(_trayList);
        return box;
    }

    function _hintText() {
        return `Anything you paste or drop here is in front of ${App.aiName()}: `
            + 'the tray gets filed on its rounds.';
    }

    function _submitTray(ta) {
        const text = ta.value;
        if (!text.trim()) return;
        ta.disabled = true;
        _call('POST', '/api/desk/tray', { text })
            .then(() => { ta.value = ''; })
            .catch(e => _note(String(e.message || e)))
            .finally(() => { ta.disabled = false; ta.focus(); });
    }

    // ------------------------------------------------------------------
    // Scraps
    // ------------------------------------------------------------------

    function _scrapNode(scrap, inThreadId) {
        const node = _el('div', 'desk-scrap');
        node.dataset.id = String(scrap.id);
        if (scrap.source) node.dataset.source = scrap.source;

        const text = _el('div', 'desk-scrap-text');
        const full = String(scrap.text || '');
        if (scrap.source === 'file' && scrap.meta && scrap.meta.name) {
            // A file row: name as a link to the file, size beside it.
            const row = _el('div', 'desk-file-row');
            row.appendChild(_el('span', 'desk-file-glyph', '▤'));
            const a = document.createElement('a');
            a.className = 'desk-file-link';
            a.href = _fileHref(scrap);
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
            a.textContent = scrap.meta.name;
            row.appendChild(a);
            row.appendChild(_el('span', 'desk-file-size', _humanSize(scrap.meta.size)));
            node.appendChild(row);
        } else if (full.length > SCRAP_PREVIEW_CHARS) {
            _renderInline(text, full.slice(0, SCRAP_PREVIEW_CHARS).trimEnd() + '…');
            const more = _button('more', 'desk-link-btn', () => {
                text.innerHTML = '';
                _renderInline(text, full);
                more.remove();
            });
            node.appendChild(text);
            node.appendChild(more);
        } else {
            _renderInline(text, full);
            node.appendChild(text);
        }
        // A tap on the scrap's text shows its controls (touch has no hover).
        node.addEventListener('click', e => {
            if (e.target.closest('a, button, select, input')) return;
            _activateScrap(node);
        });

        const meta = _el('div', 'desk-scrap-meta');
        const when = _el('span', 'desk-age', scrap.age || '');
        if (scrap.created_at) when.title = new Date(scrap.created_at).toLocaleString();
        meta.appendChild(when);
        if (scrap.source === 'report') {
            const turns = scrap.meta && Number(scrap.meta.turns);
            meta.appendChild(_el('span', 'desk-chip',
                turns > 1 ? `report · ${turns} turns` : 'report'));
        }
        if (scrap.source === AI_KEY) meta.appendChild(_el('span', 'desk-chip desk-by-ai', _who(AI_KEY)));
        if (scrap.filed_by) {
            const by = _el('span', 'desk-by', 'filed by ' + _who(scrap.filed_by));
            if (scrap.filed_by === AI_KEY) by.classList.add('desk-by-ai');
            meta.appendChild(by);
        }

        // Move to… and ×, shown on hover (or on a tap of the scrap): every
        // scrap in a card is already where it is, so a standing dropdown on
        // each one was noise.
        const ctl = _el('span', 'desk-scrap-ctl');
        ctl.appendChild(_moveSelect(scrap, inThreadId));
        const isFile = scrap.source === 'file';
        ctl.appendChild(_confirmButton(
            isFile ? 'Delete file?' : 'Delete?',
            () => _try(_call('DELETE', `/api/desk/scraps/${scrap.id}`)),
            isFile ? 'Delete this file' : 'Delete this scrap'));
        meta.appendChild(ctl);
        node.appendChild(meta);
        return node;
    }

    /** The "Move to…" select: the tray and every thread, the current one
     *  selected, applied on change. */
    function _moveSelect(scrap, inThreadId) {
        const select = document.createElement('select');
        select.className = 'desk-file-select desk-move';
        select.title = 'Move to';
        _threadOptions(select, inThreadId);
        select.addEventListener('change', () => {
            const v = select.value;
            _try(_call('POST', `/api/desk/scraps/${scrap.id}/file`,
                       { thread_id: v === '' ? null : Number(v) }));
        });
        return select;
    }

    /**
     * A two-step ×. The first click turns it into a question ("Delete?",
     * "Delete file?"); a second click within a few seconds does it; a click
     * anywhere else, Escape, or the clock running out puts the × back. A
     * dialog would do the same job, but a dialog hides what is about to go,
     * and here the thing is right beside the button.
     */
    const CONFIRM_MS = 4000;

    function _confirmButton(question, onConfirm, title, label) {
        const idle = label || '×';
        const btn = _button(idle, 'desk-x desk-confirm', null, title);
        let armed = false;
        let timer = null;
        const disarm = () => {
            armed = false;
            clearTimeout(timer);
            btn.textContent = idle;
            btn.classList.remove('armed');
            document.removeEventListener('click', onOutside, true);
            document.removeEventListener('keydown', onKey, true);
        };
        const onOutside = e => { if (!btn.contains(e.target)) disarm(); };
        const onKey = e => { if (e.key === 'Escape') disarm(); };
        btn.addEventListener('click', e => {
            e.stopPropagation();
            if (!armed) {
                armed = true;
                btn.textContent = question;
                btn.classList.add('armed');
                timer = setTimeout(disarm, CONFIRM_MS);
                document.addEventListener('click', onOutside, true);
                document.addEventListener('keydown', onKey, true);
                return;
            }
            disarm();
            onConfirm();
        });
        return btn;
    }

    function _humanSize(n) {
        let v = Number(n) || 0;
        const units = ['B', 'KB', 'MB', 'GB'];
        let i = 0;
        while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
        return i === 0 ? `${Math.round(v)} B` : `${(Math.round(v * 10) / 10)} ${units[i]}`;
    }

    /**
     * Light markdown, built as elements and never as HTML: **bold**,
     * *italic* or _italic_, and `code`. Everything else stays literal, and
     * pasted markup stays text. Line breaks survive through the stylesheet's
     * pre-wrap. Returns the container for chaining.
     */
    const _INLINE = /(\*\*(.+?)\*\*|`([^`\n]+?)`|(?:^|(?<=[\s(]))(?:\*([^*\n]+?)\*|_([^_\n]+?)_)(?=[\s).,;:!?]|$))/g;

    function _renderInline(container, text) {
        const str = String(text || '');
        let last = 0;
        let m;
        _INLINE.lastIndex = 0;
        while ((m = _INLINE.exec(str))) {
            if (m.index > last) container.appendChild(document.createTextNode(str.slice(last, m.index)));
            if (m[2] != null) container.appendChild(_el('strong', null, m[2]));
            else if (m[3] != null) container.appendChild(_el('code', null, m[3]));
            else container.appendChild(_el('em', null, m[4] != null ? m[4] : m[5]));
            last = m.index + m[0].length;
        }
        if (last < str.length) container.appendChild(document.createTextNode(str.slice(last)));
        return container;
    }

    // The scrap whose controls are showing on a touch screen (no hover
    // there): tapping a scrap reveals its Move and ×, tapping another moves
    // them, tapping it again hides them.
    let _activeScrap = null;

    function _activateScrap(node) {
        if (_activeScrap && _activeScrap !== node) _activeScrap.classList.remove('active');
        const on = !node.classList.contains('active');
        node.classList.toggle('active', on);
        _activeScrap = on ? node : null;
    }

    function _renderTray() {
        const count = document.getElementById('desk-tray-count');
        const n = _state.tray.length;
        if (count) count.textContent = n ? `${n} unfiled` : 'empty';
        const rounds = document.getElementById('desk-rounds');
        if (rounds) {
            rounds.innerHTML = '';
            const dot = _el('span', 'desk-dot');
            dot.classList.toggle('on', Boolean(_state.rounds_at));
            rounds.appendChild(dot);
            rounds.appendChild(document.createTextNode(_state.rounds_age
                ? `${App.aiName()}'s last rounds: ${_state.rounds_age}`
                : `${App.aiName()} hasn't done its rounds yet.`));
            if (_state.rounds_at) rounds.title = new Date(_state.rounds_at).toLocaleString();
        }
        if (_hintEl) _hintEl.textContent = _hintText();
        _trayList.innerHTML = '';
        _state.tray.forEach(s => _trayList.appendChild(_scrapNode(s, null)));
    }

    // ------------------------------------------------------------------
    // Links
    // ------------------------------------------------------------------

    function _linkChip(link) {
        const chip = _el('span', 'desk-link');
        chip.dataset.kind = link.kind || 'url';
        chip.dataset.id = String(link.id);
        const a = document.createElement('a');
        a.className = 'desk-link-a';
        if (SAFE_HREF.test(String(link.url || ''))) {
            a.href = link.url;
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
        }
        a.appendChild(_el('span', 'desk-link-kind', LINK_LABEL[link.kind] || 'Link'));
        a.appendChild(_el('span', 'desk-link-label', link.label || link.url || ''));
        a.title = link.url || '';
        chip.appendChild(a);
        _appendLinkStatus(chip, link);
        chip.appendChild(_button('×', 'desk-x', () => {
            _try(_call('DELETE', `/api/desk/links/${link.id}`));
        }, 'Remove this link'));
        return chip;
    }

    /**
     * Live state on a chip. A pull request chip says open / draft / merged /
     * closed, with a dot for its checks (green, red, pending); when the
     * status could not be had it says so and why in the tooltip. A session
     * chip says when that session last reported. Nothing is fetched here:
     * the server polled GitHub (read-only) and sent the result.
     */
    const PR_STATE_LABEL = { open: 'open', draft: 'draft', merged: 'merged', closed: 'closed',
                             unavailable: 'status unavailable' };
    const PR_REASON = { token: 'GitHub refused the token (missing, expired, or not allowed this repository)',
                        missing: 'GitHub says this pull request is not there (private without a token, or gone)',
                        network: 'GitHub could not be reached on the last refresh' };

    function _appendLinkStatus(chip, link) {
        const st = link.status;
        if (!st || typeof st !== 'object') return;
        if (link.kind === 'github_pr' && st.state) {
            chip.dataset.state = st.state;
            const state = _el('span', 'desk-link-state', PR_STATE_LABEL[st.state] || st.state);
            if (st.reason && PR_REASON[st.reason]) state.title = PR_REASON[st.reason];
            else if (st.fetched_at) state.title = 'As of ' + new Date(st.fetched_at).toLocaleString();
            chip.appendChild(state);
            if (st.checks && st.checks !== 'none') {
                const dot = _el('span', 'desk-link-checks');
                dot.dataset.checks = st.checks;
                dot.title = { green: 'checks passing', red: 'checks failing', pending: 'checks running' }[st.checks] || st.checks;
                dot.setAttribute('aria-label', dot.title);
                chip.appendChild(dot);
            }
            if (st.title && !chip.querySelector('.desk-link-a').title.includes(st.title)) {
                chip.querySelector('.desk-link-a').title = st.title + ' — ' + (link.url || '');
            }
        } else if (link.kind === 'session' && st.state === 'reported') {
            chip.dataset.state = 'reported';
            const state = _el('span', 'desk-link-state', 'reported ' + (st.age || ''));
            if (st.title) state.title = st.title;
            chip.appendChild(state);
        }
    }

    /**
     * A file is a scrap, but on a card it shows once, as this chip: the
     * pile leaves file scraps out. Size, who filed it and when live in the
     * tooltip; the ▾ opens a small sheet with the same facts plus Move and
     * a two-step Delete, which is also how a phone, with no hover, gets at
     * them.
     */
    function _fileChip(scrap, inThreadId) {
        const chip = _el('span', 'desk-link desk-link-file');
        chip.dataset.kind = 'file';
        chip.dataset.scrap = String(scrap.id);
        const facts = [_humanSize(scrap.meta.size),
                       scrap.filed_by ? 'filed by ' + _who(scrap.filed_by) : null,
                       scrap.age || null].filter(Boolean).join(' · ');
        const a = document.createElement('a');
        a.className = 'desk-link-a';
        a.href = _fileHref(scrap);
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.title = `${scrap.meta.name} · ${facts}`;
        a.appendChild(_el('span', 'desk-link-kind', 'File'));
        a.appendChild(_el('span', 'desk-link-label', scrap.meta.name));
        chip.appendChild(a);

        const sheet = _el('span', 'desk-file-sheet hidden');
        sheet.appendChild(_el('span', 'desk-file-facts', facts));
        sheet.appendChild(_moveSelect(scrap, inThreadId));
        sheet.appendChild(_confirmButton('Delete file?',
            () => _try(_call('DELETE', `/api/desk/scraps/${scrap.id}`)), 'Delete this file'));
        const toggle = _button('▾', 'desk-x desk-file-more', () => {
            const open = sheet.classList.toggle('hidden');
            toggle.setAttribute('aria-expanded', String(!open));
        }, 'Size, provenance, move, delete');
        toggle.setAttribute('aria-expanded', 'false');
        chip.appendChild(toggle);
        chip.appendChild(sheet);
        return chip;
    }

    function _linkAdder(threadId) {
        // "+ link" → a one-line URL form, inline.
        const wrap = _el('span', 'desk-link-add');
        const open = _button('+ link', 'desk-link-btn', () => {
            wrap.innerHTML = '';
            const input = document.createElement('input');
            input.type = 'url';
            input.className = 'desk-inline-input';
            input.placeholder = 'https://…';
            const done = () => {
                const url = input.value.trim();
                if (!url) { _render({}); return; }
                _try(_call('POST', '/api/desk/links', { url, thread_id: threadId }));
            };
            input.addEventListener('keydown', e => {
                if (e.key === 'Enter') { e.preventDefault(); done(); }
                if (e.key === 'Escape') { e.preventDefault(); _render({}); }
            });
            wrap.appendChild(input);
            wrap.appendChild(_button('Add', 'desk-btn', done));
            input.focus();
        });
        wrap.appendChild(open);
        return wrap;
    }

    function _renderQuickLinks() {
        if (!_quickEl) return;
        _quickEl.innerHTML = '';
        const done = _state.quick_links.filter(l => l.done);
        _state.quick_links.filter(l => !l.done).forEach(l => _quickEl.appendChild(_linkChip(l)));
        if (done.length) {
            const toggle = _button(_showQuickDone ? `hide ${done.length} done` : `${done.length} done ▸`,
                'desk-link-btn desk-quick-done-toggle',
                () => { _showQuickDone = !_showQuickDone; _renderQuickLinks(); },
                'Merged pull requests and quiet sessions, folded');
            toggle.id = 'desk-quick-done-toggle';
            toggle.setAttribute('aria-expanded', String(_showQuickDone));
            if (_showQuickDone) done.forEach(l => _quickEl.appendChild(_linkChip(l)));
            _quickEl.appendChild(toggle);
        }
        _quickEl.appendChild(_linkAdder(null));
    }

    // ------------------------------------------------------------------
    // Threads
    // ------------------------------------------------------------------

    /**
     * A field that edits in place. Click the text → an input with the
     * current value; Enter saves (PUT), Escape reverts. While it is open the
     * card is held against snapshots (see _onDeskState).
     */
    function _editableLine(thread, key, label, placeholder) {
        const field = thread[key] || { text: '' };
        const line = _el('div', 'desk-line');
        line.dataset.field = key;
        line.appendChild(_el('span', 'desk-line-label', label));
        const text = _el('span', 'desk-line-text', field.text || '');
        if (!field.text) {
            text.textContent = placeholder;
            text.classList.add('desk-placeholder');
        }
        text.tabIndex = 0;
        text.setAttribute('role', 'button');
        text.title = 'Click to edit';
        const startEdit = () => _beginEdit(thread, key, line, text, field.text || '');
        text.addEventListener('click', startEdit);
        text.addEventListener('keydown', e => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); startEdit(); }
        });
        line.appendChild(text);
        if (key === 'next' && field.text && !thread.archived) {
            // Finish a task: Next becomes Now, under your name, and Next
            // clears. An edit you can undo by typing, so no confirmation.
            line.appendChild(_button('↑', 'desk-promote', () => {
                _try(_call('PUT', `/api/desk/threads/${thread.id}`, { state: field.text, next: '' }));
            }, 'Promote to Now'));
        }
        const mark = _authorMark(field);
        if (mark) line.appendChild(mark);
        return line;
    }

    function _beginEdit(thread, key, line, text, value) {
        if (_editing) return;   // one edit at a time
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'desk-inline-input desk-line-input';
        input.value = value;
        input.maxLength = 280;
        _editing = { threadId: thread.id, input };
        text.replaceWith(input);
        input.focus();
        input.select();

        let finished = false;
        const finish = (save) => {
            if (finished) return;
            finished = true;
            const next = input.value;
            _editing = null;
            if (save && next.trim() !== value) {
                const body = {};
                body[key === 'state' ? 'state' : key === 'next' ? 'next' : 'name'] = next;
                _try(_call('PUT', `/api/desk/threads/${thread.id}`, body))
                    .then(() => _flushPending());
            } else {
                _flushPending(true);
            }
        };
        input.addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); finish(true); }
            if (e.key === 'Escape') { e.preventDefault(); finish(false); }
        });
        input.addEventListener('blur', () => finish(true));
    }

    /** After an edit ends, show whatever snapshot was held back, or
     *  re-render the current state so the edited card leaves edit mode. */
    function _flushPending(force) {
        if (_pendingState) {
            _state = _pendingState;
            _pendingState = null;
            _render({});
        } else if (force && _state) {
            _render({});
        }
    }

    function _threadCard(thread, opts) {
        opts = opts || {};
        const card = _el('article', 'desk-card');
        card.dataset.id = String(thread.id);
        card.dataset.kind = thread.kind || 'other';
        if (thread.stale) card.classList.add('stale');
        if (thread.archived) card.classList.add('archived');

        // The recap: on a thread that has gone quiet, the Now line (by then
        // the AI's "previously on", or the owner's own last word) moves to the
        // top of the card, above the name, in its own register. Still the
        // same editable field; only its place changes.
        const recap = Boolean(thread.stale && thread.state && thread.state.text);
        if (recap) {
            const line = _editableLine(thread, 'state', 'Previously', '');
            line.classList.add('desk-line-recap');
            card.appendChild(line);
            card.classList.add('has-recap');
        }

        // Head: kind chip, name (editable), order, archive or restore.
        const head = _el('div', 'desk-card-head');
        head.appendChild(_el('span', 'desk-kind', KIND_LABEL[thread.kind] || thread.kind || ''));
        const nameWrap = _el('div', 'desk-line desk-line-name');
        nameWrap.dataset.field = 'name';
        const name = _el('span', 'desk-name', thread.name || '');
        name.tabIndex = 0;
        name.setAttribute('role', 'button');
        name.title = 'Click to rename';
        const rename = () => _beginEdit(thread, 'name', nameWrap, name, thread.name || '');
        name.addEventListener('click', rename);
        name.addEventListener('keydown', e => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); rename(); }
        });
        nameWrap.appendChild(name);
        head.appendChild(nameWrap);
        const age = _el('span', 'desk-age desk-card-age', thread.age || '');
        if (thread.last_activity_at) age.title = new Date(thread.last_activity_at).toLocaleString();
        head.appendChild(age);
        if (thread.archived) {
            head.appendChild(_button('Restore', 'desk-btn desk-restore', () => {
                _try(_call('POST', `/api/desk/threads/${thread.id}/archive`, { archived: false }));
            }, 'Bring this thread back to the desk'));
        } else {
            // Order: up and down rather than drag, which is unreliable under
            // a thumb. The first card's up and the last card's down are inert.
            const up = _button('↑', 'desk-x desk-order desk-order-up', () => _move(thread.id, -1), 'Move up');
            const down = _button('↓', 'desk-x desk-order desk-order-down', () => _move(thread.id, 1), 'Move down');
            up.disabled = opts.index === 0;
            down.disabled = opts.index === opts.count - 1;
            head.appendChild(up);
            head.appendChild(down);
            head.appendChild(_button('⌄', 'desk-x desk-archive', () => {
                _try(_call('POST', `/api/desk/threads/${thread.id}/archive`, { archived: true }));
            }, 'Put this thread away'));
        }
        card.appendChild(head);

        if (!recap) card.appendChild(_editableLine(thread, 'state', 'Now', 'Where are you on this?'));
        card.appendChild(_editableLine(thread, 'next', 'Next', 'What comes next?'));

        // The status strip: the newest reporter's message on this thread
        // (a Claude Code session that finished, say). Source, branch, when,
        // and its title, linked to the session when the report carried one.
        // The status strip is the newest report's header: source, branch,
        // when, turns, and its first line. "View full report" opens the
        // rest in place; the pile leaves that scrap out so it isn't shown
        // twice. "Open session" goes to the session when the report had one.
        const rep = thread.latest_report;
        const reportScrap = rep && (thread.scraps || []).find(s => s.id === rep.scrap_id);
        if (rep) {
            const strip = _el('div', 'desk-strip');
            const head = _el('div', 'desk-strip-head');
            head.appendChild(_el('span', 'desk-strip-source', rep.source || 'report'));
            if (rep.branch) head.appendChild(_el('span', 'desk-strip-branch', rep.branch));
            const when = _el('span', 'desk-age', rep.age || '');
            if (rep.created_at) when.title = new Date(rep.created_at).toLocaleString();
            head.appendChild(when);
            const turns = Number(rep.turns);
            if (turns > 1) head.appendChild(_el('span', 'desk-chip', `report · ${turns} turns`));
            strip.appendChild(head);
            if (rep.title) strip.appendChild(_el('div', 'desk-strip-title', rep.title));
            const foot = _el('div', 'desk-strip-foot');
            const fullText = reportScrap ? String(reportScrap.text || '') : '';
            const body = _el('div', 'desk-strip-body hidden');
            if (fullText && fullText.trim() !== String(rep.title || '').trim()) {
                const view = _button('View full report ▾', 'desk-link-btn desk-strip-view', () => {
                    const open = body.classList.toggle('hidden');
                    view.textContent = open ? 'View full report ▾' : 'Hide report ▴';
                    view.setAttribute('aria-expanded', String(!open));
                }, 'The whole report, in place');
                view.setAttribute('aria-expanded', 'false');
                _renderInline(body, fullText);
                foot.appendChild(view);
            }
            if (rep.url && SAFE_HREF.test(String(rep.url))) {
                const a = document.createElement('a');
                a.className = 'desk-strip-open';
                a.href = rep.url;
                a.target = '_blank';
                a.rel = 'noopener noreferrer';
                a.textContent = 'Open session ↗';
                foot.appendChild(a);
            }
            if (reportScrap) {
                // The report's own Move and ×, so it is still a scrap you can
                // put elsewhere or throw away.
                const ctl = _el('span', 'desk-scrap-ctl');
                ctl.appendChild(_moveSelect(reportScrap, thread.id));
                ctl.appendChild(_confirmButton('Delete?',
                    () => _try(_call('DELETE', `/api/desk/scraps/${reportScrap.id}`)), 'Delete this report'));
                foot.appendChild(ctl);
            }
            if (foot.childNodes.length) strip.appendChild(foot);
            strip.appendChild(body);
            card.appendChild(strip);
        }

        // Link rail: links, then the thread's files as chips, then the adders.
        const rail = _el('div', 'desk-rail');
        const links = thread.links || [];
        links.filter(l => !l.done).forEach(l => rail.appendChild(_linkChip(l)));
        (thread.scraps || []).filter(s => s.source === 'file' && s.meta && s.meta.name)
            .forEach(s => rail.appendChild(_fileChip(s, thread.id)));
        rail.appendChild(_linkAdder(thread.id));
        if (!thread.archived) rail.appendChild(_filePicker(thread.id));
        card.appendChild(rail);
        const fold = _doneFold(`thread:${thread.id}`, links.filter(l => l.done), thread.archived_items || []);
        if (fold) card.appendChild(fold);
        if (!thread.archived) _dropTarget(card, thread.id);

        // Scrap pile, collapsed: everything that isn't already shown above
        // as a chip (files) or as the strip (the newest report).
        const inPile = (thread.scraps || []).filter(s =>
            !(s.source === 'file' && s.meta && s.meta.name) && !(reportScrap && s.id === reportScrap.id));
        if (inPile.length) {
            const pile = document.createElement('details');
            pile.className = 'desk-pile';
            const summary = _el('summary', 'desk-pile-summary',
                inPile.length === 1 ? '1 scrap' : `${inPile.length} scraps`);
            pile.appendChild(summary);
            const list = _el('div', 'desk-pile-list');
            inPile.forEach(s => list.appendChild(_scrapNode(s, thread.id)));
            pile.appendChild(list);
            card.appendChild(pile);
        }
        return card;
    }

    // ------------------------------------------------------------------
    // Finished work, folded
    // ------------------------------------------------------------------

    const ITEM_WORD = { link: 'Link', scrap: 'Scrap', file: 'File', report: 'Report' };

    function _clip(text, n) {
        const str = String(text || '');
        return str.length > n ? str.slice(0, n - 1).trimEnd() + '…' : str;
    }

    /**
     * The fold under a card's rail: finished work (pull requests merged or
     * closed, sessions gone quiet; the server marks them `done`) and
     * anything put away by hand, each with a Restore. Folded, never gone.
     * Whether it is open survives the snapshots that re-render the card.
     */
    function _doneFold(key, doneLinks, putAway) {
        const n = doneLinks.length + putAway.length;
        if (!n) return null;
        const fold = document.createElement('details');
        fold.className = 'desk-done';
        fold.dataset.key = key;
        fold.open = _openDone.has(key);
        fold.addEventListener('toggle', () => {
            if (fold.open) _openDone.add(key); else _openDone.delete(key);
        });
        const parts = [];
        if (doneLinks.length) parts.push(`${doneLinks.length} done`);
        if (putAway.length) parts.push(`${putAway.length} put away`);
        fold.appendChild(_el('summary', 'desk-done-summary', parts.join(' · ')));
        const body = _el('div', 'desk-done-list');
        doneLinks.forEach(l => body.appendChild(_linkChip(l)));
        putAway.forEach(item => body.appendChild(_putAwayChip(item)));
        fold.appendChild(body);
        return fold;
    }

    function _putAwayChip(item) {
        const chip = _el('span', 'desk-link desk-putaway');
        chip.dataset.id = String(item.id);
        const body = _el('span', 'desk-link-a');
        body.appendChild(_el('span', 'desk-link-kind', ITEM_WORD[item.type] || 'Item'));
        body.appendChild(_el('span', 'desk-link-label', _clip(item.label || '', 80)));
        body.title = item.label || '';
        chip.appendChild(body);
        const kind = item.type === 'link' ? 'link' : 'scrap';
        chip.appendChild(_button('Restore', 'desk-link-btn desk-restore-item', () => {
            _try(_call('POST', `/api/desk/items/${kind}/${item.id}/archive`, { archived: false }));
        }, 'Put this back on the card'));
        return chip;
    }

    // ------------------------------------------------------------------
    // The list of threads
    // ------------------------------------------------------------------

    function _newThreadForm() {
        const form = _el('div', 'desk-new-thread');
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'desk-inline-input';
        input.placeholder = 'New thread…';
        input.id = 'desk-new-name';
        input.maxLength = 280;
        const kind = document.createElement('select');
        kind.className = 'desk-file-select';
        kind.id = 'desk-new-kind';
        ['code', 'book', 'other'].forEach(k => {
            const o = _el('option', null, KIND_LABEL[k]);
            o.value = k;
            kind.appendChild(o);
        });
        const submit = () => {
            const name = input.value.trim();
            if (!name) return;
            _call('POST', '/api/desk/threads', { name, kind: kind.value })
                .then(() => { input.value = ''; })
                .catch(e => _note(String(e.message || e)));
        };
        input.addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); submit(); }
        });
        const add = _button('Add thread', 'desk-btn', submit);
        add.id = 'desk-new-add';
        form.appendChild(input);
        form.appendChild(kind);
        form.appendChild(add);
        return form;
    }

    function _move(threadId, delta) {
        const ids = _state.threads.map(t => t.id);
        const i = ids.indexOf(threadId);
        const j = i + delta;
        if (i < 0 || j < 0 || j >= ids.length) return;
        ids.splice(i, 1);
        ids.splice(j, 0, threadId);
        _try(_call('PUT', '/api/desk/threads/order', { ids }));
    }

    function _archivedSection() {
        const n = _state.archived.length;
        if (!n) return null;
        const wrap = _el('div', 'desk-archived');
        const toggle = _button(
            _showArchived ? `Hide the ${n} put away` : `Show ${n} put away`,
            'desk-link-btn desk-archived-toggle',
            () => { _showArchived = !_showArchived; _render({}); });
        toggle.id = 'desk-archived-toggle';
        toggle.setAttribute('aria-expanded', String(_showArchived));
        wrap.appendChild(toggle);
        if (_showArchived) {
            const list = _el('div', 'desk-threads desk-archived-list');
            list.id = 'desk-archived-list';
            _state.archived.forEach(t => list.appendChild(_threadCard(t, {})));
            wrap.appendChild(list);
        }
        return wrap;
    }

    function _renderThreads(hold) {
        // Keep the held card's node (an edit is open in it) IN PLACE and
        // rebuild everything around it. Not detach-and-reattach: Chrome
        // fires blur on a focused input the moment it leaves the DOM, and
        // blur is "save", so a detach would end the edit the hold exists to
        // protect.
        let held = null;
        if (hold != null) held = _threadsEl.querySelector(`.desk-card[data-id="${hold}"]`);
        Array.from(_threadsEl.children).forEach(child => {
            if (child !== held) child.remove();
        });
        if (!_state.threads.length) {
            _threadsEl.appendChild(_el('div', 'desk-empty',
                'No threads yet. A thread is one thing you are working on: a project, a book idea.'));
        }
        let passedHeld = !held;
        const count = _state.threads.length;
        _state.threads.forEach((t, index) => {
            if (held && String(t.id) === String(hold)) { passedHeld = true; return; }
            const card = _threadCard(t, { index, count });
            if (passedHeld) _threadsEl.appendChild(card);
            else _threadsEl.insertBefore(card, held);
        });
        _threadsEl.appendChild(_newThreadForm());
        const archived = _archivedSection();
        if (archived) _threadsEl.appendChild(archived);
    }

    // ------------------------------------------------------------------
    // Render
    // ------------------------------------------------------------------

    function _ensureScaffold() {
        const root = _root();
        if (!root || root.dataset.built === '1') return;
        root.dataset.built = '1';
        _trayBox = _buildTray();   // builds _quickEl into its header
        root.appendChild(_trayBox);
        _threadsEl = _el('div', 'desk-threads');
        _threadsEl.id = 'desk-threads';
        root.appendChild(_threadsEl);
    }

    function _render(opts) {
        if (!_state) return;
        _ensureScaffold();
        if (!_threadsEl) return;
        _renderTray();
        _renderQuickLinks();
        _renderThreads(opts && opts.hold);
    }

    function init() {
        _ensureScaffold();
    }

    Connection.on('desk_state', _onDeskState);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    return { init, hasState, threadCount, trayCount };
})();
