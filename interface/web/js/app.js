/**
 * Pattern Project - Main Application
 *
 * Wires WebSocket events to Chat display, manages UI state,
 * handles user input, settings, and theme switching.
 */

document.addEventListener('DOMContentLoaded', () => {
    // =====================================================================
    // DOM references
    // =====================================================================
    const chatInput = document.getElementById('chat-input');
    const sendBtn = document.getElementById('send-btn');
    const cancelBtn = document.getElementById('cancel-btn');
    const statusText = document.getElementById('status-text');
    const statusBar = document.getElementById('status-bar');
    const sessionTimer = document.getElementById('session-timer');
    const modelSelect = document.getElementById('model-select');
    const conversationEffortSelect = document.getElementById('conversation-effort-select');
    const actionPulseModelSelect = document.getElementById('action-pulse-model-select');
    const actionPulseEffortSelect = document.getElementById('action-pulse-effort-select');
    const pulseTypeSelect = document.getElementById('pulse-type-select');
    const pulseNowBtn = document.getElementById('pulse-now-btn');
    const pulseEnabledToggle = document.getElementById('pulse-enabled-toggle');
    const themeToggle = document.getElementById('theme-toggle');
    const logoutBtn = document.getElementById('logout-btn');
    const imagePreview = document.getElementById('image-preview');
    const imagePreviewText = document.getElementById('image-preview-text');
    const imagePreviewClear = document.getElementById('image-preview-clear');
    const filePreview = document.getElementById('file-preview');
    const filePreviewText = document.getElementById('file-preview-text');
    const filePreviewClear = document.getElementById('file-preview-clear');
    const attachBtn = document.getElementById('attach-btn');
    const fileInput = document.getElementById('file-input');

    // =====================================================================
    // State
    // =====================================================================
    let isProcessing = false;
    let sessionStart = Date.now();
    let pendingImage = null;   // base64 string (no prefix)
    let pendingImageType = null;  // MIME type (e.g. "image/png")
    let pendingFile = null;    // relative drawer path of an uploaded file (e.g. "recent_downloads/notes.txt")

    // Extensions accepted for drop/paste upload — mirrors FILE_ALLOWED_EXTENSIONS server-side.
    const ALLOWED_FILE_EXTENSIONS = ['.txt', '.md', '.json', '.csv'];
    let sessionTimerInterval = null;
    // Per-model effort capabilities, supplied by the server in the 'state'
    // payload ({ "<model-id>": { effort_levels: [...], effort_default: "..." } }).
    let modelCapabilities = {};

    // =====================================================================
    // Model / effort dropdown helpers
    // =====================================================================
    // Fill a model <select> from the server's option list and select `selected`.
    // Falls back to adding an ad-hoc option if `selected` isn't in the list
    // (e.g. a model set via env var that isn't in SELECTABLE_MODELS).
    function populateModelOptions(selectEl, options, selected) {
        selectEl.innerHTML = '';
        let hasSelected = false;
        options.forEach(({ id, label }) => {
            const opt = document.createElement('option');
            opt.value = id;
            opt.textContent = label || id;
            selectEl.appendChild(opt);
            if (id === selected) hasSelected = true;
        });
        if (selected && !hasSelected) {
            const opt = document.createElement('option');
            opt.value = selected;
            opt.textContent = selected;
            selectEl.appendChild(opt);
        }
        if (selected) selectEl.value = selected;
    }

    // Fill an effort <select> with the levels the given model supports, then
    // select `desired` if still valid, else the model's default. Returns the
    // level actually selected (or null if the model has no effort control, in
    // which case the dropdown is disabled). The returned value lets the caller
    // persist a level that had to change because the model changed.
    function populateEffortOptions(selectEl, modelId, desired) {
        const caps = modelCapabilities[modelId] || {};
        const levels = caps.effort_levels || [];
        selectEl.innerHTML = '';
        if (!levels.length) {
            selectEl.disabled = true;
            return null;
        }
        selectEl.disabled = false;
        levels.forEach((lvl) => {
            const opt = document.createElement('option');
            opt.value = lvl;
            opt.textContent = lvl;
            selectEl.appendChild(opt);
        });
        const chosen = (desired && levels.includes(desired))
            ? desired
            : (caps.effort_default || levels[levels.length - 1]);
        selectEl.value = chosen;
        return chosen;
    }
    let historyLoaded = false;  // Replay history only once per page load

    // =====================================================================
    // Theme
    // =====================================================================
    // Dark (Everforest) is the default; the header button swaps to light
    // (Sepia). Syntax highlighting follows [data-theme] through the theme
    // variables, so there is no highlight.js stylesheet to swap here.
    function initTheme() {
        const saved = localStorage.getItem('pattern-theme') || 'dark';
        document.documentElement.setAttribute('data-theme', saved);
        updateThemeIcon(saved);
    }

    function toggleTheme() {
        const current = document.documentElement.getAttribute('data-theme');
        const next = current === 'dark' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', next);
        localStorage.setItem('pattern-theme', next);
        updateThemeIcon(next);
    }

    function updateThemeIcon(theme) {
        themeToggle.textContent = theme === 'dark' ? '\u263E' : '\u2600';
    }

    initTheme();

    // =====================================================================
    // Session timer
    // =====================================================================
    function updateSessionTimer() {
        const elapsed = Math.floor((Date.now() - sessionStart) / 1000);
        const h = Math.floor(elapsed / 3600);
        const m = Math.floor((elapsed % 3600) / 60);
        const s = elapsed % 60;
        if (h > 0) {
            sessionTimer.textContent = `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
        } else {
            sessionTimer.textContent = `${m}:${String(s).padStart(2, '0')}`;
        }
    }

    sessionTimerInterval = setInterval(updateSessionTimer, 1000);
    updateSessionTimer();

    // =====================================================================
    // Status helpers
    // =====================================================================
    function setStatus(text, type) {
        statusText.textContent = text;
        statusBar.className = type || '';
    }

    function setProcessing(processing) {
        isProcessing = processing;
        chatInput.disabled = processing;
        sendBtn.disabled = processing;
        attachBtn.disabled = processing;
        pulseNowBtn.disabled = processing;

        if (processing) {
            sendBtn.classList.add('hidden');
            cancelBtn.classList.remove('hidden');
            setStatus(`${App.aiName()} is thinking...`, 'thinking');
        } else {
            cancelBtn.classList.add('hidden');
            sendBtn.classList.remove('hidden');
            setStatus('Ready', '');
            chatInput.focus();
        }
    }

    // =====================================================================
    // Input handling
    // =====================================================================

    // Auto-resize textarea
    chatInput.addEventListener('input', () => {
        chatInput.style.height = 'auto';
        chatInput.style.height = Math.min(chatInput.scrollHeight, 150) + 'px';
    });

    // Send on Enter (Shift+Enter for newline)
    chatInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            sendMessage();
        }
    });

    sendBtn.addEventListener('click', sendMessage);

    cancelBtn.addEventListener('click', () => {
        Connection.send({ type: 'cancel' });
    });

    function sendMessage() {
        const text = chatInput.value.trim();
        if (!text && !pendingImage && !pendingFile) return;

        // Debug command: force an immediate watch check (admin-only server-side).
        // Independent of the engine, so it works even while a response streams.
        if (text.toLowerCase() === '/watchupdate') {
            Connection.send({ type: 'watch_update_now' });
            Chat.addSystemMessage('\u{1f441}\u{fe0f} Running watch check…');
            chatInput.value = '';
            chatInput.style.height = 'auto';
            clearPendingImage();
            clearPendingFile();
            return;
        }

        if (isProcessing) return;

        const msg = { type: 'chat', text: text };
        if (pendingImage) {
            msg.image = pendingImage;
            if (pendingImageType) {
                msg.image_media_type = pendingImageType;
            }
        }
        if (pendingFile) {
            msg.file_ref = pendingFile;
        }

        Connection.send(msg);
        chatInput.value = '';
        chatInput.style.height = 'auto';
        clearPendingImage();
        clearPendingFile();
    }

    // =====================================================================
    // Attachment intake (paste, drag & drop, and the + button)
    // =====================================================================
    // One router for every way a file arrives: images go to the inline image
    // slot, whitelisted documents go up to the drawer. Returns whether the
    // file was claimed, so the caller can decide what an unclaimed file means
    // — drop and paste hand it back to the browser, the picker complains.
    function attachFile(file) {
        if (!file) return false;
        if (file.type && file.type.startsWith('image/')) {
            readImageFile(file);
            return true;
        }
        if (hasAllowedExtension(file.name)) {
            uploadFile(file);
            return true;
        }
        return false;
    }

    chatInput.addEventListener('paste', (e) => {
        const items = e.clipboardData && e.clipboardData.items;
        if (!items) return;

        for (const item of items) {
            if (item.kind !== 'file' && !item.type.startsWith('image/')) continue;
            if (attachFile(item.getAsFile())) {
                e.preventDefault();
                return;
            }
        }
    });

    // Also support drag & drop
    chatInput.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'copy';
    });

    chatInput.addEventListener('drop', (e) => {
        const files = e.dataTransfer && e.dataTransfer.files;
        if (!files || !files.length) return;

        for (const file of files) {
            if (attachFile(file)) {
                e.preventDefault();
                return;
            }
        }
    });

    // The + button reaches those same two paths by tap. A phone has nothing to
    // drag from and no clipboard file to paste, so without it the attachment
    // feature is desktop-only. The <input type="file"> behind the button is
    // hidden because it can't be styled; the button forwards the click.
    attachBtn.addEventListener('click', () => fileInput.click());

    fileInput.addEventListener('change', () => {
        const file = fileInput.files && fileInput.files[0];
        // Clear the control before doing anything with the file: picking the
        // same file twice in a row fires no second 'change' event otherwise.
        // The File object already in hand stays valid.
        fileInput.value = '';
        if (!file) return;
        if (!attachFile(file)) {
            // Unlike a drop, an explicit pick deserves an answer. `accept`
            // only filters the picker's default view — on most platforms the
            // user can still reach "all files" from there.
            pendingFile = null;
            showFileNotice(`⚠️ ${file.name} isn't accepted. Attach an image or ${ALLOWED_FILE_EXTENSIONS.join(', ')}.`);
        }
    });

    function readImageFile(file) {
        const reader = new FileReader();
        reader.onload = () => {
            // Strip the data:image/...;base64, prefix
            const base64 = reader.result.split(',')[1];
            pendingImage = base64;
            pendingImageType = file.type || null;
            imagePreviewText.textContent = `Image attached (${(file.size / 1024).toFixed(0)} KB)`;
            imagePreview.classList.remove('hidden');
        };
        reader.readAsDataURL(file);
    }

    function clearPendingImage() {
        pendingImage = null;
        pendingImageType = null;
        imagePreview.classList.add('hidden');
        imagePreviewText.textContent = '';
    }

    imagePreviewClear.addEventListener('click', clearPendingImage);

    // =====================================================================
    // File upload handling (non-image attachments, from any intake path)
    // =====================================================================
    function hasAllowedExtension(name) {
        if (!name) return false;
        const lower = name.toLowerCase();
        return ALLOWED_FILE_EXTENSIONS.some((ext) => lower.endsWith(ext));
    }

    // Show a line in the file preview row: upload progress, an upload error,
    // or the picker's answer to a file type it can't take.
    function showFileNotice(text) {
        filePreview.classList.remove('hidden');
        filePreviewText.textContent = text;
    }

    function uploadFile(file) {
        showFileNotice(`Uploading ${file.name}…`);

        const form = new FormData();
        form.append('file', file, file.name);

        fetch('/api/upload', { method: 'POST', body: form, credentials: 'same-origin' })
            .then((resp) => resp.json().then((data) => ({ ok: resp.ok, data })))
            .then(({ ok, data }) => {
                if (!ok || !data.ok) {
                    const err = (data && data.error) || 'Upload failed';
                    pendingFile = null;
                    showFileNotice(`⚠️ ${err}`);
                    return;
                }
                pendingFile = data.path;
                const kb = (data.size / 1024).toFixed(0);
                showFileNotice(`📎 ${data.name} added to drawer (${kb} KB)`);
            })
            .catch(() => {
                pendingFile = null;
                showFileNotice('⚠️ Upload failed');
            });
    }

    function clearPendingFile() {
        pendingFile = null;
        filePreview.classList.add('hidden');
        filePreviewText.textContent = '';
    }

    filePreviewClear.addEventListener('click', clearPendingFile);

    // =====================================================================
    // Settings controls
    // =====================================================================
    // Changing the conversation model repopulates its effort options to match
    // the newly-selected model's capabilities (e.g. Sonnet has no xhigh), then
    // persists both the model and a now-valid effort.
    modelSelect.addEventListener('change', () => {
        Connection.send({ type: 'set_model', model: modelSelect.value });
        const effort = populateEffortOptions(conversationEffortSelect, modelSelect.value, conversationEffortSelect.value);
        if (effort) Connection.send({ type: 'set_conversation_effort', effort });
    });

    conversationEffortSelect.addEventListener('change', () => {
        Connection.send({ type: 'set_conversation_effort', effort: conversationEffortSelect.value });
    });

    actionPulseModelSelect.addEventListener('change', () => {
        Connection.send({ type: 'set_action_pulse_model', model: actionPulseModelSelect.value });
        const effort = populateEffortOptions(actionPulseEffortSelect, actionPulseModelSelect.value, actionPulseEffortSelect.value);
        if (effort) Connection.send({ type: 'set_action_pulse_effort', effort });
    });

    actionPulseEffortSelect.addEventListener('change', () => {
        Connection.send({ type: 'set_action_pulse_effort', effort: actionPulseEffortSelect.value });
    });

    pulseNowBtn.addEventListener('click', () => {
        Connection.send({ type: 'pulse_now', pulse_type: pulseTypeSelect.value });
    });

    // Global pause/resume for all pulses (operator control, separate from the
    // schedule itself which the AI edits via tools).
    pulseEnabledToggle.addEventListener('change', () => {
        Connection.send({ type: 'set_pulse_enabled', enabled: pulseEnabledToggle.checked });
    });

    // Calendar pop-over. Opening it must NOT navigate away (that would tear
    // down the chat session/WebSocket/DOM); it's an in-page overlay that
    // re-fetches /api/calendar each open for fresh data.
    const calendarLink = document.getElementById('calendar-link');
    const calendarOverlay = document.getElementById('calendar-overlay');
    const calendarClose = document.getElementById('calendar-close');
    const calendarBackdrop = document.getElementById('calendar-backdrop');
    const calendarMount = document.getElementById('calendar-mount');

    function openCalendar() {
        calendarOverlay.classList.remove('hidden');
        if (window.PulseCalendar) PulseCalendar.mount(calendarMount);
    }
    function closeCalendar() {
        calendarOverlay.classList.add('hidden');
    }
    if (calendarLink) {
        calendarLink.addEventListener('click', (e) => { e.preventDefault(); openCalendar(); });
    }
    // Exposed so the Today strip's "month" button opens the same overlay
    // rather than owning a second copy of the open/close logic.
    window.App = Object.assign(window.App || {}, { openCalendar, closeCalendar });

    if (calendarClose) calendarClose.addEventListener('click', closeCalendar);
    if (calendarBackdrop) calendarBackdrop.addEventListener('click', closeCalendar);
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && calendarOverlay && !calendarOverlay.classList.contains('hidden')) {
            closeCalendar();
        }
    });

    const directiveBtn = document.getElementById('directive-btn');
    const directiveOverlay = document.getElementById('directive-overlay');
    const directiveClose = document.getElementById('directive-close');
    const directiveBackdrop = document.getElementById('directive-backdrop');
    const directiveText = document.getElementById('directive-text');
    const directiveStatus = document.getElementById('directive-status');
    const directiveSave = document.getElementById('directive-save');
    const directiveClear = document.getElementById('directive-clear');

    const DIRECTIVE_STATUS_LABELS = {
        unconfigured: 'Not configured: DIRECTIVE_KEY is unset.',
        unavailable: 'Unavailable: the cryptography package is not installed.',
        misconfigured: 'Misconfigured: DIRECTIVE_KEY is not a valid Fernet key.',
        unreadable: 'Unreadable: the stored directive could not be decrypted. Save to replace it.',
        empty: 'No directive set.',
        set: 'Directive is live.',
    };

    function applyDirectiveState(state) {
        const status = state && state.status ? state.status : 'unconfigured';
        const writable = status === 'set' || status === 'empty' || status === 'unreadable';
        directiveStatus.textContent = DIRECTIVE_STATUS_LABELS[status] || status;
        directiveStatus.classList.toggle('is-error', !writable);
        directiveText.disabled = !writable;
        directiveSave.disabled = !writable;
        directiveClear.disabled = !writable;
        if (directiveBtn) directiveBtn.classList.toggle('has-new', status === 'set');
    }

    async function fetchDirective() {
        const resp = await fetch('/api/admin/directive', { credentials: 'same-origin' });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
    }

    async function putDirective(text) {
        const resp = await fetch('/api/admin/directive', {
            method: 'PUT',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text }),
        });
        const body = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(body.error || ('HTTP ' + resp.status));
        return body;
    }

    async function refreshDirectiveIndicator() {
        try {
            applyDirectiveState(await fetchDirective());
        } catch (e) {
            if (directiveBtn) directiveBtn.classList.remove('has-new');
        }
    }

    async function openDirective() {
        directiveOverlay.classList.remove('hidden');
        directiveStatus.textContent = 'Loading...';
        directiveStatus.classList.remove('is-error');
        try {
            const state = await fetchDirective();
            directiveText.value = state.text || '';
            applyDirectiveState(state);
            if (!directiveText.disabled) directiveText.focus();
        } catch (e) {
            directiveText.value = '';
            applyDirectiveState({ status: 'unreadable' });
            directiveStatus.textContent = 'Could not load: ' + e.message;
        }
    }
    function closeDirective() {
        directiveOverlay.classList.add('hidden');
    }

    async function saveDirective(text) {
        directiveSave.disabled = true;
        directiveClear.disabled = true;
        directiveStatus.textContent = 'Saving...';
        try {
            const state = await putDirective(text);
            directiveText.value = state.text || '';
            applyDirectiveState(state);
            directiveStatus.textContent = (DIRECTIVE_STATUS_LABELS[state.status] || state.status) + ' Applies from the next prompt.';
        } catch (e) {
            directiveSave.disabled = false;
            directiveClear.disabled = false;
            directiveStatus.classList.add('is-error');
            directiveStatus.textContent = 'Save failed: ' + e.message;
        }
    }

    if (directiveBtn) {
        directiveBtn.addEventListener('click', (e) => { e.preventDefault(); openDirective(); });
    }
    if (directiveClose) directiveClose.addEventListener('click', closeDirective);
    if (directiveBackdrop) directiveBackdrop.addEventListener('click', closeDirective);
    if (directiveSave) directiveSave.addEventListener('click', () => saveDirective(directiveText.value));
    if (directiveClear) directiveClear.addEventListener('click', () => {
        if (directiveText.value.trim() && !window.confirm('Clear the directive?')) return;
        saveDirective('');
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && directiveOverlay && !directiveOverlay.classList.contains('hidden')) {
            closeDirective();
        }
    });

    themeToggle.addEventListener('click', toggleTheme);

    logoutBtn.addEventListener('click', async () => {
        await fetch('/auth/logout', { method: 'POST' });
        Connection.close();
        window.location.href = '/auth/login';
    });

    // =====================================================================
    // WebSocket event handlers
    // =====================================================================

    // Connection lifecycle
    Connection.on('_connected', () => {
        setStatus('Connected', '');
        chatInput.disabled = false;
        sendBtn.disabled = false;
        attachBtn.disabled = false;
    });

    Connection.on('_disconnected', (msg) => {
        setStatus('Disconnected - reconnecting...', 'error');
        chatInput.disabled = true;
        sendBtn.disabled = true;
        attachBtn.disabled = true;
    });

    // State sync (sent on connect and on request)
    Connection.on('state', (msg) => {
        // Admin gating: hide the entire header-center control cluster
        // (model, thinking, pulse type, pulse-now button, calendar link, and
        // the global pulse toggle) for any non-admin user. The server still
        // rejects admin-only WebSocket messages independently — this just
        // removes the controls so non-admin users have a clean chat-only view.
        if (typeof msg.is_admin === 'boolean') {
            const headerCenter = document.querySelector('.header-center');
            if (headerCenter) {
                headerCenter.style.display = msg.is_admin ? '' : 'none';
            }
            if (msg.is_admin) refreshDirectiveIndicator();
        }

        // Build the model dropdowns from the server-provided options (single
        // source of truth — config.SELECTABLE_MODELS), then select the saved
        // values and populate each effort dropdown from the chosen model's
        // capabilities. Done on every 'state' so a reconnect re-syncs cleanly.
        if (Array.isArray(msg.model_options)) {
            modelCapabilities = msg.model_capabilities || {};
            // Feed the id→label table to the chat renderer so per-message
            // model attribution badges show friendly names ("Sonnet 4.6")
            // instead of raw IDs. State arrives before history replay, so
            // replayed messages get labels too.
            Chat.setModelLabels(msg.model_options);
            populateModelOptions(modelSelect, msg.model_options, msg.model);
            populateModelOptions(actionPulseModelSelect, msg.model_options, msg.action_pulse_model);
            populateEffortOptions(conversationEffortSelect, msg.model, msg.conversation_effort);
            populateEffortOptions(actionPulseEffortSelect, msg.action_pulse_model, msg.action_pulse_effort);
        }

        // Per-reply audio buttons: render only when the server says replay
        // can work (feature on, TTS configured). State arrives before
        // history replay, so replayed messages gate correctly too; a later
        // state (reconnect) applies retroactively in both directions.
        if (typeof Replay !== 'undefined') {
            Replay.setAvailable(!!msg.tts_replay_available);
        }

        // Sync the global pulse on/off toggle
        if (typeof msg.pulse_globally_on === 'boolean') {
            pulseEnabledToggle.checked = msg.pulse_globally_on;
        }

        // Sync session timer from server so it survives page refresh
        if (msg.session_start_iso) {
            sessionStart = new Date(msg.session_start_iso).getTime();
            updateSessionTimer();
        }

        // Sync processing state
        if (msg.is_processing) {
            setProcessing(true);
        }
    });

    // Conversation history replay. The server sends this on every connect,
    // including auto-reconnects after a network blip. We apply it only once per
    // page load so a reconnect doesn't clear live messages already on screen —
    // the DOM is still intact across a transient socket drop.
    Connection.on('history', (msg) => {
        if (historyLoaded) return;
        historyLoaded = true;
        Chat.loadHistory(msg.messages || []);
    });

    // User message echo (show immediately).
    // We always show the actual speaker's display name (or "Unknown") rather
    // than "You" — every browser sees the same shared transcript, so "You" is
    // ambiguous when more than one human is participating.
    // Whispers ("/private ...") arrive with msg.private = true and are only
    // delivered to the speaker's own connections — the badge confirms scope
    // so the user knows the message wasn't broadcast.
    Connection.on('user_message', (msg) => {
        const sender = msg.from_user_display || 'User';
        const privateLabel = msg.private ? `🔒 private — only ${App.aiName()} sees this` : null;
        const el = Chat.addMessage('user', msg.text, msg.timestamp, false, sender, privateLabel);
        // A shared image renders in the sender's own turn, not as a card
        // under it — no tool ran, so there is no tool_display to hang it on.
        if (msg.image) Chat.attachImage(el, msg.image);
        // Voice transcripts arrive AFTER the whole voice turn already ran
        // (/voice/talk is synchronous), and no processing_complete event will
        // follow — entering the processing state here would lock the composer
        // on every connected client until the next real turn.
        if (!msg.voice) setProcessing(true);
    });

    // Private response from the AI (send_private tool). Routed only to the
    // named recipient's connections — anyone else in the room sees nothing.
    // The badge confirms to the recipient that the message was scoped.
    Connection.on('private_response', (msg) => {
        Chat.addMessage(
            'assistant',
            msg.text || '',
            null,
            false,
            App.aiName(),
            '🔒 private — only you can see this'
        );
    });

    // Streaming
    Connection.on('processing_started', (msg) => {
        setProcessing(true);
    });

    Connection.on('stream_start', (msg) => {
        Chat.streamStart(msg.timestamp, msg.turn_id);
    });

    Connection.on('stream_chunk', (msg) => {
        Chat.streamChunk(msg.text);
    });

    Connection.on('stream_complete', (msg) => {
        // stream_complete fires after the initial LLM stream, but tool
        // continuation rounds may produce additional chunks, so the display
        // is only finalized on response_complete. Nothing to do here.
    });

    // Response complete - authoritative final text.
    // For user messages this finalizes the streaming bubble.
    // For pulse/reminder/telegram this adds a new message.
    Connection.on('response_complete', (msg) => {
        const source = msg.source || 'user';
        const text = msg.text || '';
        // Which model actually generated this response (failover-aware);
        // rendered as an attribution badge in the message header.
        const model = msg.model || null;

        // turn_id anchors the message so tool display cards from this cycle
        // can attach (streamed responses were stamped at stream_start).
        // message_id (the stored reply's conversation row id) keys the
        // per-reply audio button; voice-turn broadcasts carry it too.
        if (source === 'user') {
            Chat.streamComplete(text, model, msg.message_id);
        } else if (source === 'pulse' || source === 'reminder') {
            // Non-streamed: the bubble stream_start opened stays empty, so
            // drop it, and add the reply only if there is one. An empty reply
            // is not stored server-side either, so it would vanish on reload.
            Chat.discardStream();
            if (text) {
                Chat.addMessage('assistant', text, null, false, null, null, model, msg.turn_id, msg.message_id);
            }
        } else if (source === 'telegram') {
            Chat.addMessage('assistant', text, null, false, null, null, model, msg.turn_id, msg.message_id);
        } else if (source === 'retry') {
            Chat.addMessage('assistant', text, null, false, null, null, model, msg.turn_id, msg.message_id);
        }
    });

    Connection.on('processing_complete', () => {
        setProcessing(false);
    });

    Connection.on('processing_error', (msg) => {
        const errorType = msg.error_type;
        let errorText;
        if (errorType === 'both_models_unavailable') {
            errorText = '\u26a0 Both models are currently unavailable. Will retry automatically in 20 minutes.';
        } else {
            errorText = `\u26a0 An error occurred: ${msg.error}. Please try again.`;
        }
        // If a streaming bubble is open, finalize it with the error.
        // Otherwise, add a new error message.
        Chat.streamComplete(errorText);
        setStatus(`Error: ${msg.error}`, 'error');
        setProcessing(false);
    });

    // Tool invocations
    Connection.on('tool_invoked', (msg) => {
        Chat.addToolMessage(msg.tool_name, msg.detail);
    });

    // Clarification
    Connection.on('clarification', (msg) => {
        Chat.showClarification(msg.data, (option) => {
            // Send the selected option as a chat message
            Connection.send({ type: 'chat', text: option });
        });
    });

    // Pulse events
    Connection.on('pulse_fired', (msg) => {
        const label = (msg.pulse_type || 'action').charAt(0).toUpperCase() + (msg.pulse_type || 'action').slice(1);
        Chat.addSystemMessage(`[${label} Pulse]`);
    });

    Connection.on('reminder_fired', () => {
        Chat.addSystemMessage('[Reminder Pulse]');
    });

    // Status updates
    Connection.on('status_update', (msg) => {
        setStatus(msg.text, msg.status_type);
    });

    // Notifications (level-aware: info, success, warning, error)
    Connection.on('notification', (msg) => {
        const level = msg.level || 'info';
        let prefix = '';
        if (level === 'warning') prefix = '\u26a0\ufe0f ';
        else if (level === 'error') prefix = '\u274c ';
        else if (level === 'success') prefix = '\u2705 ';
        Chat.addSystemMessage(prefix + msg.message);
    });

    // Telegram
    Connection.on('telegram_received', (msg) => {
        const from = msg.from_user ? ` from ${msg.from_user}` : '';
        Chat.addMessage('user', `Telegram${from}: ${msg.text}`);
    });

    // Retry
    Connection.on('retry_scheduled', () => {
        Chat.addSystemMessage('[Retry scheduled - will try again in 20 minutes]');
    });

    Connection.on('retry_failed', () => {
        Chat.addSystemMessage('[Retry failed - models still unavailable]');
    });

    // =====================================================================
    // Boot
    // =====================================================================
    // Before connect(): the strip reads its data over HTTP, so it should come
    // up even if the socket doesn't.
    if (window.PulseStrip) PulseStrip.init();
    Connection.connect();
    chatInput.focus();
});
