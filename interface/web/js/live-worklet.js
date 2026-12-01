/**
 * live-worklet.js — microphone capture for live voice.
 *
 * Runs on the audio rendering thread. Takes the mic at whatever rate the
 * AudioContext runs (44.1k or 48k on phones), resamples to 16 kHz by linear
 * interpolation, and posts Int16 PCM frames of FRAME_MS to the main thread,
 * which forwards each one to the /voice/live socket as a binary frame.
 *
 * Loaded with audioWorklet.addModule() by live-voice.js, which stamps the
 * URL with the same ?v= its own script tag carries: the server's
 * cache-buster only rewrites <script src> tags, not URLs fetched from JS.
 */

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    this.targetRate = opts.targetRate || 16000;
    this.frameMs = opts.frameMs || 40;
    this.frameSamples = Math.round(this.targetRate * this.frameMs / 1000);
    this.ratio = sampleRate / this.targetRate; // `sampleRate` is the worklet global
    this.carry = new Float32Array(0);          // input samples not yet consumed
    this.readPos = 0;                          // fractional read position in carry
    this.out = new Int16Array(this.frameSamples);
    this.outLen = 0;
    this.muted = false;
    this.port.onmessage = (e) => {
      if (e.data && e.data.type === 'mute') this.muted = !!e.data.value;
    };
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (!channel || this.muted) return true;

    // Append this block to the carry buffer.
    const merged = new Float32Array(this.carry.length + channel.length);
    merged.set(this.carry, 0);
    merged.set(channel, this.carry.length);

    // Resample: read at fractional positions, linear interpolation.
    let pos = this.readPos;
    const last = merged.length - 1;
    while (pos + 1 <= last) {
      const i = Math.floor(pos);
      const frac = pos - i;
      const sample = merged[i] + (merged[i + 1] - merged[i]) * frac;
      const clamped = Math.max(-1, Math.min(1, sample));
      this.out[this.outLen++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7FFF;
      if (this.outLen === this.frameSamples) {
        // Transfer the frame's bytes; allocate a fresh frame buffer.
        this.port.postMessage(this.out.buffer, [this.out.buffer]);
        this.out = new Int16Array(this.frameSamples);
        this.outLen = 0;
      }
      pos += this.ratio;
    }

    // Keep the unconsumed tail (from floor(pos)) and the fractional offset.
    const keepFrom = Math.floor(pos);
    this.carry = merged.subarray(Math.min(keepFrom, merged.length));
    this.readPos = pos - keepFrom;
    return true;
  }
}

registerProcessor('pcm-capture', PcmCaptureProcessor);
