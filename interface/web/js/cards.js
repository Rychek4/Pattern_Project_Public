/**
 * Pattern Project - Tool Display Cards
 *
 * Renders typed tool_display payloads as compact cards inline under the
 * message they belong to (anchored by turn_id, stamped on the streaming
 * bubble by Chat.streamStart). The card-surface renderers for the initial
 * view set live here too; canvas-surface renderers live in canvas.js.
 *
 * Resilience rules:
 * - Cards augment prose, never replace it. Every failure path drops the
 *   payload and leaves chat untouched.
 * - Unknown view/version => silent drop (server may ship ahead of client).
 * - DOM via createElement/textContent only — no innerHTML with tool data.
 */

const Cards = (() => {
    // turn_id -> [payloads] awaiting the cycle's completed reply. Payloads
    // ALWAYS queue here until response_complete: attaching on arrival would
    // bind cards to the in-progress element holding the turn ID — for
    // non-streamed cycles (pulse/reminder/telegram) that's an abandoned
    // streaming bubble, not the final message. Deferring also puts cards
    // below the prose they support, the correct reading order.
    const _pending = new Map();

    function _onToolDisplay(msg) {
        const payload = msg.payload;
        if (!payload || !payload.view) return;
        const turnId = msg.turn_id;
        if (!_pending.has(turnId)) _pending.set(turnId, []);
        _pending.get(turnId).push(payload);
    }

    /**
     * Attach one payload to its anchored message. Returns true when the
     * payload is consumed (rendered OR deliberately dropped); false only
     * when the anchor doesn't exist yet and the payload should be queued.
     */
    function _tryAttach(turnId, payload) {
        const render = Views.resolve(payload.view, payload.version, 'card');
        if (!render) return true; // unknown view/version/surface: drop silently

        // Direct reference: chat.js loads before cards.js (index.html script
        // order), and top-level consts are NOT window properties, so a
        // window.Chat guard would always fail.
        const msgEl = Chat.getMessageByTurn(turnId);
        if (!msgEl) return false;

        let slot = msgEl.querySelector('.message-cards');
        if (!slot) {
            slot = document.createElement('div');
            slot.className = 'message-cards';
            msgEl.appendChild(slot);
        }
        try {
            const node = render(payload.data || {});
            if (node) slot.appendChild(node);
        } catch (e) {
            console.error(`Card render failed for view '${payload.view}':`, e);
        }
        return true;
    }

    // Flush queued payloads once the completed reply exists. Our handlers
    // register before app.js's (script order), so on the same event the
    // anchor is created AFTER we run — defer to the next macrotask, which
    // runs after app.js's synchronous handler has called into Chat.
    function _flushSoon() {
        setTimeout(() => {
            for (const [turnId, list] of Array.from(_pending.entries())) {
                const remaining = list.filter(p => !_tryAttach(turnId, p));
                if (remaining.length) _pending.set(turnId, remaining);
                else _pending.delete(turnId);
            }
        }, 0);
    }

    function _onProcessingComplete() {
        // Last flush for this cycle, then drop anything still unanchored
        // (e.g. errored turns that never got a bubble). Two macrotasks so
        // the flush above runs first.
        _flushSoon();
        setTimeout(() => _pending.clear(), 0);
    }

    /**
     * Replay persisted card attachments onto history messages. Our handler
     * registers before app.js's (script order), so the messages don't exist
     * yet when the event fires — defer one macrotask, same as _flushSoon.
     * One-shot: nothing queues; a missing anchor (message elided from the
     * window) just drops the card.
     */
    let _historyDone = false;

    function _onHistory(msg) {
        // Mirror app.js's once-per-page-load guard: the server re-sends
        // history on every reconnect, but Chat only renders it once — a
        // second pass here would stack duplicate cards on those messages.
        if (_historyDone) return;
        _historyDone = true;
        const items = msg.messages || [];
        setTimeout(() => {
            items.forEach(item => {
                if (!item || item.id == null || !Array.isArray(item.attachments)) return;
                item.attachments.forEach(p => {
                    if (p && p.view) _tryAttach(`h_${item.id}`, p);
                });
            });
        }, 0);
    }

    // ------------------------------------------------------------------
    // Card renderers (surface: 'card')
    // ------------------------------------------------------------------

    function _metaSpan(text) {
        const span = document.createElement('span');
        span.className = 'tool-card-meta';
        span.textContent = text;
        return span;
    }

    /**
     * memory_results v1: {query, items: [{id, type, snippet, when, score}]}
     * A scannable index of what recall surfaced — the prose carries meaning,
     * the card carries the receipts (IDs are chainable via explore_from).
     * NOTE: hidden by default server-side (TOOL_DISPLAY_HIDDEN_VIEWS —
     * memory retrieval broadcast raw would bypass the AI's privacy judgment);
     * the renderer stays registered for when the operator re-enables it.
     */
    const MEMORY_CARD_MAX_ITEMS = 6;

    function _renderMemoryResults(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card memory-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = data.query
            ? `Memories · “${data.query}”`
            : 'Memories';
        card.appendChild(title);

        items.slice(0, MEMORY_CARD_MAX_ITEMS).forEach(item => {
            const row = document.createElement('div');
            row.className = 'memory-card-item';

            const idChip = document.createElement('span');
            idChip.className = 'memory-card-id';
            idChip.textContent = `#${item.id}`;
            row.appendChild(idChip);

            const snippet = document.createElement('span');
            snippet.className = 'memory-card-snippet';
            snippet.textContent = item.snippet || '';
            row.appendChild(snippet);

            const metaParts = [];
            if (item.type && item.type !== 'memory') metaParts.push(item.type);
            if (item.when) metaParts.push(item.when);
            if (typeof item.score === 'number') metaParts.push(item.score.toFixed(2));
            if (metaParts.length) row.appendChild(_metaSpan(metaParts.join(' · ')));

            card.appendChild(row);
        });

        if (items.length > MEMORY_CARD_MAX_ITEMS) {
            const more = document.createElement('div');
            more.className = 'tool-card-meta';
            more.textContent = `+${items.length - MEMORY_CARD_MAX_ITEMS} more in retrieval`;
            card.appendChild(more);
        }

        return card;
    }

    /**
     * file_share v1: {filename, url, expires_label}
     * Download chip for a signed, time-limited URL minted by share_file.
     */
    function _renderFileShare(data) {
        const url = data.url || '';
        // Same-origin relative paths or explicit http(s) only — a defensive
        // gate even though the URL is server-minted, so a bad payload can
        // never become a javascript: link.
        if (!/^(\/|https?:\/\/)/.test(url)) return null;

        const card = document.createElement('div');
        card.className = 'tool-card file-card';

        const link = document.createElement('a');
        link.className = 'file-card-link';
        link.href = url;
        link.textContent = `📎 ${data.filename || 'Download'}`;
        link.target = '_blank';
        link.rel = 'noopener';
        card.appendChild(link);

        if (data.expires_label) {
            card.appendChild(_metaSpan(`expires ${data.expires_label}`));
        }
        return card;
    }

    /**
     * calendar_events v1: {range_label, items: [{title, start, end,
     * location, recurring}]}. Long ranges are capped; the prose (and the
     * pulse calendar) carry the full list.
     */
    const CALENDAR_CARD_MAX_ITEMS = 12;

    function _formatEventTime(iso) {
        if (!iso) return '';
        const d = new Date(iso);
        if (isNaN(d.getTime())) return iso; // all-day events arrive as bare dates
        return d.toLocaleString([], {
            month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
        });
    }

    function _renderCalendarEvents(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card calendar-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = data.range_label
            ? `Calendar · ${data.range_label}`
            : 'Calendar';
        card.appendChild(title);

        items.slice(0, CALENDAR_CARD_MAX_ITEMS).forEach(item => {
            const row = document.createElement('div');
            row.className = 'calendar-card-item';

            const when = document.createElement('span');
            when.className = 'calendar-card-when';
            when.textContent = _formatEventTime(item.start);
            row.appendChild(when);

            const name = document.createElement('span');
            name.className = 'calendar-card-title-text';
            name.textContent = item.title || '(No title)';
            row.appendChild(name);

            const metaParts = [];
            if (item.location) metaParts.push(item.location);
            if (item.recurring) metaParts.push('recurring');
            if (metaParts.length) row.appendChild(_metaSpan(metaParts.join(' · ')));

            card.appendChild(row);
        });

        if (items.length > CALENDAR_CARD_MAX_ITEMS) {
            const more = document.createElement('div');
            more.className = 'tool-card-meta';
            more.textContent = `+${items.length - CALENDAR_CARD_MAX_ITEMS} more`;
            card.appendChild(more);
        }
        return card;
    }

    /**
     * reminders v1: {items: [{id, text, when, status: "due"|"pending"}]}.
     * Read-only: the card carries no snooze/complete actions.
     */
    function _renderReminders(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card reminders-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = 'Reminders';
        card.appendChild(title);

        items.forEach(item => {
            const row = document.createElement('div');
            row.className = 'reminder-card-item';
            if (item.status === 'due') row.classList.add('due');

            const idChip = document.createElement('span');
            idChip.className = 'memory-card-id';
            idChip.textContent = `I-${item.id}`;
            row.appendChild(idChip);

            const text = document.createElement('span');
            text.className = 'reminder-card-text';
            text.textContent = item.text || '';
            row.appendChild(text);

            if (item.when) row.appendChild(_metaSpan(item.when));
            card.appendChild(row);
        });
        return card;
    }

    /**
     * search_receipt v1: {kind: "memories"|"narrative", query, count}
     * The receipt, not the shopping bag: proof a search ran and how much it
     * found, with the contents left to the AI's prose (its editorial judgment
     * is the privacy layer for memory/journal retrieval).
     */
    const RECEIPT_KIND_LABELS = {
        memories: 'memories',
        narrative: 'narrative',
    };

    function _renderSearchReceipt(data) {
        const count = data.count;
        if (typeof count !== 'number' || count < 1) return null;

        const card = document.createElement('div');
        card.className = 'tool-card receipt-card';

        const line = document.createElement('div');
        line.className = 'receipt-card-line';
        const kind = RECEIPT_KIND_LABELS[data.kind] || 'archives';
        line.textContent = data.query
            ? `🔍 Searched ${kind} · “${data.query}” · ${count} found`
            : `🔍 Searched ${kind} · ${count} found`;
        card.appendChild(line);
        return card;
    }

    /**
     * email_results v1: {query, items: [{subject, from, date, unread}]}
     * Scannable index of an inbox search — sender/subject/date only, no
     * preview text by design.
     */
    const EMAIL_CARD_MAX_ITEMS = 10;

    /** "Robin Hale <robin@example.com>" -> "Robin Hale" */
    function _senderName(from) {
        const name = (from || '').replace(/<[^>]*>/g, '').replace(/["']/g, '').trim();
        return name || (from || '').trim();
    }

    /** RFC 2822 date header -> "Jun 4" (raw string when unparseable). */
    function _formatEmailDate(raw) {
        if (!raw) return '';
        const d = new Date(raw);
        if (isNaN(d.getTime())) return raw.length > 16 ? raw.slice(0, 16) : raw;
        const opts = { month: 'short', day: 'numeric' };
        if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
        return d.toLocaleDateString([], opts);
    }

    function _renderEmailResults(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card email-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = data.query
            ? `Email · “${data.query}”`
            : 'Email';
        card.appendChild(title);

        items.slice(0, EMAIL_CARD_MAX_ITEMS).forEach(item => {
            const row = document.createElement('div');
            row.className = 'email-card-item';
            if (item.unread) row.classList.add('unread');

            const from = document.createElement('span');
            from.className = 'email-card-from';
            from.textContent = _senderName(item.from);
            row.appendChild(from);

            const subject = document.createElement('span');
            subject.className = 'email-card-subject';
            subject.textContent = item.subject || '(no subject)';
            row.appendChild(subject);

            const when = _formatEmailDate(item.date);
            if (when) row.appendChild(_metaSpan(when));

            card.appendChild(row);
        });

        if (items.length > EMAIL_CARD_MAX_ITEMS) {
            const more = document.createElement('div');
            more.className = 'tool-card-meta';
            more.textContent = `+${items.length - EMAIL_CARD_MAX_ITEMS} more`;
            card.appendChild(more);
        }
        return card;
    }

    /**
     * email_message v1: {subject, from, to, date, attachment_count}
     * Header chip for a single opened email; the body stays in prose.
     */
    function _renderEmailMessage(data) {
        if (!data.subject && !data.from) return null;

        const card = document.createElement('div');
        card.className = 'tool-card email-card';

        const subject = document.createElement('div');
        subject.className = 'tool-card-title';
        subject.textContent = `✉️ ${data.subject || '(no subject)'}`;
        card.appendChild(subject);

        const metaParts = [];
        if (data.from) metaParts.push(`from ${_senderName(data.from)}`);
        if (data.to) metaParts.push(`to ${_senderName(data.to)}`);
        const when = _formatEmailDate(data.date);
        if (when) metaParts.push(when);
        if (data.attachment_count) {
            metaParts.push(`📎 ${data.attachment_count}`);
        }
        if (metaParts.length) card.appendChild(_metaSpan(metaParts.join(' · ')));
        return card;
    }

    /**
     * file_list v1: {path, dirs: [name], files: [{name, size}]}
     */
    const FILE_LIST_MAX_ITEMS = 12;

    function _formatFileSize(bytes) {
        if (typeof bytes !== 'number' || bytes <= 0) return '';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    function _renderFileList(data) {
        const dirs = Array.isArray(data.dirs) ? data.dirs : [];
        const files = Array.isArray(data.files) ? data.files : [];
        if (!dirs.length && !files.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card filelist-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = `Files · ${data.path || '/'}`;
        card.appendChild(title);

        // Dirs first (mirrors the prose listing), then files; one shared cap.
        const rows = dirs.map(name => ({ icon: '📁', name, meta: '' }))
            .concat(files.map(f => ({
                icon: '📄', name: f.name, meta: _formatFileSize(f.size),
            })));

        rows.slice(0, FILE_LIST_MAX_ITEMS).forEach(r => {
            const row = document.createElement('div');
            row.className = 'filelist-card-item';

            const name = document.createElement('span');
            name.className = 'filelist-card-name';
            name.textContent = `${r.icon} ${r.name}`;
            row.appendChild(name);

            if (r.meta) row.appendChild(_metaSpan(r.meta));
            card.appendChild(row);
        });

        if (rows.length > FILE_LIST_MAX_ITEMS) {
            const more = document.createElement('div');
            more.className = 'tool-card-meta';
            more.textContent = `+${rows.length - FILE_LIST_MAX_ITEMS} more`;
            card.appendChild(more);
        }
        return card;
    }

    /**
     * watches v1: {items: [{id, question, answer, cadence, status}]}
     */
    function _renderWatches(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card watches-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = 'Watches';
        card.appendChild(title);

        items.forEach(item => {
            const row = document.createElement('div');
            row.className = 'watch-card-item';
            if (item.status && item.status !== 'active') row.classList.add('inactive');

            const idChip = document.createElement('span');
            idChip.className = 'memory-card-id';
            idChip.textContent = `W-${item.id}`;
            row.appendChild(idChip);

            const question = document.createElement('span');
            question.className = 'watch-card-question';
            question.textContent = item.question || '';
            row.appendChild(question);

            const metaParts = [];
            if (item.answer) metaParts.push(`→ ${item.answer}`);
            if (item.cadence) metaParts.push(item.cadence);
            if (item.status && item.status !== 'active') metaParts.push(item.status);
            if (metaParts.length) row.appendChild(_metaSpan(metaParts.join(' · ')));

            card.appendChild(row);
        });
        return card;
    }

    /**
     * blog_posts v1: {items: [{title, date, status, slug}]}
     */
    const BLOG_CARD_MAX_ITEMS = 10;

    function _renderBlogPosts(data) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) return null;

        const card = document.createElement('div');
        card.className = 'tool-card blog-card';

        const title = document.createElement('div');
        title.className = 'tool-card-title';
        title.textContent = 'Blog posts';
        card.appendChild(title);

        items.slice(0, BLOG_CARD_MAX_ITEMS).forEach(item => {
            const row = document.createElement('div');
            row.className = 'blog-card-item';

            const status = document.createElement('span');
            status.className = 'blog-card-status';
            status.textContent = item.status === 'published' ? '●' : '○';
            status.title = item.status || '';
            row.appendChild(status);

            const name = document.createElement('span');
            name.className = 'blog-card-title-text';
            name.textContent = item.title || '(untitled)';
            row.appendChild(name);

            const metaParts = [];
            if (item.date) metaParts.push(item.date);
            if (item.status) metaParts.push(item.status);
            if (metaParts.length) row.appendChild(_metaSpan(metaParts.join(' · ')));

            card.appendChild(row);
        });

        if (items.length > BLOG_CARD_MAX_ITEMS) {
            const more = document.createElement('div');
            more.className = 'tool-card-meta';
            more.textContent = `+${items.length - BLOG_CARD_MAX_ITEMS} more`;
            card.appendChild(more);
        }
        return card;
    }

    Views.register('memory_results', { card: _renderMemoryResults });
    Views.register('file_share', { card: _renderFileShare });
    Views.register('calendar_events', { card: _renderCalendarEvents });
    Views.register('reminders', { card: _renderReminders });
    Views.register('search_receipt', { card: _renderSearchReceipt });
    Views.register('email_results', { card: _renderEmailResults });
    Views.register('email_message', { card: _renderEmailMessage });
    Views.register('file_list', { card: _renderFileList });
    Views.register('watches', { card: _renderWatches });
    Views.register('blog_posts', { card: _renderBlogPosts });

    // Self-register on the connection bus (the Process/Presence idiom) so
    // app.js gains no responsibilities for the card layer.
    // No stream_start flush: payloads wait for the completed reply (see
    // _pending above) — response_complete is the earliest correct anchor.
    Connection.on('tool_display', _onToolDisplay);
    Connection.on('response_complete', _flushSoon);
    Connection.on('processing_complete', _onProcessingComplete);
    Connection.on('history', _onHistory);

    return {};
})();
