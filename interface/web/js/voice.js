/**
 * Pattern Project - Voice (phone as the voice in the room)
 *
 * Tap-to-talk in the browser, designed for a phone on speakerphone. A small
 * state machine:
 *
 *   IDLE → RECORDING → SENDING → PLAYING → IDLE
 *                 (any failure surfaces a system message and returns to IDLE)
 *
 * Tap-to-toggle, not hold-to-talk: tap starts recording (pulsing button,
 * 60s cap), tap again stops and sends. Tap during playback stops the audio
 * client-side (generation itself is not interrupted).
 *
 * The server contract:
 *   POST /voice/talk with the recorder's container type (webm/ogg on
 *   Chrome/Firefox, mp4 on iOS Safari) and Accept: audio/wav; auth is the
 *   existing session cookie. The transcript and reply text arrive in the
 *   chat through the normal websocket voice-event path — this module only
 *   handles audio capture and playback.
 */

const Voice = (() => {
    const MAX_RECORD_MS = 60000;

    // In preference order. Chrome/Android → webm/opus, Firefox → ogg/opus,
    // iOS Safari → mp4 (AAC). An empty string falls back to the browser's
    // default container.
    const MIME_CANDIDATES = [
        'audio/webm;codecs=opus',
        'audio/ogg;codecs=opus',
        'audio/mp4',
    ];

    let state = 'idle';          // idle | recording | sending | playing
    let btn = null;
    let recorder = null;
    let micStream = null;
    let chunks = [];
    let capTimer = null;
    let audioEl = null;          // single reused element (iOS gesture chain)
    let currentUrl = null;       // object URL of the reply being played
    let audioCtx = null;         // Web Audio context for streamed playback

    function isSupported() {
        // getUserMedia only exists in secure contexts (HTTPS or localhost),
        // so this also hides the button where the mic could never work.
        return !!(navigator.mediaDevices &&
                  navigator.mediaDevices.getUserMedia &&
                  window.MediaRecorder);
    }

    function pickMime() {
        for (const m of MIME_CANDIDATES) {
            if (MediaRecorder.isTypeSupported(m)) return m;
        }
        return '';
    }

    const TITLES = {
        idle: 'Tap to talk',
        recording: 'Recording — tap to send',
        sending: 'Sending…',
        playing: 'Playing — tap to stop',
    };

    // Status-bar text per state. Recording is handled by the live timer;
    // the "thinking" sub-phase overwrites the sending text when the server
    // confirms it heard us (response headers = STT done, brain running).
    const STATUS_TEXT = {
        idle: 'Ready',
        sending: 'Voice: sending…',
        get playing() { return `Voice: ${App.aiName()} is speaking — tap to stop`; },
    };

    function setVoiceStatus(text) {
        const status = document.getElementById('status-text');
        if (status) status.textContent = text;
    }

    // Live recording readout: "Voice: recording 0:07 / 1:00 — tap to send".
    let recTimerInterval = null;
    let recStartedAt = 0;

    function _fmtSecs(s) {
        const m = Math.floor(s / 60);
        return `${m}:${String(s % 60).padStart(2, '0')}`;
    }

    function _updateRecStatus() {
        const elapsed = Math.floor((Date.now() - recStartedAt) / 1000);
        setVoiceStatus(`Voice: recording ${_fmtSecs(elapsed)} / ` +
                       `${_fmtSecs(MAX_RECORD_MS / 1000)} — tap to send`);
    }

    function setState(next) {
        state = next;
        if (state === 'recording') {
            recStartedAt = Date.now();
            _updateRecStatus();
            if (!recTimerInterval) recTimerInterval = setInterval(_updateRecStatus, 1000);
        } else {
            if (recTimerInterval) {
                clearInterval(recTimerInterval);
                recTimerInterval = null;
            }
            if (STATUS_TEXT[state]) setVoiceStatus(STATUS_TEXT[state]);
        }
        if (!btn) return;
        btn.classList.toggle('recording', state === 'recording');
        btn.classList.toggle('sending', state === 'sending');
        btn.classList.toggle('playing', state === 'playing');
        btn.title = TITLES[state] || TITLES.idle;
    }

    function fail(message) {
        // Reset state FIRST — setState('idle') writes "Ready" to the status
        // bar, and the error text below must survive it.
        setState('idle');
        // NOTE: `Chat` is a lexical global (const in chat.js), NOT a window
        // property — `window.Chat` is undefined and a guard on it silently
        // swallowed every voice error. Check the binding itself.
        if (typeof Chat !== 'undefined' && Chat.addSystemMessage) {
            Chat.addSystemMessage(`⚠️ ${message}`);
        }
        // Belt and braces: errors must be visible even if the chat is
        // scrolled away or the message is missed on a small screen — put
        // the reason in the status bar and flash the button red.
        setVoiceStatus(`Voice: ${message}`);
        if (btn) {
            btn.classList.add('error');
            setTimeout(() => { if (btn) btn.classList.remove('error'); }, 3000);
        }
    }

    function stopMic() {
        if (micStream) {
            micStream.getTracks().forEach((t) => t.stop());
            micStream = null;
        }
    }

    function clearCapTimer() {
        if (capTimer) {
            clearTimeout(capTimer);
            capTimer = null;
        }
    }

    // ------------------------------------------------------------------
    // Recording
    // ------------------------------------------------------------------
    async function startRecording() {
        let stream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({
                // Browser AEC/NS is the speakerphone-mode workhorse — the
                // reply plays out of the same phone that records the next turn.
                audio: { echoCancellation: true, noiseSuppression: true },
            });
        } catch (e) {
            fail('Microphone unavailable — check the browser’s mic permission.');
            return;
        }

        const mime = pickMime();
        try {
            recorder = mime
                ? new MediaRecorder(stream, { mimeType: mime })
                : new MediaRecorder(stream);
        } catch (e) {
            stream.getTracks().forEach((t) => t.stop());
            fail('Voice recording isn’t supported in this browser.');
            return;
        }

        micStream = stream;
        chunks = [];
        recorder.ondataavailable = (e) => {
            if (e.data && e.data.size) chunks.push(e.data);
        };
        recorder.onstop = () => {
            clearCapTimer();
            stopMic();
            const type = recorder.mimeType || mime || 'audio/webm';
            const blob = new Blob(chunks, { type });
            chunks = [];
            recorder = null;
            if (!blob.size) {
                fail('Nothing recorded — try again.');
                return;
            }
            send(blob);
        };

        recorder.start();
        setState('recording');
        capTimer = setTimeout(() => {
            if (state === 'recording') stopAndSend();
        }, MAX_RECORD_MS);
    }

    function stopAndSend() {
        clearCapTimer();
        if (recorder && recorder.state !== 'inactive') {
            setState('sending');   // immediate feedback; onstop does the POST
            recorder.stop();
        } else {
            setState('idle');
        }
    }

    // ------------------------------------------------------------------
    // Server round-trip
    // ------------------------------------------------------------------

    // Streaming needs fetch ReadableStream + Web Audio. Anything without
    // them falls back to the batch path automatically.
    function canStreamPlayback() {
        return !!(window.AudioContext || window.webkitAudioContext) &&
               typeof ReadableStream !== 'undefined' &&
               typeof Response !== 'undefined' &&
               'body' in Response.prototype;
    }

    function send(blob) {
        if (canStreamPlayback()) sendStreaming(blob);
        else sendBatch(blob);
    }

    // Shared handling for 401s and JSON (error / text-only) responses.
    // Returns true if the caller should stop (response fully handled).
    async function handleNonAudioResponse(resp) {
        if (resp.status === 401) {
            fail('Session expired — please log in again.');
            setTimeout(() => { window.location.href = '/auth/login'; }, 1500);
            return true;
        }
        const ctype = (resp.headers.get('content-type') || '').toLowerCase();
        if (resp.ok && ctype.startsWith('audio/')) return false;

        // JSON path: pipeline disabled, STT/LLM failure, empty transcript,
        // or TTS unavailable (text-only success — the reply text still
        // arrives in the chat over the websocket).
        let data = null;
        try { data = await resp.json(); } catch (e) { /* non-JSON error body */ }
        if (!resp.ok) {
            fail((data && data.error) || `Voice request failed (${resp.status}).`);
        } else if (data && data.error) {
            fail(data.error);
        } else {
            setState('idle');
        }
        return true;
    }

    async function sendBatch(blob) {
        setState('sending');
        let resp;
        try {
            resp = await fetch('/voice/talk', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    // Strip codec params: the server allowlist keys on the
                    // bare container type anyway, and some browsers report
                    // exotic parameter strings.
                    'Content-Type': (blob.type || 'audio/webm').split(';')[0],
                    'Accept': 'audio/wav',
                },
                body: blob,
            });
        } catch (e) {
            fail('Network error — voice message not sent.');
            return;
        }
        if (await handleNonAudioResponse(resp)) return;
        play(await resp.blob());
    }

    // ------------------------------------------------------------------
    // Streaming round-trip
    // ------------------------------------------------------------------
    // Raw 24kHz PCM chunks arrive as the AI speaks; the Web Audio scheduler
    // plays them gaplessly, starting on the first chunk. Tap = abort the
    // fetch and silence the scheduled audio — the server finishes the
    // turn regardless (the mind doesn't know whether audio is attached).

    let streamAbort = null;      // AbortController for the in-flight stream
    let scheduledSources = [];   // AudioBufferSourceNodes queued to play
    let playCursor = 0;          // AudioContext time where the next buffer starts
    let drainTimer = null;       // returns state to idle after the tail plays

    function stopStreaming() {
        if (streamAbort) {
            streamAbort.abort();
            streamAbort = null;
        }
        scheduledSources.forEach((s) => { try { s.stop(); } catch (e) { /* already done */ } });
        scheduledSources = [];
        playCursor = 0;
        if (drainTimer) { clearTimeout(drainTimer); drainTimer = null; }
        setState('idle');
    }

    function schedulePcmChunk(bytes, sampleRate) {
        // Copy so the Int16 view starts at byte offset 0 regardless of how
        // the network handed us the Uint8Array.
        const pcm = new Int16Array(bytes.slice().buffer);
        if (!pcm.length) return;
        const f32 = new Float32Array(pcm.length);
        for (let i = 0; i < pcm.length; i++) f32[i] = pcm[i] / 32768;

        const buf = audioCtx.createBuffer(1, f32.length, sampleRate);
        buf.getChannelData(0).set(f32);
        const src = audioCtx.createBufferSource();
        src.buffer = buf;
        src.connect(audioCtx.destination);
        // Small initial latency pad absorbs network jitter on chunk one.
        const startAt = Math.max(audioCtx.currentTime + 0.08, playCursor);
        src.start(startAt);
        playCursor = startAt + buf.duration;
        scheduledSources.push(src);
    }

    async function sendStreaming(blob) {
        setState('sending');
        streamAbort = new AbortController();
        let resp;
        try {
            resp = await fetch('/voice/talk/stream', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': (blob.type || 'audio/webm').split(';')[0],
                },
                body: blob,
                signal: streamAbort.signal,
            });
        } catch (e) {
            if (e && e.name === 'AbortError') { setState('idle'); return; }
            fail('Network error — voice message not sent.');
            return;
        }
        if (await handleNonAudioResponse(resp)) return;

        // Headers are in: the server heard us (X-Transcription is set) and
        // the brain is running. Everything between here and the first audio
        // chunk is thinking time.
        setVoiceStatus(`Voice: heard you — ${App.aiName()} is thinking…`);

        const sampleRate = parseInt(resp.headers.get('x-sample-rate') || '24000', 10);
        const reader = resp.body.getReader();
        scheduledSources = [];
        playCursor = 0;
        let leftover = null;   // odd trailing byte: Int16 frames need pairs
        let started = false;

        try {
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                let bytes = value;
                if (leftover) {
                    const merged = new Uint8Array(leftover.length + bytes.length);
                    merged.set(leftover, 0);
                    merged.set(bytes, leftover.length);
                    bytes = merged;
                    leftover = null;
                }
                const usable = bytes.length & ~1;
                if (bytes.length !== usable) {
                    leftover = bytes.slice(usable);
                    bytes = bytes.slice(0, usable);
                }
                if (!bytes.length) continue;
                schedulePcmChunk(bytes, sampleRate);
                if (!started) {
                    started = true;
                    setState('playing');
                }
            }
        } catch (e) {
            if (e && e.name === 'AbortError') return; // user tapped stop
            fail('Voice stream interrupted.');
            return;
        }

        if (!started) {
            // Stream ended with zero audio (e.g. every TTS chunk failed).
            // The reply text still reaches the chat over the websocket.
            fail('No audio came back — check the chat for the text reply.');
            return;
        }

        // All bytes received; go idle once the scheduled tail finishes.
        const remaining = Math.max(0, playCursor - audioCtx.currentTime);
        drainTimer = setTimeout(() => {
            drainTimer = null;
            scheduledSources = [];
            playCursor = 0;
            if (state === 'playing') setState('idle');
        }, remaining * 1000 + 150);
    }

    // ------------------------------------------------------------------
    // Playback
    // ------------------------------------------------------------------
    function releaseUrl() {
        if (currentUrl) {
            URL.revokeObjectURL(currentUrl);
            currentUrl = null;
        }
    }

    function play(blob) {
        releaseUrl();
        currentUrl = URL.createObjectURL(blob);
        audioEl.src = currentUrl;
        audioEl.onended = () => {
            releaseUrl();
            setState('idle');
        };
        audioEl.onerror = () => {
            releaseUrl();
            fail('Couldn’t play the reply audio.');
        };
        setState('playing');
        const p = audioEl.play();
        if (p && p.catch) {
            p.catch(() => {
                // Autoplay policy: playback must chain from the tap gesture.
                // If the browser still refuses, don't leave the UI stuck.
                releaseUrl();
                fail('Playback was blocked by the browser — tap the mic to try another turn.');
            });
        }
    }

    function stopPlayback() {
        if (audioEl) {
            audioEl.pause();
            audioEl.removeAttribute('src');
        }
        releaseUrl();
        setState('idle');
    }

    // ------------------------------------------------------------------
    // Wiring
    // ------------------------------------------------------------------
    function onTap() {
        // Created/resumed inside the user-gesture chain so iOS lets audio
        // play later from the fetch handler — both the <audio> element
        // (batch path) and the AudioContext (streaming path).
        if (!audioEl) audioEl = new Audio();
        if (canStreamPlayback()) {
            if (!audioCtx) {
                const Ctx = window.AudioContext || window.webkitAudioContext;
                audioCtx = new Ctx();
            }
            if (audioCtx.state === 'suspended') {
                audioCtx.resume().catch(() => { /* retried on next tap */ });
            }
        }

        if (state === 'idle') startRecording();
        else if (state === 'recording') stopAndSend();
        else if (state === 'playing') {
            // Whichever pipeline is speaking, a tap silences it. The
            // server-side turn completes either way.
            if (streamAbort || scheduledSources.length) stopStreaming();
            else stopPlayback();
        }
        // sending: taps are ignored — the turn is already in flight
    }

    // The cascade (record → STT → brain → TTS) is deprecated in favour of
    // live voice. The button is retired first; the routes, this module and
    // the per-message replay button stay until live voice has held up. Set
    // true to bring it back.
    const SHOW_CASCADE_BUTTON = false;

    function init() {
        btn = document.getElementById('voice-btn');
        if (!btn) return;
        if (!isSupported()) return; // button stays hidden
        if (!SHOW_CASCADE_BUTTON) return; // deprecated: stays hidden
        btn.classList.remove('hidden');
        btn.title = TITLES.idle;
        btn.addEventListener('click', onTap);
    }

    document.addEventListener('DOMContentLoaded', init);

    return { init };
})();
