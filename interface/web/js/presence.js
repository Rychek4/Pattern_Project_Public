/**
 * Pattern Project - Presence Panel
 *
 * Right-side sidebar showing who's currently online. Subscribes to the
 * `presence_update` WebSocket event and re-renders on every change. The
 * server emits a fresh snapshot on connect/disconnect/chat-message.
 *
 * Status is computed client-side so connected-but-idle clients can
 * transition to AFK on a local timer without server chatter:
 *   connected & active within 5 min → online (green)
 *   connected & idle longer         → AFK    (yellow)
 *   not connected                   → offline (grey)
 */

const Presence = (() => {
    // =====================================================================
    // Constants
    // =====================================================================
    const AFK_THRESHOLD_MS = 5 * 60 * 1000;   // 5 minutes
    const TICK_INTERVAL_MS = 30 * 1000;       // re-render cadence for AFK + relative timestamps

    // =====================================================================
    // State
    // =====================================================================
    let _users = [];          // last snapshot from server
    let _selfUsername = null; // populated from `state` message
    let _panelCollapsed = false;
    let _tickHandle = null;

    // =====================================================================
    // DOM references
    // =====================================================================
    function _content()    { return document.getElementById('presence-panel-content'); }
    function _panel()      { return document.getElementById('presence-panel'); }
    function _toggle()     { return document.getElementById('presence-panel-toggle'); }
    function _expandBtn()  { return document.getElementById('presence-panel-expand'); }

    // =====================================================================
    // Time formatting
    // =====================================================================

    /**
     * Format an ISO timestamp as a short relative string ("just now",
     * "5m ago", "2h ago", "yesterday", "Mar 4"). Returns "" on bad input.
     */
    function _formatRelative(iso) {
        if (!iso) return '';
        // SQLite emits "YYYY-MM-DD HH:MM:SS"; coerce to ISO 8601.
        const normalized = iso.includes('T') ? iso : iso.replace(' ', 'T') + 'Z';
        const ts = Date.parse(normalized);
        if (isNaN(ts)) return '';
        const diff = Date.now() - ts;
        if (diff < 60_000) return 'just now';
        if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m ago`;
        if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)}h ago`;
        if (diff < 2 * 86_400_000) return 'yesterday';
        if (diff < 7 * 86_400_000) return `${Math.floor(diff / 86_400_000)}d ago`;
        // Fallback to a short date for older timestamps.
        const d = new Date(ts);
        return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    }

    /**
     * Decide a user's status from the snapshot fields. The server doesn't
     * stamp this — the client computes it so AFK transitions are local.
     */
    function _statusFor(entry) {
        if (!entry.connected) return 'offline';
        const lastActivity = entry.last_activity_epoch
            ? entry.last_activity_epoch * 1000
            : null;
        if (lastActivity && Date.now() - lastActivity > AFK_THRESHOLD_MS) {
            return 'afk';
        }
        return 'online';
    }

    // =====================================================================
    // Rendering
    // =====================================================================

    function _render() {
        const root = _content();
        if (!root) return;
        root.innerHTML = '';

        if (!_users.length) {
            const empty = document.createElement('div');
            empty.className = 'presence-empty';
            empty.textContent = 'No users yet.';
            root.appendChild(empty);
            return;
        }

        for (const entry of _users) {
            const row = document.createElement('div');
            row.className = 'presence-row';
            row.dataset.status = _statusFor(entry);
            row.dataset.username = entry.username;

            const isSelf = _selfUsername && entry.username === _selfUsername;
            if (isSelf) row.classList.add('is-self');

            const dot = document.createElement('span');
            dot.className = 'presence-dot';
            row.appendChild(dot);

            const name = document.createElement('span');
            name.className = 'presence-name';
            name.textContent = entry.display_name || entry.username;
            if (isSelf) {
                const tag = document.createElement('span');
                tag.className = 'presence-self-tag';
                tag.textContent = '(you)';
                name.appendChild(tag);
            }
            row.appendChild(name);

            const time = document.createElement('span');
            time.className = 'presence-time';
            // Tooltip carries the full status; visible label is the relative
            // timestamp of the last message (or "—" if they've never spoken).
            const rel = _formatRelative(entry.last_message_iso);
            time.textContent = rel || '—';
            const status = row.dataset.status;
            const statusLabel = status === 'online' ? 'Online'
                              : status === 'afk' ? 'Away'
                              : 'Offline';
            row.title = entry.last_message_iso
                ? `${statusLabel} · last message ${rel}`
                : `${statusLabel} · no messages yet`;
            row.appendChild(time);

            root.appendChild(row);
        }
    }

    // =====================================================================
    // Event handlers
    // =====================================================================

    function _onPresenceUpdate(msg) {
        _users = Array.isArray(msg.users) ? msg.users : [];
        _render();
    }

    function _onState(msg) {
        if (msg.username) {
            _selfUsername = msg.username;
            _render();
        }
    }

    // =====================================================================
    // Panel toggle
    // =====================================================================

    function _initToggle() {
        const btn = _toggle();
        const expand = _expandBtn();

        // Restore saved state
        const saved = localStorage.getItem('pattern-presence-panel');
        if (saved === 'collapsed') {
            _collapse();
        }

        if (btn) {
            btn.addEventListener('click', _collapse);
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
        _panelCollapsed = true;
        localStorage.setItem('pattern-presence-panel', 'collapsed');
    }

    function _expand() {
        const panel = _panel();
        const expand = _expandBtn();
        if (panel) panel.classList.remove('collapsed');
        if (expand) expand.classList.add('hidden');
        _panelCollapsed = false;
        localStorage.setItem('pattern-presence-panel', 'expanded');
    }

    // =====================================================================
    // Transient collapse (driven by the canvas pane)
    // =====================================================================
    // When the canvas opens on a mid-width screen, three side surfaces get
    // cramped, so the canvas asks presence to step aside. This is transient:
    // no localStorage write, and the user's own choice always wins — a
    // manual collapse is never undone by autoRestore, and a manual expand
    // while auto-collapsed just works (the class is already gone).
    let _autoCollapsed = false;

    function autoCollapse() {
        if (_panelCollapsed) return;   // user already had it collapsed
        const panel = _panel();
        const expand = _expandBtn();
        if (panel) panel.classList.add('collapsed');
        if (expand) expand.classList.remove('hidden');
        _autoCollapsed = true;
    }

    function autoRestore() {
        if (!_autoCollapsed) return;
        _autoCollapsed = false;
        if (_panelCollapsed) return;   // user chose collapsed in the meantime
        const panel = _panel();
        const expand = _expandBtn();
        if (panel) panel.classList.remove('collapsed');
        if (expand) expand.classList.add('hidden');
    }

    // =====================================================================
    // Initial fetch (covers the gap before the first WS broadcast)
    // =====================================================================

    async function _fetchInitial() {
        try {
            const r = await fetch('/api/users/presence', { credentials: 'same-origin' });
            if (!r.ok) return;
            const data = await r.json();
            if (Array.isArray(data.users)) {
                _users = data.users;
                _render();
            }
        } catch (e) {
            // Non-fatal — the WS broadcast on connect will populate.
        }
    }

    // =====================================================================
    // Init
    // =====================================================================

    function init() {
        _initToggle();
        Connection.on('presence_update', _onPresenceUpdate);
        Connection.on('state', _onState);
        _fetchInitial();

        // Re-render every 30s to (a) flip people from online → AFK locally
        // without requiring a server tick, and (b) keep "5m ago" current.
        if (_tickHandle) clearInterval(_tickHandle);
        _tickHandle = setInterval(_render, TICK_INTERVAL_MS);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    return { init, autoCollapse, autoRestore };
})();
