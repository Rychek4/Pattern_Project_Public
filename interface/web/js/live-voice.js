/**
 * live-voice.js — the phone screen for a live voice session.
 *
 * One button: tap to open the session (the mic
 * stays open, the server's voice detection owns turn-taking, you can cut
 * in), tap again to hang up. A silent session closes itself server-side
 * (VOICE_LIVE_IDLE_SECONDS). The screen shows one state word and the last
 * thing each side said.
 *
 * Wire protocol on /voice/live (voice/live/transport.py): binary frames are
 * audio — 16 kHz Int16 PCM up, 24 kHz Int16 PCM down; text frames are JSON
 * control. Server → phone: {type:"status", state}, {type:"transcript",
 * role, text, partial, row_id}, {type:"interrupted"}, {type:"closed",
 * reason}. Phone → server: {type:"background"|"foreground"|"hangup"}.
 *
 * Audio: capture through an AudioWorklet (js/live-worklet.js) with echo
 * cancellation on — the phone is on speaker, and the server's VAD must not
 * hear the model's own voice. Playback reuses the scheduled-buffer approach
 * of voice.js (gapless queue, 80 ms jitter pad) plus flush() on
 * "interrupted", which is the whole client side of barge-in.
 *
 * Browser requirements: secure context, getUserMedia, AudioWorklet,
 * WebSocket. Missing any → the Live button stays hidden.
 */

