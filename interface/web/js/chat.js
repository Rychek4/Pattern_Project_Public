/**
 * Pattern Project - Chat Renderer
 *
 * Handles message display, markdown rendering, and streaming text updates.
 */

const Chat = (() => {
    const _container = () => document.getElementById('messages');
    const _chatContainer = () => document.getElementById('chat-container');

    // Streaming state
    let _streamingEl = null;       // The .message-body element being streamed into
    let _streamingMsg = null;      // The whole .message element being streamed (for header badge)
    let _streamingText = '';        // Accumulated raw text for re-rendering
    let _renderTimer = null;       // Debounce timer for streaming re-renders
    let _autoScroll = true;        // Whether to auto-scroll on new content

    // Model ID → display label (e.g. "claude-sonnet-4-6" → "Sonnet 4.6").
    // Populated from the server's state payload (config.SELECTABLE_MODELS),
    // which arrives before history replay. Unknown IDs (retired models,
    // failover-only models) fall back to the raw ID so attribution is never
    // silently wrong.
    const _modelLabels = {};

    /**
     * Register model display labels from the state payload's model_options
     * ([{id, label}, ...]) so attribution badges show friendly names.
     */
    function setModelLabels(options) {
        (options || []).forEach(o => {
            if (o && o.id) _modelLabels[o.id] = o.label || o.id;
        });
    }

    function _modelLabel(modelId) {
        return _modelLabels[modelId] || modelId;
    }

    // Configure marked
    marked.setOptions({
        breaks: true,
        gfm: true,
        highlight: function(code, lang) {
            if (lang && hljs.getLanguage(lang)) {
                try { return hljs.highlight(code, { language: lang }).value; }
                catch (e) { /* fall through */ }
            }
            return hljs.highlightAuto(code).value;
        }
    });

    /**
     * Check if the user is scrolled near the bottom.
     */
    function _isNearBottom() {
        const el = _chatContainer();
        return el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    }

    /**
     * Scroll to the bottom of the chat.
     */
    function scrollToBottom() {
        const el = _chatContainer();
        el.scrollTop = el.scrollHeight;
    }

    /**
     * Render markdown text to HTML.
     */
    function renderMarkdown(text) {
        if (!text) return '';
        try {
            return marked.parse(text);
        } catch (e) {
            console.error('Markdown render error:', e);
            return _escapeHtml(text);
        }
    }

    function _escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    /**
     * Format a timestamp for display.
     */
    function _formatTime(isoString) {
        if (!isoString) return '';
        try {
            const d = new Date(isoString);
            return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        } catch (e) {
            return '';
        }
    }

    /**
     * Create a message DOM element.
     *
     * `privateLabel` (optional) marks the message as scoped to a single
     * recipient. When set, the message gets a `.private` class and a badge
     * in the header (e.g. "🔒 private — only you can see this"). Used for /private
     * whispers (user → the AI) and the send_private tool (the AI → user) so
     * the recipient sees a clear "this isn't broadcast" affordance.
     *
     * `model` (optional) is the model ID that generated an assistant
     * message; rendered as a small attribution badge next to the timestamp.
     */
    function _createMessageEl(role, html, timestamp, senderOverride, privateLabel, model) {
        const msg = document.createElement('div');
        msg.className = `message ${role}`;
        if (privateLabel) msg.classList.add('private');

        const header = document.createElement('div');
        header.className = 'message-header';

        const sender = document.createElement('span');
        sender.className = 'message-sender';
        if (senderOverride) sender.textContent = senderOverride;
        else if (role === 'user') sender.textContent = 'User';
        else if (role === 'assistant') sender.textContent = App.aiName();
        else if (role === 'system') sender.textContent = 'System';
        else if (role === 'tool') sender.textContent = 'Tool';
        else if (role === 'error') sender.textContent = 'Error';

        const ts = document.createElement('span');
        ts.className = 'message-timestamp';
        ts.textContent = _formatTime(timestamp) || _formatTime(new Date().toISOString());

        header.appendChild(sender);
        header.appendChild(ts);

        if (model && role === 'assistant') {
            header.appendChild(_buildModelBadge(model));
        }

        if (privateLabel) {
            const badge = document.createElement('span');
            badge.className = 'message-private-badge';
            badge.textContent = privateLabel;
            badge.title = `Only you and ${App.aiName()} can see this message`;
            header.appendChild(badge);
        }

        const body = document.createElement('div');
        body.className = 'message-body';
        body.innerHTML = html;

        msg.appendChild(header);
        msg.appendChild(body);

        return msg;
    }

    /**
     * Build the model-attribution badge shown in an assistant message header.
     * Text is the friendly label; the raw model ID lives in the tooltip.
     */
    function _buildModelBadge(model) {
        const badge = document.createElement('span');
        badge.className = 'message-model';
        badge.textContent = _modelLabel(model);
        badge.title = model;
        return badge;
    }

    /**
     * Whether a URL from an image payload is one of ours: a same-origin
     * relative path under the image route. Rejects absolute URLs, schemes,
     * protocol-relative `//host` forms, and traversal.
     */
    function _isImageUrl(url) {
        return typeof url === 'string'
            && url.startsWith('/api/images/')
            && !url.startsWith('/api/images//')
            && !url.includes('..');
    }

    /**
     * Render a shared image inside a message body.
     *
     * `image` is the server's image payload: {url, thumb_url, width, height,
     * expired}. The thumbnail is what loads inline; the full-resolution
     * version opens in a new tab, which is what makes a screenshot of a
     * terminal actually readable.
     *
     * An expired image (past its retention window, swept from disk) renders
     * as a note rather than a broken thumbnail — the point is that the
     * transcript still shows something was there.
     */
    function attachImage(msgEl, image) {
        if (!msgEl || !image) return;
        const body = msgEl.querySelector('.message-body');
        if (!body) return;

        if (image.expired) {
            const note = document.createElement('div');
            note.className = 'message-image-expired';
            note.textContent = 'Image expired';
            body.prepend(note);
            return;
        }

        // Only ever point at our own image route. Nothing renders these as
        // markup (DOM APIs throughout, no innerHTML), so this isn't guarding
        // against injection — it's refusing to let a payload aim an <img> or
        // a link anywhere it likes.
        if (!_isImageUrl(image.url) || !_isImageUrl(image.thumb_url || image.url)) {
            return;
        }

        const link = document.createElement('a');
        link.className = 'message-image';
        link.href = image.url;
        link.target = '_blank';
        link.rel = 'noopener';
        link.title = 'Open full size';

        const img = document.createElement('img');
        img.src = image.thumb_url || image.url;
        img.alt = 'Shared image';
        img.loading = 'lazy';
        // Reserve the right box before the bytes land, so a replayed
        // transcript doesn't reflow as its images arrive.
        if (image.width && image.height) {
            img.width = image.width;
            img.height = image.height;
        }

        link.appendChild(img);
        body.prepend(link);
    }

    /**
     * Attach (or replace) the model badge on an already-rendered message.
     * Used when the model is only known at stream completion — the header
     * was created at stream start, before the response was attributed.
     */
    function _setModelBadge(msgEl, model) {
        if (!msgEl || !model) return;
        const header = msgEl.querySelector('.message-header');
        if (!header) return;
        const existing = header.querySelector('.message-model');
        if (existing) existing.remove();
        const ts = header.querySelector('.message-timestamp');
        const badge = _buildModelBadge(model);
        if (ts && ts.nextSibling) header.insertBefore(badge, ts.nextSibling);
        else header.appendChild(badge);
    }

    /**
     * Add a fully rendered message to the chat.
     *
     * `senderOverride` (optional) replaces the default sender label. Used by
     * user messages to show the actual speaker's display name (e.g. "Alex"
     * or "Jordan") instead of the generic "User", so a shared transcript makes
     * clear who said what. Assistant messages default to App.aiName().
     *
     * `privateLabel` (optional) marks the message as a whisper / private
     * reply and renders a small badge in the header.
     *
     * `model` (optional) attributes an assistant message to the model that
     * generated it (badge in the header).
     *
     * `turnId` (optional) anchors the message to a server processing cycle
     * (data-turn-id), so per-turn artifacts like tool display cards can find
     * it via getMessageByTurn(). Used by non-streamed responses (pulse,
     * reminder, telegram, retry); streamed responses are stamped in
     * streamStart instead.
     *
     * `messageId` (optional) is the conversation ROW id of a stored
     * assistant reply — the durable per-message key (unlike the per-cycle
     * turnId). Handing it to Replay gives the message its audio button.
     */
    function addMessage(role, text, timestamp, isHtml, senderOverride, privateLabel, model, turnId, messageId) {
        const wasNearBottom = _isNearBottom();
        const html = isHtml ? text : renderMarkdown(text);
        const el = _createMessageEl(role, html, timestamp, senderOverride, privateLabel, model);
        if (turnId) el.dataset.turnId = turnId;
        _attachReplay(el, messageId);
        _container().appendChild(el);
        if (wasNearBottom) scrollToBottom();
        return el;
    }

    /**
     * Hand an assistant message to the Replay module (per-reply audio
     * button). Guarded like voice.js's Chat reference: Replay is a lexical
     * global const, absent if replay.js didn't load — the chat must render
     * fine without it.
     */
    function _attachReplay(el, messageId) {
        if (messageId == null) return;
        if (typeof Replay !== 'undefined' && Replay.attach) {
            Replay.attach(el, messageId);
        }
    }

    /**
     * Add a system message (centered, styled differently).
     */
    function addSystemMessage(text, timestamp) {
        return addMessage('system', text, timestamp);
    }

    /**
     * Add a tool invocation to the activity strip.
     *
     * Tool calls are plumbing, not utterances — instead of one chat bubble
     * per call, consecutive invocations fold into a single collapsed strip
     * ("🔧 3 tool calls · search_emails, read_email ▸") that expands on
     * click. Grouping is by DOM adjacency: if the newest element in the
     * transcript is a strip, append to it; anything else (a message, a
     * divider) starts a fresh strip. No per-turn state, and interleaved
     * prose/tool bursts stay chronologically honest.
     *
     * `detail` arrives in two shapes: a bare input summary, or the full
     * "toolName: summary" string from _build_tool_detail (whose no-branch
     * fallback is the bare tool name). Both used to double the name in the
     * rendered line ("list_files: list_files"); strip the redundancy here.
     */
    const STRIP_SUMMARY_MAX_NAMES = 3;

    function addToolMessage(toolName, detail) {
        let d = detail || '';
        if (d === toolName) d = '';
        else if (d.startsWith(`${toolName}:`)) d = d.slice(toolName.length + 1).trim();
        const text = d ? `${toolName}: ${d}` : toolName;

        const wasNearBottom = _isNearBottom();
        const container = _container();

        let strip = container.lastElementChild;
        if (!strip || !strip.classList.contains('tool-strip')) {
            strip = _createToolStrip();
            container.appendChild(strip);
        }

        const item = document.createElement('div');
        item.className = 'tool-strip-item';
        item.textContent = text;
        strip.querySelector('.tool-strip-items').appendChild(item);

        _updateStripSummary(strip, toolName);
        if (wasNearBottom) scrollToBottom();
        return strip;
    }

    function _createToolStrip() {
        const strip = document.createElement('div');
        strip.className = 'tool-strip';

        const header = document.createElement('button');
        header.className = 'tool-strip-header';
        header.type = 'button';
        header.setAttribute('aria-expanded', 'false');
        header.addEventListener('click', () => {
            const expanded = strip.classList.toggle('expanded');
            header.setAttribute('aria-expanded', String(expanded));
            strip.querySelector('.tool-strip-items').hidden = !expanded;
        });
        strip.appendChild(header);

        const items = document.createElement('div');
        items.className = 'tool-strip-items';
        items.hidden = true;
        strip.appendChild(items);

        return strip;
    }

    function _updateStripSummary(strip, toolName) {
        // Distinct tool names in first-seen order, tracked on the element so
        // the strip needs no module-level state.
        let names;
        try {
            names = JSON.parse(strip.dataset.toolNames || '[]');
        } catch (e) {
            names = [];
        }
        if (!names.includes(toolName)) names.push(toolName);
        strip.dataset.toolNames = JSON.stringify(names);

        const count = strip.querySelectorAll('.tool-strip-item').length;
        const shown = names.slice(0, STRIP_SUMMARY_MAX_NAMES).join(', ')
            + (names.length > STRIP_SUMMARY_MAX_NAMES ? ', …' : '');
        const label = count === 1 ? 'tool call' : 'tool calls';
        strip.querySelector('.tool-strip-header').textContent =
            `🔧 ${count} ${label} · ${shown}`;
    }

    /**
     * Begin streaming an assistant response.
     *
     * `turnId` (optional) is the server's opaque per-cycle ID (stream_start's
     * turn_id field). Stamped as data-turn-id on the message element so
     * per-turn artifacts arriving on other channels (tool display cards) can
     * anchor to this bubble via getMessageByTurn().
     */
    function streamStart(timestamp, turnId) {
        _autoScroll = _isNearBottom();
        _streamingText = '';

        const el = _createMessageEl('assistant', '', timestamp);
        if (turnId) el.dataset.turnId = turnId;
        _container().appendChild(el);
        _streamingMsg = el;
        _streamingEl = el.querySelector('.message-body');

        if (_autoScroll) scrollToBottom();
    }

    /**
     * Append a text chunk to the streaming message.
     */
    function streamChunk(text) {
        if (!_streamingEl) return;

        _streamingText += text;

        // Debounced re-render: update at most every 80ms during streaming
        if (!_renderTimer) {
            _renderTimer = setTimeout(() => {
                _renderTimer = null;
                if (_streamingEl) {
                    _streamingEl.innerHTML = renderMarkdown(_streamingText);
                }
                if (_autoScroll) scrollToBottom();
            }, 80);
        }
    }

    /**
     * Finalize the streaming message with the complete text.
     *
     * `model` (optional) is only known once the response completes (failover
     * can swap models mid-request), so the attribution badge is attached to
     * the header here rather than at streamStart.
     *
     * `messageId` (optional) is the stored reply's conversation row id,
     * also only known at completion — it keys the audio replay button.
     */
    function streamComplete(fullText, model, messageId) {
        if (_renderTimer) {
            clearTimeout(_renderTimer);
            _renderTimer = null;
        }

        // Use the full text from the server (authoritative)
        const text = fullText || _streamingText;

        if (_streamingEl) {
            _streamingEl.innerHTML = renderMarkdown(text);
            // Apply syntax highlighting to code blocks
            _streamingEl.querySelectorAll('pre code').forEach(block => {
                hljs.highlightElement(block);
            });
            _setModelBadge(_streamingMsg, model);
            _attachReplay(_streamingMsg, messageId);
        } else if (text) {
            // No streaming bubble was created (e.g., error before stream_start).
            // Fall back to adding as a regular message.
            addMessage('assistant', text, null, false, null, null, model, null, messageId);
        }

        _streamingEl = null;
        _streamingMsg = null;
        _streamingText = '';

        if (_autoScroll) scrollToBottom();
    }

    /**
     * Drop the streaming bubble a non-streamed cycle opened at stream_start.
     *
     * Pulses and reminders emit stream_start but never stream: their reply
     * arrives whole on response_complete as a new message, so the bubble
     * opened at stream_start was left behind empty under every one of them.
     * Only removed while it is still empty, so nothing that streamed into it
     * is ever lost.
     */
    function discardStream() {
        if (_renderTimer) {
            clearTimeout(_renderTimer);
            _renderTimer = null;
        }
        if (_streamingMsg && !_streamingText) {
            _streamingMsg.remove();
        }
        _streamingEl = null;
        _streamingMsg = null;
        _streamingText = '';
    }

    /**
     * Show a clarification request with clickable option buttons.
     * onSelect(option) is called when user clicks an option.
     */
    function showClarification(data, onSelect) {
        const question = data.question || 'Please choose an option:';
        const options = data.options || [];
        const context = data.context || '';

        let html = renderMarkdown(question);
        if (context) {
            html += `<p style="color:var(--text-secondary);font-size:0.85em">${_escapeHtml(context)}</p>`;
        }
        html += '<div class="clarification-options">';
        options.forEach((opt, i) => {
            html += `<button class="clarification-btn" data-option="${_escapeHtml(opt)}">${_escapeHtml(opt)}</button>`;
        });
        html += '</div>';

        const el = addMessage('assistant', html, null, true);

        // Attach click handlers
        el.querySelectorAll('.clarification-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                const option = btn.getAttribute('data-option');
                // Disable all buttons after selection
                el.querySelectorAll('.clarification-btn').forEach(b => {
                    b.disabled = true;
                    b.style.opacity = '0.5';
                });
                btn.style.opacity = '1';
                btn.style.borderColor = 'var(--interactive)';
                onSelect(option);
            });
        });
    }

    /**
     * Replay a batch of stored messages into the transcript.
     *
     * Each item is a plain object from the server's `history` event:
     *   { role, text, timestamp, sender, private_label, ... }
     * Rendering goes through the same addMessage() path as live messages, so
     * markdown, sender labels, and private badges stay consistent. The payload
     * is read field-by-field (not positionally), so future message kinds can
     * add fields here without breaking older clients.
     *
     * Replaces any existing content and marks the boundary where live messages
     * will resume, then scrolls to the bottom.
     */
    function loadHistory(items) {
        clear();
        if (!items || !items.length) return;

        items.forEach(m => {
            if (!m) return;
            const el = addMessage(
                m.role,
                m.text || '',
                m.timestamp,
                false,
                m.sender,
                m.private_label,
                m.model,
                // History anchors use the conversation row id (h_<id>) so
                // replayed display attachments can find their message the
                // same way live cards find theirs (getMessageByTurn).
                m.id != null ? `h_${m.id}` : undefined,
                // The bare row id keys the audio replay button (Replay
                // itself ignores non-assistant messages).
                m.id
            );
            if (m.image) attachImage(el, m.image);
        });

        // Boundary marker so replayed history reads as distinct from the live
        // conversation that follows.
        const divider = document.createElement('div');
        divider.className = 'history-divider';
        divider.textContent = 'Earlier messages above';
        _container().appendChild(divider);

        scrollToBottom();
    }

    /**
     * Find the message element anchored to a server turn ID, or null.
     * Turn IDs are opaque engine-minted tokens (no user content), but they
     * pass through CSS.escape anyway so a malformed value can't break the
     * selector.
     */
    function getMessageByTurn(turnId) {
        if (!turnId) return null;
        // LAST match, not first: a turn ID can legitimately stamp more than
        // one element — non-streamed cycles (pulse/reminder/telegram) create
        // a streaming bubble at stream_start AND a final message at
        // response_complete. Per-turn artifacts (cards) belong under the
        // completed reply, which is always the newest holder of the ID.
        const matches = _container().querySelectorAll(
            `.message[data-turn-id="${CSS.escape(turnId)}"]`
        );
        return matches.length ? matches[matches.length - 1] : null;
    }

    /**
     * Clear all messages.
     */
    function clear() {
        _container().innerHTML = '';
        _streamingEl = null;
        _streamingMsg = null;
        _streamingText = '';
    }

    // Track auto-scroll on user scroll
    document.addEventListener('DOMContentLoaded', () => {
        const cc = _chatContainer();
        if (cc) {
            cc.addEventListener('scroll', () => {
                _autoScroll = _isNearBottom();
            });
        }
    });

    return {
        addMessage,
        attachImage,
        addSystemMessage,
        addToolMessage,
        streamStart,
        streamChunk,
        streamComplete,
        discardStream,
        showClarification,
        scrollToBottom,
        getMessageByTurn,
        loadHistory,
        clear,
        renderMarkdown,
        setModelLabels,
    };
})();
