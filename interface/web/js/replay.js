/**
 * Pattern Project - Per-reply audio button
 *
 * A small speaker button in every assistant message header. Clicking it
 * fetches GET /voice/replay/{message_id} — the server serves the cached
 * audio of a just-spoken voice turn instantly, or synthesizes the reply
 * on demand through the same TTS pipeline — and plays it. One reply
 * speaks at a time; clicking the playing button stops it.
 *
 * Wiring: chat.js calls Replay.attach(msgEl, messageId) wherever an
 * assistant message with a known conversation row id is rendered (history
 * replay, streamed replies, pulse/reminder/telegram bubbles, voice turns).
 * app.js calls Replay.setAvailable() from the server's state payload —
 * when TTS isn't configured there are NO buttons, not disabled ones.
 * attach() always stamps data-message-id, so availability arriving after
 * render (a reconnect state re-sync) can add buttons retroactively.
 *
 * States (data-state on the button): idle 🔊 → loading (pulsing) →
 * playing ⏹ → idle. Failures flash the button red and surface a system
 * message, mirroring voice.js's fail() affordance.
 */

const Replay = (() => {
    let available = false;   // from the state payload's tts_replay_available
    let audioEl = null;      // single shared element (iOS gesture chain)
    let currentBtn = null;   // the button whose audio is loading/playing
    let currentUrl = null;   // object URL of the audio being played
    let abortCtrl = null;    // in-flight fetch, cancellable by a second click

    const TITLES = {
        idle: 'Play this reply aloud',
        loading: 'Fetching audio — click to cancel',
        playing: 'Playing — click to stop',
    };

    function _setState(btn, state) {
        if (!btn) return;
        btn.dataset.state = state;
        btn.textContent = state === 'playing' ? '⏹' : '🔊';
        btn.title = TITLES[state] || TITLES.idle;
    }

    function _flashError(btn, title) {
        if (!btn) return;
        btn.classList.add('error');
        if (title) btn.title = title;
        setTimeout(() => {
            btn.classList.remove('error');
            if (btn.dataset.state === 'idle') btn.title = TITLES.idle;
        }, 3000);
    }

    function _fail(btn, message) {
        _stop();
        // Same lexical-global guard as voice.js: `Chat` is a const, not a
        // window property.
        if (typeof Chat !== 'undefined' && Chat.addSystemMessage) {
            Chat.addSystemMessage(`⚠️ ${message}`);
        }
        _flashError(btn, message);
    }

    /** Stop whatever is loading or playing and return every button to idle. */
    function _stop() {
        if (abortCtrl) {
            abortCtrl.abort();
            abortCtrl = null;
        }
        if (audioEl) {
            audioEl.pause();
            audioEl.removeAttribute('src');
        }
        if (currentUrl) {
            URL.revokeObjectURL(currentUrl);
            currentUrl = null;
        }
        if (currentBtn) {
            _setState(currentBtn, 'idle');
            currentBtn = null;
        }
    }

    async function _start(btn, messageId) {
        _stop();
        currentBtn = btn;
        _setState(btn, 'loading');
        abortCtrl = new AbortController();

        let resp;
        try {
            resp = await fetch(`/voice/replay/${messageId}`, {
                credentials: 'same-origin',
                signal: abortCtrl.signal,
            });
        } catch (e) {
            if (e && e.name === 'AbortError') return; // second click cancelled
            _fail(btn, 'Network error — couldn’t fetch the reply audio.');
            return;
        }
        abortCtrl = null;

        if (resp.status === 401) {
            _fail(btn, 'Session expired — please log in again.');
            setTimeout(() => { window.location.href = '/auth/login'; }, 1500);
            return;
        }
        if (resp.status === 204) {
            // Sanitized to silence (pure code, markdown scaffolding, …).
            // Quiet inline affordance, not a chat interruption.
            _stop();
            _flashError(btn, 'Nothing speakable in this reply');
            return;
        }
        if (!resp.ok) {
            let detail = null;
            try { detail = (await resp.json()).error; } catch (e) { /* non-JSON */ }
            _fail(btn, detail || `Couldn’t get audio for this reply (${resp.status}).`);
            return;
        }

        const truncated = resp.headers.get('x-replay-truncated') === '1';
        const blob = await resp.blob();

        // A second click may have stopped this replay while the body was
        // still downloading — currentBtn moving on means this one is dead.
        if (currentBtn !== btn) return;

        currentUrl = URL.createObjectURL(blob);
        audioEl.src = currentUrl;
        audioEl.onended = () => _stop();
        audioEl.onerror = () => _fail(btn, 'Couldn’t play the reply audio.');

        _setState(btn, 'playing');
        if (truncated) {
            btn.title = 'Playing the start of this reply (audio is capped) — click to stop';
        }
        const p = audioEl.play();
        if (p && p.catch) {
            p.catch(() => {
                // Autoplay policy: playback chains from the click gesture,
                // but a slow fetch can outlive the gesture window on iOS.
                _fail(btn, 'Playback was blocked by the browser — click again to retry.');
            });
        }
    }

    function _onClick(btn) {
        // Created inside the user-gesture chain so iOS lets the fetch
        // handler start playback later.
        if (!audioEl) audioEl = new Audio();

        if (btn === currentBtn) {
            _stop();   // covers both loading (cancel) and playing (stop)
            return;
        }
        _start(btn, parseInt(btn.closest('.message').dataset.messageId, 10));
    }

    function _addButton(msgEl) {
        const header = msgEl.querySelector('.message-header');
        if (!header || header.querySelector('.message-replay')) return;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'message-replay';
        _setState(btn, 'idle');
        btn.addEventListener('click', () => _onClick(btn));
        // Keep the private badge (margin-left:auto) as the rightmost item.
        const badge = header.querySelector('.message-private-badge');
        if (badge) header.insertBefore(btn, badge);
        else header.appendChild(btn);
    }

    function _removeButton(msgEl) {
        const btn = msgEl.querySelector('.message-replay');
        if (btn) {
            if (btn === currentBtn) _stop();
            btn.remove();
        }
    }

    /**
     * Feature gate from the state payload (tts_replay_available). Applied
     * retroactively in both directions: enabling adds buttons to every
     * already-stamped message, disabling removes them (and silences any
     * active playback).
     */
    function setAvailable(on) {
        available = !!on;
        document.querySelectorAll('.message.assistant[data-message-id]')
            .forEach((el) => (available ? _addButton(el) : _removeButton(el)));
    }

    /**
     * Anchor a rendered assistant message to its conversation row id and
     * (when the feature is available) give it the audio button. Idempotent;
     * non-assistant messages and null ids are ignored, so callers can pass
     * whatever the payload had.
     */
    function attach(msgEl, messageId) {
        if (!msgEl || messageId == null) return;
        if (!msgEl.classList.contains('assistant')) return;
        msgEl.dataset.messageId = String(messageId);
        if (available) _addButton(msgEl);
    }

    return { attach, setAvailable };
})();
