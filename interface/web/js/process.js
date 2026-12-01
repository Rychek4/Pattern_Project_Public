/**
 * Pattern Project - Process Panel
 *
 * Real-time sidebar showing the AI's internal processing pipeline: one
 * group per turn, round groups inside it, and step nodes with a marker
 * only for the two states worth catching (working now, failed).
 *
 * Subscribes to WebSocket events via Connection.on() and renders DOM nodes
 * into #process-panel-content. Contract and rationale:
 * docs/reference/PROCESS_PANEL.md.
 *
 * Grouping model. Every server message carries the engine's turn_id, and
 * the panel keeps one Turn record per id. That is what lets a voice turn
 * (its own "v_" id, possibly running beside a typed turn) and the typed
 * turn each keep their own group instead of fighting over a single
 * "current group" cursor. A message without a turn_id (the engine emits a
 * few outside any cycle, e.g. memory extraction finishing late) lands in
 * the most recently opened turn. Background work (a watch check on its
 * worker thread) is not a turn at all: it arrives with a "bg_" id and a
 * group_label, and gets a system group of its own that never becomes
 * "the latest turn".
 */

const Process = (() => {
    // =====================================================================
    // Constants
    // =====================================================================
    /*
     * Only two node states earn a marker: something is happening right now,
     * and something failed. Everything else is carried by its own label —
     * "Tool: search_memory" already says what it is, and a colored dot next
     * to it was decoration that made the two states worth catching harder to
     * spot, not easier.
     *
     * Color also needs area to be perceived, and a 0.6rem glyph is close to
     * the least of it. So the two surviving states tint the label as well.
     *
     * Names are kept per event kind rather than collapsed to the two states,
     * so the call sites still say what kind of step they are and the taxonomy
     * stays visible in the source for when it gets revisited.
     */
    const MARK = {
        active:     'active',   // in progress — pulsing dot, tinted label
        error:      'error',    // failed — dot and tinted label
        complete:   null,       // finished — no marker
        tool:       null,       // tool invocation — the label says so
        system:     null,       // pulse, reminder, curiosity, memory
        delegation: null,       // the label says "Delegate:"
    };

    const DOT = '●';  // ●

    // Who started the turn, by the server's source. The header states it;
    // the rail colors it.
    const ORIGIN_BY_SOURCE = {
        user: 'user', telegram: 'user',
        pulse: 'ai', reminder: 'ai',
        retry: 'system',
    };
    // The AI's label is its configured name, read at render time (the name
    // arrives with the first `state` message; see App.aiName in connection.js).
    const ORIGIN_LABEL = {
        user: 'User',
        get ai() { return App.aiName(); },
        system: 'System',
    };

    // The panel is live telemetry, not the record (the transcript is), so
    // it keeps a bounded window of recent turns rather than growing for the
    // life of the tab. Oldest groups are dropped as new ones open.
    const MAX_TURNS = 60;

    // =====================================================================
    // State
    // =====================================================================
    const turns = new Map();    // turn_id -> Turn, in opening order
    let latest = null;          // the Turn events without a turn_id land in
    let unkeyed = 0;            // ids for turns that arrived without one
    let panelCollapsed = false; // toggle state

    // =====================================================================
    // DOM references
    // =====================================================================
    function _content()    { return document.getElementById('process-panel-content'); }
    function _panel()      { return document.getElementById('process-panel'); }
    function _toggle()     { return document.getElementById('process-panel-toggle'); }
    function _expandBtn()  { return document.getElementById('process-panel-expand'); }

    // =====================================================================
    // Time formatting
    // =====================================================================
    function _timeStr() {
        const d = new Date();
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }

    // =====================================================================
    // Auto-scroll
    // =====================================================================
    let userScrolledUp = false;

    function _initScroll() {
        const el = _content();
        if (!el) return;
        el.addEventListener('scroll', () => {
            userScrolledUp = el.scrollTop < el.scrollHeight - el.clientHeight - 30;
        });
    }

    function _scrollToBottom() {
        if (userScrolledUp) return;
        const el = _content();
        if (el) el.scrollTop = el.scrollHeight;
    }

    // =====================================================================
    // DOM creation helpers
    // =====================================================================

    /**
     * Create a process node element.
     *   mark:   a MARK value ('active' | 'error' | null). Null renders no dot.
     *   label:  main label text
     *   detail: optional secondary text
     */
    function _createNode(mark, label, detail) {
        const node = document.createElement('div');
        node.className = 'process-node';

        // Styling hangs off the state class so the colors live in the
        // stylesheet and follow [data-theme] rather than being written
        // inline here.
        if (mark) {
            node.classList.add('is-' + mark);
            const dotSpan = document.createElement('span');
            dotSpan.className = 'process-dot';
            dotSpan.textContent = DOT;
            node.appendChild(dotSpan);
        }

        const labelSpan = document.createElement('span');
        labelSpan.className = 'process-label';
        labelSpan.textContent = label;

        const timeSpan = document.createElement('span');
        timeSpan.className = 'process-time';
        timeSpan.textContent = _timeStr();

        node.appendChild(labelSpan);
        node.appendChild(timeSpan);

        if (detail) {
            const detailDiv = document.createElement('div');
            detailDiv.className = 'process-detail';
            detailDiv.textContent = detail;
            node.appendChild(detailDiv);
        }

        return node;
    }

    function _createRoundGroup(roundNum) {
        const group = document.createElement('div');
        group.className = 'process-round';

        const header = document.createElement('div');
        header.className = 'process-round-header';
        header.textContent = `Round ${roundNum}`;
        group.appendChild(header);

        return group;
    }

    /**
     * Create a turn group container: origin-colored left rail plus a header
     * naming who started the turn and stamping it. The header carries the
     * one timestamp that matters — steps within a turn often land in the
     * same second, so the per-node times are a supporting detail.
     */
    function _createGroupEl(origin, who) {
        const group = document.createElement('div');
        group.className = 'process-message-group';
        group.setAttribute('data-origin', origin);

        const head = document.createElement('div');
        head.className = 'process-group-head';

        const whoEl = document.createElement('span');
        whoEl.className = 'pg-who';
        whoEl.textContent = who;

        const when = document.createElement('span');
        when.className = 'pg-time';
        when.textContent = _timeStr();

        head.appendChild(whoEl);
        head.appendChild(when);
        group.appendChild(head);
        return group;
    }

    function _createSeparator() {
        const sep = document.createElement('hr');
        sep.className = 'process-separator';
        return sep;
    }

    // =====================================================================
    // Turns
    // =====================================================================

    /**
     * Open a new turn group and make it the latest. `id` may be null for a
     * turn the server did not key; it still gets a record so pruning and
     * lookup treat every group alike.
     */
    function _openTurn(id, origin, who, background) {
        const c = _content();
        const key = id || `_u${++unkeyed}`;
        const turn = {
            id: key,
            el: _createGroupEl(origin, who || ORIGIN_LABEL[origin] || origin),
            round: 0,            // current round number (0 = none yet)
            roundEl: null,       // current round group element
            streamingNode: null, // node receiving stream progress
            charCount: 0,        // accumulated stream chars for token estimate
            active: [],          // nodes marked in progress
        };
        if (c) {
            if (c.childElementCount > 0) c.appendChild(_createSeparator());
            c.appendChild(turn.el);
        }
        turns.set(key, turn);
        // A background group is not a turn: unanchored events that follow
        // (memory extraction finishing late) still belong to the last one.
        if (!background) latest = turn;
        _prune();
        _scrollToBottom();
        return turn;
    }

    /**
     * Resolve the turn a message belongs to. A known turn_id finds its
     * record; an unknown one opens a group (the message that would have
     * opened it was missed, e.g. the panel loaded mid-turn); no id at all
     * means the latest turn, opening one only if the panel is empty.
     */
    function _turnFor(msg, origin, who) {
        const id = msg && msg.turn_id;
        if (id && turns.has(id)) return turns.get(id);
        if (id && msg.group_label) return _openTurn(id, 'system', msg.group_label, true);
        if (id) return _openTurn(id, origin || 'user', who);
        return latest || _openTurn(null, origin || 'user', who);
    }

    function _setWho(turn, who) {
        const el = turn.el.querySelector('.pg-who');
        if (el && who) el.textContent = who;
    }

    // Drop the oldest groups past the window. Map iteration is insertion
    // order, so the first entry is the oldest.
    function _prune() {
        while (turns.size > MAX_TURNS) {
            const oldestKey = turns.keys().next().value;
            const oldest = turns.get(oldestKey);
            turns.delete(oldestKey);
            const next = oldest.el.nextElementSibling;
            if (next && next.classList.contains('process-separator')) next.remove();
            oldest.el.remove();
            if (latest === oldest) latest = null;
        }
    }

    // =====================================================================
    // Node insertion
    // =====================================================================

    /** Add a node directly to the turn group (outside rounds). */
    function _addNode(turn, mark, label, detail) {
        const node = _createNode(mark, label, detail);
        turn.el.appendChild(node);
        _scrollToBottom();
        return node;
    }

    /** Add a node inside the turn's current round, or the group if none. */
    function _addNodeToRound(turn, mark, label, detail) {
        const node = _createNode(mark, label, detail);
        (turn.roundEl || turn.el).appendChild(node);
        _scrollToBottom();
        return node;
    }

    function _startRound(turn) {
        turn.round++;
        turn.roundEl = _createRoundGroup(turn.round);
        turn.el.appendChild(turn.roundEl);
    }

    // =====================================================================
    // Markers
    // =====================================================================

    function _markNodeActive(turn, node) {
        node.classList.add('active', 'is-active');
        if (!node.querySelector('.process-dot')) {
            const dot = document.createElement('span');
            dot.className = 'process-dot';
            dot.textContent = DOT;
            node.insertBefore(dot, node.firstChild);
        }
        turn.active.push(node);
    }

    // Clearing a node's marker (a step that finished normally). A completed
    // step is no longer one of the two things worth catching.
    function _clearNodeMark(node) {
        if (!node) return;
        const dot = node.querySelector('.process-dot');
        if (dot) dot.remove();
        node.classList.remove('active', 'is-active', 'is-error');
    }

    function _markNodeError(node) {
        if (!node) return;
        _clearNodeMark(node);
        node.classList.add('is-error');
        const dot = document.createElement('span');
        dot.className = 'process-dot';
        dot.textContent = DOT;
        node.insertBefore(dot, node.firstChild);
    }

    function _settleActive(turn) {
        turn.active.forEach(_clearNodeMark);
        turn.active = [];
    }

    function _updateNodeDetail(node, text) {
        if (!node) return;
        let detailEl = node.querySelector('.process-detail');
        if (!detailEl) {
            detailEl = document.createElement('div');
            detailEl.className = 'process-detail';
            node.appendChild(detailEl);
        }
        detailEl.textContent = text;
    }

    function _updateNodeLabel(node, label) {
        if (!node) return;
        const labelEl = node.querySelector('.process-label');
        if (labelEl) labelEl.textContent = label;
    }

    // =====================================================================
    // Event handlers
    // =====================================================================

    // --- processing_started ---
    // Opens the turn's group. Every cycle type starts here (the engine
    // emits it first, before pulse_fired / reminder_fired /
    // telegram_received), so those events add their node to an existing
    // group rather than opening one.
    function _onProcessingStarted(msg) {
        const source = msg.source || 'user';
        const origin = ORIGIN_BY_SOURCE[source] || 'user';
        let who = null;
        if (source === 'user') who = msg.from_user_display || ORIGIN_LABEL.user;
        else if (source === 'telegram') who = 'Telegram';

        const existed = msg.turn_id && turns.has(msg.turn_id);
        const turn = _turnFor(msg, origin, who);
        if (existed) _setWho(turn, who);

        if (source === 'user') {
            _addNode(turn, MARK.complete, 'Sent a message');
        } else if (source === 'retry') {
            _addNode(turn, MARK.system, 'Retrying');
        }
    }

    // --- prompt_assembled ---
    function _onPromptAssembled(msg) {
        _addNode(_turnFor(msg), MARK.complete, 'Gathering thoughts');
    }

    // --- memories_injected ---
    function _onMemoriesInjected(msg) {
        _addNode(_turnFor(msg), MARK.complete, 'Recalling past conversations');
    }

    // --- prompt_injections (admin only) ---
    // Every insertion type that could have fired this round, green where it
    // actually landed in the prompt and dim where it did not. Names only;
    // the server sends this to the admin's connections alone, so a non-admin
    // panel never receives it. The header toggles the chip grid.
    const INJECTION_LABELS = {
        core_memory: 'core memory',
        semantic_memory: 'recall',
        memory_walk: 'memory walk',
        associative_context: 'associative',
        temporal_bearings: 'bearings',
        memory_self_model: 'self-model',
        thought_buffer: 'closed paths',
        recalled_images: 'recalled images',
    };

    function _injectionLabel(name) {
        if (name.startsWith('briefing:')) return 'brief: ' + name.slice(9).replace(/_/g, ' ');
        return INJECTION_LABELS[name] || name.replace(/_/g, ' ');
    }

    function _onPromptInjections(msg) {
        const all = Array.isArray(msg.all) ? msg.all : [];
        if (!all.length) return;
        const fired = new Set(Array.isArray(msg.fired) ? msg.fired : []);
        const turn = _turnFor(msg);

        const wrap = document.createElement('div');
        wrap.className = 'process-injections';

        const head = document.createElement('button');
        head.type = 'button';
        head.className = 'inj-head';
        head.setAttribute('aria-expanded', 'true');
        head.textContent = `Injected ${fired.size} of ${all.length}`;

        const grid = document.createElement('div');
        grid.className = 'inj-chips';
        all.forEach((name) => {
            const chip = document.createElement('span');
            const on = fired.has(name);
            chip.className = on ? 'inj-chip on' : 'inj-chip';
            chip.textContent = _injectionLabel(name);
            chip.title = `${name} — ${on ? 'injected' : 'not injected'} this round`;
            grid.appendChild(chip);
        });

        head.addEventListener('click', () => {
            const open = head.getAttribute('aria-expanded') !== 'false';
            head.setAttribute('aria-expanded', open ? 'false' : 'true');
            grid.hidden = open;
        });

        wrap.appendChild(head);
        wrap.appendChild(grid);
        (turn.roundEl || turn.el).appendChild(wrap);
        _scrollToBottom();
    }

    // --- stream_start ---
    // A cycle's first model call: opens round 1. Every cycle sends exactly
    // one; later rounds arrive as continuation_start. A repeat is ignored
    // rather than double-counted.
    function _onStreamStart(msg) {
        const turn = _turnFor(msg);
        if (turn.round !== 0) return;
        _startRound(turn);
        turn.streamingNode = _addNodeToRound(turn, MARK.active, 'Thinking...');
        _markNodeActive(turn, turn.streamingNode);
        turn.charCount = 0;
    }

    // --- stream_chunk ---
    function _onStreamChunk(msg) {
        const turn = _turnFor(msg);
        if (!turn.streamingNode) return;
        turn.charCount += (msg.text || '').length;
        _updateNodeDetail(turn.streamingNode, `~${Math.round(turn.charCount / 4)} tokens`);
    }

    // --- stream_complete ---
    function _onStreamComplete(msg) {
        const turn = _turnFor(msg);
        const usage = _usageLine(msg);
        if (turn.streamingNode && usage) _updateNodeDetail(turn.streamingNode, usage);
        _closeStreamingNode(turn);
    }

    // When prompt-cache activity is present, mirror the server's [Cache]
    // log line so the cache ratio stays visible; otherwise the plain
    // in/out counts. Empty when the message carries no counts.
    function _usageLine(msg) {
        const tokIn = msg.tokens_in || 0;
        const tokOut = msg.tokens_out || 0;
        const cacheRead = msg.cache_read || 0;
        const cacheWrote = msg.cache_creation || 0;
        if (cacheRead || cacheWrote) {
            const totalPrompt = cacheRead + cacheWrote + tokIn;
            const pct = totalPrompt ? Math.round((cacheRead / totalPrompt) * 100) : 0;
            return `read ${cacheRead} / wrote ${cacheWrote} / uncached ${tokIn} — ${pct}%`;
        }
        if (tokIn || tokOut) return `${tokIn} in / ${tokOut} out`;
        return '';
    }

    // --- continuation_start ---
    // A model call after the first: the tool loop went back with the tool
    // results. Not streamed, so it has no chunks, only a start and an end.
    // Each one is a round. Cycles whose first call is not streamed either
    // (pulses, reminders) never send stream_complete, so the previous
    // round's node may still be open here; the next call starting is what
    // says it answered.
    function _onContinuationStart(msg) {
        const turn = _turnFor(msg);
        _closeStreamingNode(turn);
        _startRound(turn);
        turn.streamingNode = _addNodeToRound(turn, MARK.active, 'Thinking further...');
        _markNodeActive(turn, turn.streamingNode);
        turn.charCount = 0;
    }

    // --- continuation_complete ---
    // The counts, led by the round's name when it is a recovery or nudge
    // call ("thought-buffer nudge"); an ordinary round sends no detail.
    function _onContinuationComplete(msg) {
        const turn = _turnFor(msg);
        const detail = [msg.detail, _usageLine(msg)].filter(Boolean).join(' · ');
        if (turn.streamingNode && detail) _updateNodeDetail(turn.streamingNode, detail);
        _closeStreamingNode(turn);
    }

    function _closeStreamingNode(turn) {
        const node = turn.streamingNode;
        if (!node) return;
        _updateNodeLabel(node, 'Responded');
        _clearNodeMark(node);
        const idx = turn.active.indexOf(node);
        if (idx >= 0) turn.active.splice(idx, 1);
        turn.streamingNode = null;
    }

    // --- tool_invoked ---
    function _onToolInvoked(msg) {
        _addNodeToRound(_turnFor(msg), MARK.tool, `Tool: ${msg.tool_name || 'unknown'}`, msg.detail || '');
    }

    // --- tool_error ---
    // One tool was blocked, unknown, or raised. The turn goes on (the model
    // sees the error and routes around it), so this is a marked step, not
    // the turn's end.
    function _onToolError(msg) {
        _addNodeToRound(_turnFor(msg), MARK.error, 'Tool failed', msg.detail || '');
    }

    // --- processing_complete ---
    function _onProcessingComplete(msg) {
        const turn = _turnFor(msg);
        turn.roundEl = null;
        _settleActive(turn);
        _addNode(turn, MARK.system, 'Settled', turn.round > 1 ? `${turn.round} rounds` : '');
    }

    // --- processing_error ---
    function _onProcessingError(msg) {
        const turn = _turnFor(msg);
        _settleActive(turn);
        _addNode(turn, MARK.error, 'Something went wrong', msg.error || '');
    }

    // --- pulse_fired ---
    function _onPulseFired(msg) {
        const turn = _turnFor(msg, 'ai');
        const kind = msg.pulse_type ? `${msg.pulse_type} pulse` : '';
        _addNode(turn, MARK.system, 'Checking in', kind);
    }

    // --- reminder_fired ---
    function _onReminderFired(msg) {
        _addNode(_turnFor(msg, 'ai'), MARK.system, 'Remembered something it promised');
    }

    // --- telegram_received ---
    function _onTelegramReceived(msg) {
        const turn = _turnFor(msg, 'user', 'Telegram');
        if (msg.from_user) _setWho(turn, `${msg.from_user} (Telegram)`);
        _addNode(turn, MARK.complete, 'Sent a Telegram');
    }

    // --- retry_scheduled ---
    function _onRetryScheduled(msg) {
        _addNode(_turnFor(msg), MARK.system, 'Retry scheduled');
    }

    // --- delegation_start ---
    // Background work (group_label set) is not the AI asking for anything:
    // a worker ran it on a schedule, so it is worded as its own job.
    function _onDelegationStart(msg) {
        const label = msg.group_label ? 'Background check started' : 'Asking for help with a task';
        _addNodeToRound(_turnFor(msg), MARK.delegation, label, msg.detail || '');
    }

    // --- delegation_tool ---
    // Detail is "tool_name: what it did" for a tool call, or a free sentence
    // for the delegate's other moves ("no tool call — nudged (2)"). Only a
    // bare identifier before the colon is a tool name; anything else is
    // the whole line.
    function _onDelegationTool(msg) {
        const detail = msg.detail || '';
        const m = /^([\w.-]+):\s*(.*)$/s.exec(detail);
        if (m) {
            _addNodeToRound(_turnFor(msg), MARK.delegation, `Delegate: ${m[1]}`, m[2]);
        } else {
            _addNodeToRound(_turnFor(msg), MARK.delegation, `Delegate: ${detail}`);
        }
    }

    // --- delegation_complete ---
    function _onDelegationComplete(msg) {
        const label = msg.group_label ? 'Background check finished' : 'Got the help it needed';
        _addNodeToRound(_turnFor(msg), MARK.delegation, label, msg.detail || '');
    }

    // --- curiosity_selected ---
    function _onCuriositySelected(msg) {
        _addNode(_turnFor(msg), MARK.system, 'Got curious about something', msg.detail || '');
    }

    // --- memory_extraction ---
    function _onMemoryExtraction(msg) {
        _addNode(_turnFor(msg), MARK.system, 'Reflecting on what to remember', msg.detail || '');
    }

    // --- voice_turn_started ---
    // A spoken turn runs outside the engine's cycle, with its own id, so it
    // gets its own group even while a typed turn is in flight.
    function _onVoiceTurnStarted(msg) {
        const turn = _openTurn(msg.turn_id, 'user', msg.from_user_display || ORIGIN_LABEL.user);
        _addNode(turn, MARK.complete, 'Spoke');
        turn.streamingNode = _addNode(turn, MARK.active, 'Thinking...');
        _markNodeActive(turn, turn.streamingNode);
    }

    // --- voice_turn_complete ---
    function _onVoiceTurnComplete(msg) {
        const turn = _turnFor(msg, 'user');
        const node = turn.streamingNode;
        _settleActive(turn);
        turn.streamingNode = null;
        if (msg.error) {
            if (node) {
                _updateNodeLabel(node, 'Voice reply failed');
                _updateNodeDetail(node, msg.error);
                _markNodeError(node);
            } else {
                _addNode(turn, MARK.error, 'Voice reply failed', msg.error);
            }
        } else if (node) {
            _updateNodeLabel(node, 'Responded aloud');
        } else {
            _addNode(turn, MARK.complete, 'Responded aloud');
        }
    }

    // =====================================================================
    // Panel toggle
    // =====================================================================

    function _initToggle() {
        const btn = _toggle();
        const expand = _expandBtn();

        // Restore saved state
        const saved = localStorage.getItem('pattern-process-panel');
        if (saved === 'collapsed') {
            _collapse();
        }

        if (btn) {
            btn.addEventListener('click', () => {
                if (panelCollapsed) {
                    _expand();
                } else {
                    _collapse();
                }
            });
        }

        if (expand) {
            expand.addEventListener('click', _expand);
        }
    }

    function _collapse() {
        const panel = _panel();
        const expand = _expandBtn();
        if (panel) panel.classList.add('collapsed');
        if (expand) expand.classList.remove('hidden');
        panelCollapsed = true;
        localStorage.setItem('pattern-process-panel', 'collapsed');
    }

    function _expand() {
        const panel = _panel();
        const expand = _expandBtn();
        if (panel) panel.classList.remove('collapsed');
        if (expand) expand.classList.add('hidden');
        panelCollapsed = false;
        localStorage.setItem('pattern-process-panel', 'expanded');
    }

    // =====================================================================
    // Registration
    // =====================================================================

    function init() {
        _initScroll();
        _initToggle();

        // Engine lifecycle
        Connection.on('processing_started', _onProcessingStarted);
        Connection.on('prompt_assembled', _onPromptAssembled);
        Connection.on('memories_injected', _onMemoriesInjected);
        Connection.on('prompt_injections', _onPromptInjections);
        Connection.on('stream_start', _onStreamStart);
        Connection.on('stream_chunk', _onStreamChunk);
        Connection.on('stream_complete', _onStreamComplete);
        Connection.on('continuation_start', _onContinuationStart);
        Connection.on('continuation_complete', _onContinuationComplete);
        Connection.on('tool_invoked', _onToolInvoked);
        Connection.on('tool_error', _onToolError);
        Connection.on('processing_complete', _onProcessingComplete);
        Connection.on('processing_error', _onProcessingError);
        Connection.on('pulse_fired', _onPulseFired);
        Connection.on('reminder_fired', _onReminderFired);
        Connection.on('telegram_received', _onTelegramReceived);
        Connection.on('retry_scheduled', _onRetryScheduled);

        // Agency-side steps, bridged through the engine
        Connection.on('delegation_start', _onDelegationStart);
        Connection.on('delegation_tool', _onDelegationTool);
        Connection.on('delegation_complete', _onDelegationComplete);
        Connection.on('curiosity_selected', _onCuriositySelected);
        Connection.on('memory_extraction', _onMemoryExtraction);

        // Voice turns (outside the cycle, own ids)
        Connection.on('voice_turn_started', _onVoiceTurnStarted);
        Connection.on('voice_turn_complete', _onVoiceTurnComplete);
    }

    // Initialize when DOM is ready
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    // size() is for tests: how many turn groups the panel is holding.
    return { init, size: () => turns.size };
})();