const LiveVoice = (() => {
  'use strict';

  const CAPTURE_RATE = 16000;
  const PLAYBACK_RATE = 24000;
  const FRAME_MS = 40;
  const JITTER_PAD_S = 0.08;

  const STATE_TEXT = {
    idle: 'Tap to talk',
    connecting: 'Connecting…',
    listening: 'Listening',
    speaking: 'Speaking',
    reconnecting: 'Reconnecting…',
    error: 'Something went wrong',
  };

  let state = 'idle';
  let ws = null;
  let audioCtx = null;
  let micStream = null;
  let workletNode = null;
  let wakeLock = null;
  let scheduledSources = [];
  let playCursor = 0;
  let leftover = null; // odd trailing byte of a PCM frame, carried to the next

  let els = {};
  const runningTools = new Map(); // call id → tool name

  function humanize(name) {
    return String(name || '').replace(/_/g, ' ');
  }

  function showTools() {
    if (!els.tool) return;
    if (runningTools.size === 0) {
      els.tool.classList.add('hidden');
      els.tool.textContent = '';
      return;
    }
    const names = [...new Set(runningTools.values())].map(humanize);
    els.tool.textContent = `Working on: ${names.join(', ')}…`;
    els.tool.classList.remove('hidden');
  }

  // ---- support -------------------------------------------------------

  function isSupported() {
    return !!(window.isSecureContext && navigator.mediaDevices &&
              navigator.mediaDevices.getUserMedia && window.AudioContext &&
              window.AudioWorkletNode && window.WebSocket);
  }

  function workletUrl() {
    // Carry this script's cache-buster onto the worklet URL (see
    // web_server._render_index_with_cachebust: only <script src> is stamped).
    const tag = document.querySelector('script[src*="/static/js/live-voice.js"]');
    const query = tag && tag.src.includes('?') ? tag.src.slice(tag.src.indexOf('?')) : '';
    return `/static/js/live-worklet.js${query}`;
  }

  // ---- UI --------------------------------------------------------------

  function setState(next, detail) {
    state = next;
    if (els.btn) {
      els.btn.classList.remove('idle', 'connecting', 'listening', 'speaking',
                               'reconnecting', 'error');
      els.btn.classList.add(next);
      els.btn.setAttribute('aria-label', STATE_TEXT[next] || next);
    }
    if (els.state) els.state.textContent = detail || STATE_TEXT[next] || next;
  }

  function showTranscript(role, text, partial) {
    const el = role === 'user' ? els.you : els.them;
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('partial', !!partial);
  }

  // The overlay pushes a history entry so the phone's back button (and
  // swipe-back) closes it instead of leaving the app.
  let historyPushed = false;

  function openOverlay() {
    els.overlay.classList.remove('hidden');
    showTranscript('user', '', false);
    showTranscript('assistant', '', false);
    if (!historyPushed) {
      try { history.pushState({ live: true }, ''); historyPushed = true; } catch (_) { /* fine */ }
    }
  }

  function closeOverlay() {
    els.overlay.classList.add('hidden');
    if (historyPushed) {
      historyPushed = false;
      try { history.back(); } catch (_) { /* fine */ }
    }
  }

  function leave() {
    stopSession();
    closeOverlay();
  }

  // ---- playback --------------------------------------------------------

  function schedulePcm(bytes) {
    // Int16 alignment: carry an odd trailing byte to the next frame.
    let chunk = bytes;
    if (leftover) {
      const merged = new Uint8Array(leftover.length + bytes.length);
      merged.set(leftover, 0);
      merged.set(bytes, leftover.length);
      chunk = merged;
      leftover = null;
    }
    const even = chunk.length & ~1;
    if (even < chunk.length) leftover = chunk.slice(even);
    if (even === 0) return;
    const samples = new Int16Array(chunk.buffer.slice(chunk.byteOffset, chunk.byteOffset + even));
    const buf = audioCtx.createBuffer(1, samples.length, PLAYBACK_RATE);
    const data = buf.getChannelData(0);
    for (let i = 0; i < samples.length; i++) data[i] = samples[i] / 32768;
    const src = audioCtx.createBufferSource();
    src.buffer = buf;
    src.connect(audioCtx.destination);
    const startAt = Math.max(audioCtx.currentTime + JITTER_PAD_S, playCursor);
    src.start(startAt);
    playCursor = startAt + buf.duration;
    scheduledSources.push(src);
    src.onended = () => {
      scheduledSources = scheduledSources.filter((s) => s !== src);
    };
  }

  function flushPlayback() {
    for (const s of scheduledSources) {
      try { s.stop(); } catch (_) { /* already stopped */ }
    }
    scheduledSources = [];
    playCursor = 0;
    leftover = null;
  }

  // ---- capture ---------------------------------------------------------

  async function startCapture() {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    await audioCtx.audioWorklet.addModule(workletUrl());
    const source = audioCtx.createMediaStreamSource(micStream);
    workletNode = new AudioWorkletNode(audioCtx, 'pcm-capture', {
      numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1,
      processorOptions: { targetRate: CAPTURE_RATE, frameMs: FRAME_MS },
    });
    workletNode.port.onmessage = (e) => {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(e.data);
    };
    // The processor only runs while connected to the graph; a muted gain
    // keeps the mic out of the speakers.
    const sink = audioCtx.createGain();
    sink.gain.value = 0;
    source.connect(workletNode).connect(sink).connect(audioCtx.destination);
  }

  function stopCapture() {
    if (workletNode) {
      try { workletNode.port.onmessage = null; workletNode.disconnect(); } catch (_) { /* gone */ }
      workletNode = null;
    }
    if (micStream) {
      for (const track of micStream.getTracks()) track.stop();
      micStream = null;
    }
  }

  // ---- socket ----------------------------------------------------------

  function connect() {
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${protocol}//${location.host}/voice/live`);
    ws.binaryType = 'arraybuffer';
    ws.onmessage = (e) => {
      if (e.data instanceof ArrayBuffer) {
        schedulePcm(new Uint8Array(e.data));
        return;
      }
      let msg;
      try { msg = JSON.parse(e.data); } catch (_) { return; }
      handleControl(msg);
    };
    ws.onclose = (e) => {
      ws = null;
      if (e.code === 4001) {
        location.href = '/auth/login';
        return;
      }
      const reasons = {
        4003: 'Live voice is off on the server',
        4004: 'No Gemini key on the server',
        4005: 'Could not load the identity',
      };
      const reason = reasons[e.code] || e.reason || '';
      stopSession(reason && state !== 'idle' ? reason : null);
    };
    ws.onerror = () => { /* onclose follows with the code */ };
  }

  function handleControl(msg) {
    switch (msg.type) {
      case 'status':
        if (msg.state === 'listening' || msg.state === 'speaking' || msg.state === 'connecting') {
          setState(msg.state);
        }
        break;
      case 'transcript':
        showTranscript(msg.role, msg.text, msg.partial);
        break;
      case 'tool':
        if (msg.state === 'running') runningTools.set(msg.id || msg.name, msg.name);
        else runningTools.delete(msg.id || msg.name);
        showTools();
        break;
      case 'interrupted':
        flushPlayback();
        setState('listening');
        break;
      case 'closed':
        // The server's last word; onclose follows and tears down.
        runningTools.clear();
        showTools();
        if (els.state && msg.reason && msg.reason !== 'hangup') {
          const friendly = {
            idle: 'Ended after a few minutes of silence. Tap to talk again.',
          };
          els.state.textContent = friendly[msg.reason] || `Ended: ${msg.reason}`;
        }
        break;
      default:
        break;
    }
  }

  function sendControl(type) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type }));
  }

  // ---- session ---------------------------------------------------------

  async function startSession() {
    openOverlay();
    setState('connecting');
    try {
      // AudioContext inside the tap: iOS only unlocks audio from a gesture.
      if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === 'suspended') await audioCtx.resume();
      flushPlayback();
      await startCapture();
      connect();
      if (navigator.wakeLock) {
        try { wakeLock = await navigator.wakeLock.request('screen'); } catch (_) { /* optional */ }
      }
    } catch (err) {
      stopSession(err && err.name === 'NotAllowedError' ? 'Microphone permission denied'
                                                         : (err && err.message) || 'Could not start');
    }
  }

  function stopSession(reasonText) {
    if (ws) {
      sendControl('hangup');
      try { ws.close(1000, 'hangup'); } catch (_) { /* already closed */ }
      ws = null;
    }
    stopCapture();
    flushPlayback();
    runningTools.clear();
    showTools();
    if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; }
    setState(reasonText ? 'error' : 'idle', reasonText || undefined);
  }

  function onTap() {
    if (state === 'idle' || state === 'error') startSession();
    else stopSession();
  }

  function onVisibility() {
    if (!ws) return;
    sendControl(document.hidden ? 'background' : 'foreground');
  }

  // ---- init ------------------------------------------------------------

  function init() {
    els = {
      open: document.getElementById('live-open-btn'),
      overlay: document.getElementById('live-overlay'),
      close: document.getElementById('live-close'),
      back: document.getElementById('live-back'),
      btn: document.getElementById('live-btn'),
      state: document.getElementById('live-state'),
      tool: document.getElementById('live-tool'),
      you: document.getElementById('live-you'),
      them: document.getElementById('live-them'),
    };
    if (!els.open || !els.overlay || !els.btn || !isSupported()) return;
    els.open.classList.remove('hidden');
    els.open.addEventListener('click', () => { openOverlay(); setState('idle'); });
    els.close.addEventListener('click', leave);
    if (els.back) els.back.addEventListener('click', leave);
    els.btn.addEventListener('click', onTap);
    window.addEventListener('popstate', () => {
      // Back button / swipe-back while the overlay is open: close it.
      if (historyPushed) {
        historyPushed = false;
        stopSession();
        els.overlay.classList.add('hidden');
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !els.overlay.classList.contains('hidden')) leave();
    });
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', () => stopSession());
    setState('idle');
  }

  document.addEventListener('DOMContentLoaded', init);

  return { init, isSupported };
})();
