// ==UserScript==
// @name         Adobe Connect Attendance Monitor (Phase 3 — Read-Only DOM + Strategy C Audio)
// @namespace    adobe-connect-monitor-phase3
// @version      0.3.4
// @description  پایشگر فقط-خواندنی ادوبی کانکت (چت، نظرسنجی، چت خصوصی، میکروفون، صدای هوشمند استراتژی C و شنود زنده درخواستی بدون مصرف توکن) با پنل شناور قابل جابه‌جایی.
// @match        https://webinar3.um.ac.ir/common/meetinghtml/*
// @match        *://*.um.ac.ir/common/meetinghtml/*
// @match        *://*.adobeconnect.com/common/meetinghtml/*
// @match        *://*/*common/meetinghtml/*
// @match        *://*.um.ac.ir/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  "use strict";

  if (!location.pathname.includes("/common/meetinghtml/")) return;

  const WS_URL = "ws://127.0.0.1:8765";
  const HYDRATION_GRACE_MS = 8000;
  const BULK_HISTORY_BATCH_LIMIT = 6;
  const HEARTBEAT_INTERVAL_MS = 8000;
  const ROSTER_SCAN_INTERVAL_MS = 4000;
  const PILL_ID = "ac-p2-monitor-pill";
  const PILL_POS_STORAGE_KEY = "ac_monitor_pill_pos_v1";
  const PILL_MARGIN_PX = 8;
  const DRAG_THRESHOLD_PX = 4;

  // Audio Strategy C Pure-JS RMS Silence Gate Constants
  const TARGET_SR = 16000;
  const RMS_SPEECH_THRESHOLD = 0.015;
  const SILENCE_HANGOVER_MS = 500;
  const MIN_CHUNK_SAMPLES = Math.floor(TARGET_SR * 1.5); // 1.5s
  const MAX_CHUNK_SAMPLES = Math.floor(TARGET_SR * 4.5); // 4.5s hard ceiling
  const OVERLAP_SAMPLES = Math.floor(TARGET_SR * 0.7);   // 0.7s trailing overlap
  const PREROLL_SAMPLES = Math.floor(TARGET_SR * 0.25);  // 0.25s leading pre-roll

  // On-demand live clip constants (0 Gemini tokens)
  const MIN_LIVE_CLIP_SEC = 5;
  const MAX_LIVE_CLIP_SEC = 20;

  // Verified um.ac.ir Adobe Connect CSS-module selectors
  const SEL_CHAT_ROW = '[class*="chatIndividualMessage--"]';
  const SEL_CHAT_SENDER = '[class*="chatMessageSender--"]';
  const SEL_CHAT_BODY = '[class*="chatIndividualMessageContent--"]';
  const SEL_ATTENDEE_NAME = '[class*="attendeeUserName--"]';

  // Persian UI status maps
  const STATE_LABELS_FA = {
    IDLE: "آماده‌باش",
    ROLL_CALL_ACTIVE: "کول‌داون",
    MUTED: "بی‌صدا",
  };

  const AUDIO_CTX_LABELS_FA = {
    running: "فعال",
    suspended: "قفل",
    closed: "بسته",
    idle: "آماده",
  };

  const bootTime = Date.now();
  let ws = null;
  let wsConnected = false;
  let reconnectDelayMs = 2000;
  let minimized = false;

  // Pill drag state
  let pillHasCustomPos = false;
  let pillIsDragging = false;
  let pillSuppressClickUntil = 0;

  // DOM state
  const seenChatKeys = new Map();
  const seenTabIds = new Set();
  const seenPollSigs = new Set();
  const raisedHandHistory = [];
  let prevRaisedHandCount = 0;
  let lastMicActive = false;
  let lastRosterSig = "";
  let lastBreakoutSig = "";

  // Audio capture state (Read-only — NEVER mutes or alters user playback)
  const trackedPCs = new Set();
  const hookedTrackIds = new Set();
  const externalAudioCtxs = new Set();
  const webAudioTaps = new Map(); // AudioContext -> tap object
  let webAudioTapCount = 0;
  let origAudioConnect = null;

  let audioCtx = null;
  let audioMixNode = null;
  let audioProcessorReady = false;
  let ownProcessorNode = null;
  let currentRms = 0;

  // Multi-source audio router (prevents silent contexts from interleaving zeros)
  let activeAudioSourceId = null;
  const sourceLastRms = new Map();

  // Speech gate buffers (Strategy C armed monitoring)
  let speechActive = false;
  let silenceStartMs = 0;
  let speechChunks = [];
  let speechSampleCount = 0;
  let preRollBuffer = new Int16Array(0);

  // On-demand live listen capture buffer (bypasses audioArmed & RMS silence gate)
  let liveCapture = null;

  const serverStats = {
    state: "IDLE",
    hostsCount: 0,
    alertsSent: 0,
    audioArmed: false,
    audioRemainingSec: 0,
    audioChunksAnalyzed: 0,
    geminiTotalTokens: 0,
  };

  let pillEls = null;

  function getTotalTrackCount() {
    return hookedTrackIds.size + webAudioTapCount;
  }

  function getEffectiveAudioCtxState() {
    for (const ctx of externalAudioCtxs) {
      if (ctx && ctx.state === "running") return "running";
    }
    if (audioCtx && audioCtx.state === "running") return "running";
    for (const ctx of externalAudioCtxs) {
      if (ctx && ctx.state) return ctx.state;
    }
    return audioCtx ? audioCtx.state : "idle";
  }

  // ---------------------------------------------------------------------------
  // 0. WebAudio (AudioWorklet), WebRTC & Media Audio Hooks (at document-start)
  // ---------------------------------------------------------------------------
  function resetSpeechGate() {
    speechActive = false;
    silenceStartMs = 0;
    speechChunks = [];
    speechSampleCount = 0;
  }

  function cancelLiveCaptureSilent() {
    if (!liveCapture) return;
    if (liveCapture.timerId !== null) {
      clearTimeout(liveCapture.timerId);
    }
    liveCapture = null;
  }

  function concatInt16(arrays, totalLen) {
    const out = new Int16Array(totalLen);
    let offset = 0;
    for (const arr of arrays) {
      out.set(arr, offset);
      offset += arr.length;
    }
    return out;
  }

  function downsampleTo16kInt16(float32Input, inputRate) {
    if (inputRate <= TARGET_SR) {
      const out = new Int16Array(float32Input.length);
      for (let i = 0; i < float32Input.length; i += 1) {
        const s = Math.max(-1, Math.min(1, float32Input[i]));
        out[i] = s < 0 ? s * 32768 : s * 32767;
      }
      return out;
    }
    const ratio = inputRate / TARGET_SR;
    const outLen = Math.floor(float32Input.length / ratio);
    const out = new Int16Array(outLen);
    for (let i = 0; i < outLen; i += 1) {
      const start = Math.floor(i * ratio);
      const end = Math.min(float32Input.length, Math.floor((i + 1) * ratio));
      let acc = 0;
      let count = 0;
      for (let j = start; j < end; j += 1) {
        acc += float32Input[j];
        count += 1;
      }
      const avg = count > 0 ? acc / count : 0;
      const clamped = Math.max(-1, Math.min(1, avg));
      out[i] = clamped < 0 ? clamped * 32768 : clamped * 32767;
    }
    return out;
  }

  function encodeWavBase64(pcm16, sampleRate) {
    const byteLength = pcm16.length * 2;
    const buf = new ArrayBuffer(44 + byteLength);
    const view = new DataView(buf);
    const writeStr = (off, str) => {
      for (let i = 0; i < str.length; i += 1) view.setUint8(off + i, str.charCodeAt(i));
    };

    writeStr(0, "RIFF");
    view.setUint32(4, 36 + byteLength, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); // PCM
    view.setUint16(22, 1, true); // Mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, "data");
    view.setUint32(40, byteLength, true);

    const outBytes = new Uint8Array(buf);
    const pcmBytes = new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength);
    outBytes.set(pcmBytes, 44);

    let binary = "";
    const step = 8192;
    for (let i = 0; i < outBytes.length; i += step) {
      const slice = outBytes.subarray(i, Math.min(i + step, outBytes.length));
      binary += String.fromCharCode.apply(null, slice);
    }
    return btoa(binary);
  }

  function finishLiveClipCapture(fromTimeout) {
    if (!liveCapture) return;
    const cap = liveCapture;
    liveCapture = null;
    if (cap.timerId !== null) {
      clearTimeout(cap.timerId);
      cap.timerId = null;
    }

    if (cap.sampleCount < Math.floor(TARGET_SR * 0.5)) {
      const ctxState = getEffectiveAudioCtxState();
      const msg =
        ctxState !== "running"
          ? "⚠️ قفل صدای مرورگر بسته است؛ یک‌بار دکمه «🔓 باز کردن قفل صدا» را در صفحه کلاس بزنید."
          : "⚠️ هیچ داده صوتی در این بازه از صفحه کلاس دریافت نشد (احتمالاً جریان صدای کلاس متوقف یا قفل است).";
      sendEvent("live_clip_error", {
        request_id: cap.requestId,
        code: ctxState !== "running" ? "audio_locked" : "no_audio_frames",
        message: msg,
      });
      showToast("ضبط زنده ناموفق بود");
      updatePill();
      return;
    }

    const merged = concatInt16(cap.chunks, cap.sampleCount);
    const actualDur = Number((merged.length / TARGET_SR).toFixed(2));
    const wavB64 = encodeWavBase64(merged, TARGET_SR);

    const sent = sendEvent("live_clip_audio", {
      request_id: cap.requestId,
      mime_type: "audio/wav",
      sample_rate: TARGET_SR,
      duration_sec: actualDur,
      peak_rms: Number(cap.peakRms.toFixed(4)),
      partial: Boolean(fromTimeout),
      data_b64: wavB64,
    });
    showToast(sent ? `✅ صدای زنده (${actualDur} ثانیه) به تلگرام ارسال شد` : "❌ خطا در ارسال صدای زنده");
    updatePill();
  }

  async function startLiveClipCapture(requestId, durationSec) {
    const reqId = String(requestId || "");
    const dur = Math.max(MIN_LIVE_CLIP_SEC, Math.min(MAX_LIVE_CLIP_SEC, Math.round(Number(durationSec) || 10)));

    if (liveCapture) {
      sendEvent("live_clip_error", {
        request_id: reqId,
        code: "busy",
        message: "⏳ یک ضبط زنده هم‌اکنون در حال انجام است؛ لطفاً چند ثانیه صبر کنید.",
      });
      return;
    }

    // Opportunistic rescan in case tracks attached lazily
    for (const pc of trackedPCs) scanPeerReceivers(pc);
    scanMediaElements();

    if (getTotalTrackCount() === 0) {
      sendEvent("live_clip_error", {
        request_id: reqId,
        code: "no_tracks",
        message:
          "⚠️ هیچ کانال صوتی فعالی در صفحه کلاس شناسایی نشد (ترک: 0). مطمئن شوید صدای کلاس وصل است یا یک‌بار دکمه «🔄 بروزرسانی» را در صفحه کلاس بزنید.",
      });
      return;
    }

    if (getEffectiveAudioCtxState() !== "running") {
      try {
        const resumes = [];
        for (const ctx of externalAudioCtxs) {
          if (ctx && ctx.state === "suspended") resumes.push(ctx.resume().catch(() => {}));
        }
        if (audioCtx && audioCtx.state === "suspended") {
          resumes.push(audioCtx.resume().catch(() => {}));
        }
        if (resumes.length > 0) {
          await Promise.race([
            Promise.all(resumes),
            new Promise((resolve) => setTimeout(resolve, 180)),
          ]);
        }
      } catch (_) {}
    }

    if (getEffectiveAudioCtxState() !== "running") {
      sendEvent("live_clip_error", {
        request_id: reqId,
        code: "audio_locked",
        message: "⚠️ قفل صدای مرورگر بسته است؛ یک‌بار دکمه «🔓 باز کردن قفل صدا» را در صفحه کلاس بزنید.",
      });
      return;
    }

    liveCapture = {
      requestId: reqId,
      durationSec: dur,
      targetSamples: dur * TARGET_SR,
      chunks: [],
      sampleCount: 0,
      peakRms: 0,
      startedAt: Date.now(),
      timerId: null,
    };

    liveCapture.timerId = setTimeout(() => {
      finishLiveClipCapture(true);
    }, dur * 1000 + 2000);

    showToast(`🔴 در حال ضبط زنده (${dur} ثانیه)...`);
    updatePill();
  }

  function flushSpeechChunk(keepOverlap) {
    if (speechSampleCount < MIN_CHUNK_SAMPLES) {
      resetSpeechGate();
      return;
    }

    const merged = concatInt16(speechChunks, speechSampleCount);
    const durationSec = Number((merged.length / TARGET_SR).toFixed(2));

    if (serverStats.audioArmed && wsConnected) {
      const wavB64 = encodeWavBase64(merged, TARGET_SR);
      sendEvent("audio_chunk", {
        mime_type: "audio/wav",
        sample_rate: TARGET_SR,
        duration_sec: durationSec,
        rms: currentRms,
        data_b64: wavB64,
      });
    }

    if (keepOverlap && merged.length > OVERLAP_SAMPLES) {
      const tail = merged.slice(merged.length - OVERLAP_SAMPLES);
      speechChunks = [tail];
      speechSampleCount = tail.length;
      speechActive = true;
      silenceStartMs = 0;
    } else {
      resetSpeechGate();
    }
  }

  function computeRms(float32Samples) {
    let sumSq = 0;
    for (let i = 0; i < float32Samples.length; i += 1) {
      const v = float32Samples[i];
      sumSq += v * v;
    }
    return Math.sqrt(sumSq / float32Samples.length);
  }

  function routeAudioFrame(sourceId, float32Samples, inputRate) {
    if (!float32Samples || !float32Samples.length) return;
    const rms = computeRms(float32Samples);
    const now = Date.now();
    sourceLastRms.set(sourceId, { rms, ts: now });

    const currentInfo = activeAudioSourceId ? sourceLastRms.get(activeAudioSourceId) : null;
    const currentStale = !currentInfo || now - currentInfo.ts > 600;
    const currentSilent = !currentInfo || currentInfo.rms < 0.001;

    if (
      !activeAudioSourceId ||
      activeAudioSourceId === sourceId ||
      currentStale ||
      (rms >= RMS_SPEECH_THRESHOLD && (currentSilent || rms > currentInfo.rms * 1.5))
    ) {
      if (activeAudioSourceId !== sourceId) {
        if (speechActive && speechSampleCount >= MIN_CHUNK_SAMPLES) {
          flushSpeechChunk(false);
        } else {
          resetSpeechGate();
        }
        preRollBuffer = new Int16Array(0);
        activeAudioSourceId = sourceId;
      }
      ingestAudioFrame(float32Samples, inputRate, rms);
    }
  }

  function ingestAudioFrame(float32Samples, inputRate, precomputedRms) {
    if (!float32Samples || !float32Samples.length) return;

    const rms = typeof precomputedRms === "number" ? precomputedRms : computeRms(float32Samples);
    currentRms = Number(rms.toFixed(4));

    let cachedPcm16 = null;

    // On-demand live capture: runs even while DISARMED and bypasses RMS silence gate
    if (liveCapture) {
      cachedPcm16 = downsampleTo16kInt16(float32Samples, inputRate);
      if (cachedPcm16.length > 0) {
        if (rms > liveCapture.peakRms) liveCapture.peakRms = rms;
        const remaining = liveCapture.targetSamples - liveCapture.sampleCount;
        const piece = cachedPcm16.length > remaining ? cachedPcm16.subarray(0, remaining) : cachedPcm16;
        liveCapture.chunks.push(piece);
        liveCapture.sampleCount += piece.length;
        if (liveCapture.sampleCount >= liveCapture.targetSamples) {
          finishLiveClipCapture(false);
        }
      }
    }

    // Strategy C hard gate: zero encoding and zero WS traffic while disarmed
    if (!serverStats.audioArmed) {
      if (speechActive || speechSampleCount > 0) resetSpeechGate();
      return;
    }

    const pcm16 = cachedPcm16 || downsampleTo16kInt16(float32Samples, inputRate);
    if (!pcm16.length) return;

    const now = Date.now();
    if (rms >= RMS_SPEECH_THRESHOLD) {
      if (!speechActive) {
        speechActive = true;
        silenceStartMs = 0;
        if (preRollBuffer.length > 0) {
          speechChunks.push(preRollBuffer);
          speechSampleCount += preRollBuffer.length;
          preRollBuffer = new Int16Array(0);
        }
      } else {
        silenceStartMs = 0;
      }
      speechChunks.push(pcm16);
      speechSampleCount += pcm16.length;
    } else if (speechActive) {
      speechChunks.push(pcm16);
      speechSampleCount += pcm16.length;
      if (silenceStartMs === 0) {
        silenceStartMs = now;
      } else if (now - silenceStartMs >= SILENCE_HANGOVER_MS) {
        flushSpeechChunk(false);
        return;
      }
    } else {
      const combined = concatInt16([preRollBuffer, pcm16], preRollBuffer.length + pcm16.length);
      preRollBuffer =
        combined.length > PREROLL_SAMPLES ? combined.slice(combined.length - PREROLL_SAMPLES) : combined;
    }

    if (speechActive && speechSampleCount >= MAX_CHUNK_SAMPLES) {
      flushSpeechChunk(true);
    }
  }

  async function attachTapProcessor(ctx, mixNode, sourceId, holderObj) {
    const connectFn = origAudioConnect || AudioNode.prototype.connect;
    const silentSink = ctx.createGain();
    silentSink.__acOwnNode = true;
    silentSink.gain.value = 0.0;
    connectFn.call(silentSink, ctx.destination);
    if (holderObj) holderObj.silentSink = silentSink;

    if (ctx.audioWorklet) {
      try {
        const workletSrc = `
          class AcRmsTapProcessor extends AudioWorkletProcessor {
            constructor() {
              super();
              this._buf = new Float32Array(2048);
              this._pos = 0;
            }
            process(inputs) {
              const ch = inputs[0] && inputs[0][0];
              if (!ch) return true;
              for (let i = 0; i < ch.length; i++) {
                this._buf[this._pos++] = ch[i];
                if (this._pos >= this._buf.length) {
                  this.port.postMessage(this._buf.slice(0));
                  this._pos = 0;
                }
              }
              return true;
            }
          }
          try { registerProcessor("ac-rms-tap", AcRmsTapProcessor); } catch (_) {}
        `;
        const blobUrl = URL.createObjectURL(new Blob([workletSrc], { type: "application/javascript" }));
        await ctx.audioWorklet.addModule(blobUrl);
        URL.revokeObjectURL(blobUrl);

        if (ctx.state === "closed") return null;

        const workletNode = new AudioWorkletNode(ctx, "ac-rms-tap", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          channelCount: 1,
          channelCountMode: "explicit",
        });
        workletNode.__acOwnNode = true;
        workletNode.port.onmessage = (ev) => {
          if (ev.data && ev.data.length) {
            routeAudioFrame(sourceId, ev.data, ctx.sampleRate);
          }
        };
        connectFn.call(mixNode, workletNode);
        connectFn.call(workletNode, silentSink);
        if (holderObj) holderObj.processorNode = workletNode;
        console.info(`[AC-Monitor] AudioWorklet tap active on ${sourceId} (${ctx.sampleRate}Hz)`);
        return workletNode;
      } catch (err) {
        console.info(`[AC-Monitor] AudioWorklet unavailable on ${sourceId}, using ScriptProcessor fallback:`, err.message);
      }
    }

    if (ctx.state !== "closed" && typeof ctx.createScriptProcessor === "function") {
      const sp = ctx.createScriptProcessor(4096, 1, 1);
      sp.__acOwnNode = true;
      sp.onaudioprocess = (ev) => {
        const ch = ev.inputBuffer.getChannelData(0);
        routeAudioFrame(sourceId, ch, ctx.sampleRate);
      };
      connectFn.call(mixNode, sp);
      connectFn.call(sp, silentSink);
      if (holderObj) holderObj.processorNode = sp;
      console.info(`[AC-Monitor] ScriptProcessor tap active on ${sourceId} (${ctx.sampleRate}Hz)`);
      return sp;
    }
    return null;
  }

  function getOrCreateWebAudioTap(ctx) {
    let tap = webAudioTaps.get(ctx);
    if (tap) return tap;

    const id = `webaudio-${webAudioTaps.size + 1}`;
    const mixNode = ctx.createGain();
    mixNode.__acOwnNode = true;
    mixNode.gain.value = 1.0;
    mixNode.channelCount = 1;
    mixNode.channelCountMode = "explicit";

    tap = {
      id,
      ctx,
      mixNode,
      processorNode: null,
      silentSink: null,
      tappedNodes: new WeakSet(),
    };
    webAudioTaps.set(ctx, tap);
    externalAudioCtxs.add(ctx);

    try {
      ctx.addEventListener("statechange", () => updatePill());
    } catch (_) {}

    attachTapProcessor(ctx, mixNode, id, tap).catch((err) => {
      console.warn(`[AC-Monitor] Failed to attach WebAudio tap on ${id}:`, err);
    });

    return tap;
  }

  function tapWebAudioNode(ctx, node, outputIndex) {
    const tap = getOrCreateWebAudioTap(ctx);
    const connectFn = origAudioConnect || node.connect;
    if (typeof outputIndex === "number") {
      connectFn.call(node, tap.mixNode, outputIndex);
    } else {
      connectFn.call(node, tap.mixNode);
    }

    if (!tap.tappedNodes.has(node)) {
      tap.tappedNodes.add(node);
      webAudioTapCount += 1;
      console.info(`[AC-Monitor] Tapped WebAudio output node #${webAudioTapCount} on ${tap.id}`);
      updatePill();
    }
  }

  function installWebAudioHook() {
    const AudioNodeCtor = window.AudioNode;
    if (!AudioNodeCtor || !AudioNodeCtor.prototype || !AudioNodeCtor.prototype.connect) return;
    if (AudioNodeCtor.prototype.connect.__acP3Hooked) return;

    origAudioConnect = AudioNodeCtor.prototype.connect;

    function wrappedConnect(dest, outputIndex) {
      const result = origAudioConnect.apply(this, arguments);
      try {
        const ctx = this && this.context;
        const isOffline =
          typeof window.OfflineAudioContext !== "undefined" &&
          ctx instanceof window.OfflineAudioContext;

        if (
          ctx &&
          !isOffline &&
          !ctx.__acOwnCtx &&
          !this.__acOwnNode &&
          dest &&
          dest === ctx.destination
        ) {
          tapWebAudioNode(ctx, this, outputIndex);
        }
      } catch (err) {
        console.warn("[AC-Monitor] WebAudio connect hook warning:", err);
      }
      return result;
    }

    wrappedConnect.__acP3Hooked = true;
    try {
      AudioNodeCtor.prototype.connect = wrappedConnect;
    } catch (_) {}
  }

  async function initAudioPipeline(startProcessor = true) {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;

    if (!audioCtx) {
      audioCtx = new AudioCtx();
      audioCtx.__acOwnCtx = true;
      audioCtx.onstatechange = () => updatePill();
    }
    if (!audioMixNode) {
      audioMixNode = audioCtx.createGain();
      audioMixNode.__acOwnNode = true;
      audioMixNode.gain.value = 1.0;
      audioMixNode.channelCount = 1;
      audioMixNode.channelCountMode = "explicit";
    }

    if (startProcessor && !audioProcessorReady) {
      audioProcessorReady = true;
      const holder = { processorNode: null, silentSink: null };
      const proc = await attachTapProcessor(audioCtx, audioMixNode, "webrtc", holder);
      ownProcessorNode = proc;
      if (!proc) audioProcessorReady = false;
    }
    return audioCtx;
  }

  function attachAudioTrack(track) {
    if (!track || track.kind !== "audio" || hookedTrackIds.has(track.id)) return;
    hookedTrackIds.add(track.id);

    initAudioPipeline(true)
      .then((ctx) => {
        if (!ctx || !audioMixNode) return;
        const stream = new MediaStream([track]);
        const src = ctx.createMediaStreamSource(stream);
        src.__acOwnNode = true;
        const connectFn = origAudioConnect || src.connect;
        connectFn.call(src, audioMixNode);
        updatePill();
      })
      .catch((err) => console.warn("[AC-Monitor] Failed to attach audio track:", err));
  }

  function scanPeerReceivers(pc) {
    try {
      if (typeof pc.getReceivers !== "function") return;
      for (const r of pc.getReceivers()) {
        if (r && r.track && r.track.kind === "audio") attachAudioTrack(r.track);
      }
    } catch (_) {}
  }

  function registerPeerConnection(pc) {
    if (!pc || trackedPCs.has(pc)) return;
    trackedPCs.add(pc);
    try {
      pc.addEventListener("track", (ev) => {
        if (ev.track && ev.track.kind === "audio") attachAudioTrack(ev.track);
        if (ev.streams && ev.streams.length) {
          for (const s of ev.streams) {
            for (const t of s.getAudioTracks()) attachAudioTrack(t);
          }
        }
      });
    } catch (_) {}
  }

  function installWebRTCHook() {
    const patch = (prop) => {
      const Orig = window[prop];
      if (!Orig || Orig.__acP3Hooked) return;
      function WrappedPC(...args) {
        const pc = new Orig(...args);
        registerPeerConnection(pc);
        return pc;
      }
      WrappedPC.prototype = Orig.prototype;
      Object.setPrototypeOf(WrappedPC, Orig);
      WrappedPC.__acP3Hooked = true;
      try {
        window[prop] = WrappedPC;
      } catch (_) {}
    };
    patch("RTCPeerConnection");
    patch("webkitRTCPeerConnection");
  }

  function scanMediaElements() {
    try {
      const mediaEls = document.querySelectorAll("audio, video");
      for (const el of mediaEls) {
        if (el.srcObject && typeof el.srcObject.getAudioTracks === "function") {
          for (const t of el.srcObject.getAudioTracks()) attachAudioTrack(t);
        } else if (!el.__acCaptureHooked) {
          const cap = el.captureStream || el.mozCaptureStream;
          if (typeof cap === "function") {
            try {
              const s = cap.call(el);
              if (s && typeof s.getAudioTracks === "function") {
                const tracks = s.getAudioTracks();
                if (tracks.length > 0) {
                  el.__acCaptureHooked = true;
                  for (const t of tracks) attachAudioTrack(t);
                }
              }
            } catch (_) {}
          }
        }
      }
    } catch (_) {}
  }

  // Install WebAudio + WebRTC hooks immediately at document-start
  installWebAudioHook();
  installWebRTCHook();

  // ---------------------------------------------------------------------------
  // 1. WebSocket Transport
  // ---------------------------------------------------------------------------
  function sendEvent(type, payload = {}) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify({ type, ts: Date.now() / 1000, payload }));
      return true;
    } catch (_) {
      return false;
    }
  }

  function connectWebSocket() {
    try {
      ws = new WebSocket(WS_URL);
    } catch (_) {
      scheduleReconnect();
      return;
    }

    ws.addEventListener("open", () => {
      wsConnected = true;
      reconnectDelayMs = 2000;
      const roomTitle = document.title || location.hostname;
      sendEvent("session_hello", {
        room_title: roomTitle,
        url: `${location.origin}${location.pathname}`,
        user_agent: navigator.userAgent.slice(0, 120),
      });
      scanRoster(true);
      updatePill();
    });

    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "server_status") {
          const wasArmed = serverStats.audioArmed;
          serverStats.state = msg.state || "IDLE";
          serverStats.hostsCount = Number(msg.hosts_count || 0);
          serverStats.alertsSent = Number(msg.alerts_sent || 0);
          serverStats.audioArmed = Boolean(msg.audio_armed);
          serverStats.audioRemainingSec = Number(msg.audio_remaining_sec || 0);
          serverStats.audioChunksAnalyzed = Number(msg.audio_chunks_analyzed || 0);
          serverStats.geminiTotalTokens = Number(msg.gemini_total_tokens || 0);

          if (!serverStats.audioArmed && wasArmed) {
            resetSpeechGate();
          } else if (serverStats.audioArmed && !wasArmed) {
            for (const ctx of externalAudioCtxs) {
              if (ctx && ctx.state === "suspended") ctx.resume().catch(() => {});
            }
            if (audioCtx && audioCtx.state === "suspended") {
              audioCtx.resume().catch(() => {});
            }
          }
          updatePill();
        } else if (msg.type === "capture_live_clip") {
          startLiveClipCapture(msg.request_id, msg.duration_sec);
        } else if (msg.type === "dom_dump_saved") {
          showToast(`ذخیره شد: ${msg.path}`);
        }
      } catch (_) {}
    });

    ws.addEventListener("close", () => {
      wsConnected = false;
      serverStats.audioArmed = false;
      resetSpeechGate();
      cancelLiveCaptureSilent();
      updatePill();
      scheduleReconnect();
    });

    ws.addEventListener("error", () => {
      wsConnected = false;
      updatePill();
    });
  }

  function scheduleReconnect() {
    setTimeout(() => {
      reconnectDelayMs = Math.min(reconnectDelayMs * 1.5, 10000);
      connectWebSocket();
    }, reconnectDelayMs);
  }

  function inHydrationGrace() {
    return Date.now() - bootTime < HYDRATION_GRACE_MS;
  }

  // ---------------------------------------------------------------------------
  // 2. Attendee Roster & Host Auto-Discovery
  // ---------------------------------------------------------------------------
  function scanRoster(forceSend = false) {
    const grid = document.getElementById("attendeeVirtualGrid") || document.getElementById("attendeePodContainerDiv");
    if (!grid) return;

    const rawRows = Array.from(grid.querySelectorAll('[role="row"], [role="application"]'));
    rawRows.sort((a, b) => (parseFloat(a.style.top) || 0) - (parseFloat(b.style.top) || 0));

    const hosts = [];
    const presenters = [];
    let currentSection = "unknown";
    let raisedHands = 0;

    for (const row of rawRows) {
      const role = row.getAttribute("role");

      if (role === "row") {
        const headerText = (row.textContent || "").replace(/\s+/g, " ").trim();
        if (/^hosts?\s*\(\d+\)/i.test(headerText) || /^میزبان/.test(headerText)) {
          currentSection = "hosts";
        } else if (/^presenters?\s*\(\d+\)/i.test(headerText) || /^ارائه‌?دهنده/.test(headerText)) {
          currentSection = "presenters";
        } else if (/^participants?\s*\(\d+\)/i.test(headerText) || /^شرکت‌?کننده/.test(headerText)) {
          currentSection = "participants";
        }
        continue;
      }

      const hasHand = row.querySelector(
        '[aria-label*="raise" i], [title*="raise" i], [class*="raiseHand" i], [class*="hand" i]'
      );
      if (hasHand) raisedHands += 1;

      const nameEl = row.querySelector(SEL_ATTENDEE_NAME);
      const name = ((nameEl ? nameEl.textContent : row.textContent) || "").replace(/\s+/g, " ").trim();
      if (name.length >= 2 && name.length <= 64) {
        if (currentSection === "hosts" && !hosts.includes(name)) {
          hosts.push(name);
        } else if (currentSection === "presenters" && !presenters.includes(name)) {
          presenters.push(name);
        }
      }
    }

    const sig = `${hosts.join("|")}::${presenters.join("|")}`;
    if (forceSend || (sig !== lastRosterSig && (hosts.length > 0 || presenters.length > 0))) {
      lastRosterSig = sig;
      sendEvent("roster_snapshot", { hosts, presenters });
    }

    if (!inHydrationGrace() && raisedHands > prevRaisedHandCount) {
      const delta = raisedHands - prevRaisedHandCount;
      const now = Date.now();
      for (let i = 0; i < delta; i += 1) raisedHandHistory.push(now);
      while (raisedHandHistory.length && now - raisedHandHistory[0] > 10000) {
        raisedHandHistory.shift();
      }
      if (raisedHandHistory.length >= 2) {
        sendEvent("status_burst", {
          count: raisedHandHistory.length,
          status_type: "بالا بردن دست",
        });
        if (raisedHandHistory.length >= 4) raisedHandHistory.length = 0;
      }
    }
    prevRaisedHandCount = raisedHands;
  }

  // ---------------------------------------------------------------------------
  // 3. Chat Pod Message Extractor (with Bulk-Insert History Guard)
  // ---------------------------------------------------------------------------
  function pruneSeenChat() {
    if (seenChatKeys.size <= 600) return;
    const cutoff = Date.now() - 15 * 60 * 1000;
    for (const [k, ts] of seenChatKeys.entries()) {
      if (ts < cutoff) seenChatKeys.delete(k);
    }
  }

  function extractChatTupleFromRow(row) {
    if (!row || row.nodeType !== 1) return null;
    if (
      row.closest &&
      (row.closest(`#${PILL_ID}`) ||
        row.closest("#chatTabBar") ||
        row.closest("#chatTypingAreaContainer"))
    ) {
      return null;
    }

    const senderEl = row.querySelector(SEL_CHAT_SENDER);
    const bodyEl = row.querySelector(SEL_CHAT_BODY);
    if (senderEl && bodyEl) {
      const sender = (senderEl.textContent || "").replace(/[:\s]+$/g, "").trim();
      const text = (bodyEl.textContent || "").replace(/\s+/g, " ").trim();
      if (sender && text) return { sender, text };
    }

    const fullText = (row.textContent || "").replace(/\s+/g, " ").trim();
    if (!fullText || fullText.length > 350) return null;
    if (/^\d{1,2}:\d{2}(\s*(AM|PM))?$/i.test(fullText)) return null;

    const colonIdx = fullText.indexOf(":");
    if (colonIdx > 1 && colonIdx < 50) {
      const sender = fullText.slice(0, colonIdx).trim();
      const text = fullText.slice(colonIdx + 1).trim();
      if (sender && text && !/^https?$/i.test(sender)) return { sender, text };
    }
    return null;
  }

  function collectChatRowsFromNode(node, rowSet) {
    if (!node || node.nodeType !== 1) return;
    if (node.closest && (node.closest("#chatTabBar") || node.closest("#chatTypingAreaContainer"))) return;

    if (node.matches && node.matches(SEL_CHAT_ROW)) {
      rowSet.add(node);
      return;
    }
    const nested = node.querySelectorAll ? node.querySelectorAll(SEL_CHAT_ROW) : [];
    if (nested.length > 0) {
      for (const r of nested) rowSet.add(r);
      return;
    }
    const parentRow = node.closest ? node.closest(SEL_CHAT_ROW) : null;
    if (parentRow) rowSet.add(parentRow);
  }

  function handleChatMutationBatch(rowSet) {
    if (rowSet.size === 0) return;

    const freshTuples = [];
    const now = Date.now();
    for (const row of rowSet) {
      const tuple = extractChatTupleFromRow(row);
      if (!tuple) continue;
      const fp = `${tuple.sender.toLowerCase()}|${tuple.text.toLowerCase()}`;
      if (seenChatKeys.has(fp)) continue;
      seenChatKeys.set(fp, now);
      freshTuples.push(tuple);
    }
    pruneSeenChat();

    if (freshTuples.length === 0 || inHydrationGrace()) return;
    if (freshTuples.length >= BULK_HISTORY_BATCH_LIMIT) {
      console.info(`[AC-Monitor] Seeded ${freshTuples.length} bulk-loaded chat rows (skipped as history).`);
      return;
    }

    for (const tuple of freshTuples) {
      sendEvent("chat_message", {
        sender: tuple.sender,
        text: tuple.text,
        is_host: false,
      });
    }
  }

  function seedExistingChat() {
    const area = document.getElementById("chatContentArea") || document.getElementById("chatPod");
    if (!area) return;
    const rows = area.querySelectorAll(SEL_CHAT_ROW);
    const now = Date.now();
    for (const row of rows) {
      const tuple = extractChatTupleFromRow(row);
      if (tuple) seenChatKeys.set(`${tuple.sender.toLowerCase()}|${tuple.text.toLowerCase()}`, now);
    }
  }

  // ---------------------------------------------------------------------------
  // 4. Tier-0 Native UI Trap Watchers
  // ---------------------------------------------------------------------------
  function checkPrivateChatTabs() {
    const tabList = document.getElementById("ChatTabList") || document.getElementById("chatPod");
    if (!tabList) return;
    const tabs = tabList.querySelectorAll('[role="tab"]');

    for (const tab of tabs) {
      const id = tab.id || tab.getAttribute("aria-label") || (tab.textContent || "").trim();
      if (!id) continue;

      const aria = (tab.getAttribute("aria-label") || "").toLowerCase();
      const txt = (tab.textContent || "").toLowerCase();
      const isPublicEveryone = id === "chatIndex_0" || aria.includes("everyone") || txt.includes("everyone");

      if (isPublicEveryone) {
        seenTabIds.add(id);
        continue;
      }

      if (!seenTabIds.has(id)) {
        seenTabIds.add(id);
        if (!inHydrationGrace()) {
          sendEvent("private_chat_opened", {
            tab_id: id,
            tab_label: (tab.getAttribute("aria-label") || tab.textContent || id).trim().slice(0, 80),
          });
        }
      }
    }
  }

  function checkPollPods() {
    const polls = document.querySelectorAll(
      '[id*="poll" i], [class*="pollPod" i], [aria-label*="poll" i], [aria-label*="نظرسنجی"]'
    );
    for (const poll of polls) {
      if (poll.closest && poll.closest(`#${PILL_ID}`)) continue;
      const rect = poll.getBoundingClientRect();
      if (rect.width < 40 || rect.height < 40) continue;

      const sig = poll.id || (poll.textContent || "").trim().slice(0, 60);
      if (!sig || seenPollSigs.has(sig)) continue;
      seenPollSigs.add(sig);

      if (!inHydrationGrace()) {
        sendEvent("poll_opened", {
          question: (poll.textContent || "پنجره نظرسنجی باز شد").replace(/\s+/g, " ").trim().slice(0, 140),
        });
      }
    }
  }

  function checkMicPermission() {
    const micButtons = document.querySelectorAll(
      'button[aria-label*="microphone" i], button[title*="microphone" i], button[aria-label*="میکروفون"], [id*="micButton" i]'
    );
    let activeNow = false;
    let label = "";

    for (const btn of micButtons) {
      if (btn.closest && btn.closest(`#${PILL_ID}`)) continue;
      const style = window.getComputedStyle(btn);
      const visible = style.display !== "none" && style.visibility !== "hidden" && !btn.disabled;
      if (visible) {
        activeNow = true;
        label = btn.getAttribute("aria-label") || btn.getAttribute("title") || btn.id || "کنترل میکروفون";
        break;
      }
    }

    if (activeNow && !lastMicActive && !inHydrationGrace()) {
      sendEvent("mic_granted", { detail: label });
    }
    lastMicActive = activeNow;
  }

  function checkBreakoutBanner() {
    const banner = document.querySelector(
      '[class*="breakout" i], [id*="breakout" i], [aria-label*="breakout" i]'
    );
    if (!banner || (banner.closest && banner.closest(`#${PILL_ID}`))) return;
    const text = (banner.textContent || "").replace(/\s+/g, " ").trim();
    if (!text || text === lastBreakoutSig) return;
    lastBreakoutSig = text;
    if (!inHydrationGrace()) sendEvent("breakout_changed", { room: text.slice(0, 100) });
  }

  function startObservers() {
    seedExistingChat();
    checkPrivateChatTabs();
    checkPollPods();
    checkMicPermission();

    const observer = new MutationObserver((mutations) => {
      const batchChatRows = new Set();
      let checkTabs = false;
      let checkPolls = false;

      for (const m of mutations) {
        const targetEl = m.target && m.target.nodeType === 1 ? m.target : null;
        if (targetEl && targetEl.closest && targetEl.closest(`#${PILL_ID}`)) continue;

        for (const node of m.addedNodes) {
          if (!node || node.nodeType !== 1) continue;
          if (node.closest && node.closest(`#${PILL_ID}`)) continue;

          if (node.closest && node.closest("#chatPod")) {
            collectChatRowsFromNode(node, batchChatRows);
            if (node.closest("#chatTabBar")) checkTabs = true;
          } else {
            checkPolls = true;
          }
        }
      }

      if (batchChatRows.size > 0) handleChatMutationBatch(batchChatRows);
      if (checkTabs) checkPrivateChatTabs();
      if (checkPolls) {
        checkPollPods();
        checkMicPermission();
        checkBreakoutBanner();
      }
    });

    observer.observe(document.body, { childList: true, subtree: true });
  }

  function buildDomDump() {
    const snip = (el, maxLen = 6000) => (el ? el.outerHTML.slice(0, maxLen) : null);
    const chatPod = document.getElementById("chatPod");
    const attendeePod = document.getElementById("attendeePodContainerDiv");
    const pollPod = document.querySelector('[id*="poll" i], [class*="pollPod" i]');
    const toolbar = document.querySelector('[role="toolbar"], header, [class*="topBar" i], [class*="menuBar" i]');

    return {
      capturedAt: new Date().toISOString(),
      url: `${location.origin}${location.pathname}`,
      audio: {
        pcCount: trackedPCs.size,
        webrtcTrackCount: hookedTrackIds.size,
        webAudioCtxCount: externalAudioCtxs.size,
        webAudioNodeCount: webAudioTapCount,
        totalTrackCount: getTotalTrackCount(),
        activeAudioSourceId,
        audioCtxState: getEffectiveAudioCtxState(),
        currentRms,
        armed: serverStats.audioArmed,
        liveCaptureActive: Boolean(liveCapture),
      },
      chatPodHtml: snip(chatPod, 8000),
      attendeePodHtml: snip(attendeePod, 4000),
      pollPodHtml: snip(pollPod, 4000),
      toolbarHtml: snip(toolbar, 4000),
    };
  }

  // ---------------------------------------------------------------------------
  // 5. Draggable Collapsible Floating Status Pill (Mouse + Touch + Viewport Clamp)
  // ---------------------------------------------------------------------------
  function loadSavedPillPosition() {
    try {
      const raw = localStorage.getItem(PILL_POS_STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (
        parsed &&
        typeof parsed.left === "number" &&
        typeof parsed.top === "number" &&
        Number.isFinite(parsed.left) &&
        Number.isFinite(parsed.top)
      ) {
        return { left: parsed.left, top: parsed.top };
      }
    } catch (_) {}
    return null;
  }

  function savePillPosition(left, top) {
    try {
      localStorage.setItem(
        PILL_POS_STORAGE_KEY,
        JSON.stringify({ left: Math.round(left), top: Math.round(top) })
      );
    } catch (_) {}
  }

  function clearSavedPillPosition() {
    try {
      localStorage.removeItem(PILL_POS_STORAGE_KEY);
    } catch (_) {}
  }

  function clampCoords(left, top, width, height) {
    const vw = window.visualViewport ? window.visualViewport.width : window.innerWidth;
    const vh = window.visualViewport ? window.visualViewport.height : window.innerHeight;
    const maxLeft = Math.max(PILL_MARGIN_PX, vw - width - PILL_MARGIN_PX);
    const maxTop = Math.max(PILL_MARGIN_PX, vh - height - PILL_MARGIN_PX);
    return {
      left: Math.min(Math.max(PILL_MARGIN_PX, left), maxLeft),
      top: Math.min(Math.max(PILL_MARGIN_PX, top), maxTop),
    };
  }

  function applyPillPosition(root, left, top, persist = false) {
    const rect = root.getBoundingClientRect();
    const clamped = clampCoords(left, top, rect.width || 240, rect.height || 40);
    root.style.left = `${clamped.left}px`;
    root.style.top = `${clamped.top}px`;
    root.style.right = "auto";
    pillHasCustomPos = true;
    if (persist) savePillPosition(clamped.left, clamped.top);
    return clamped;
  }

  function clampPillToViewport(persist = false) {
    if (!pillEls || !pillEls.root || !pillHasCustomPos || pillIsDragging) return;
    const root = pillEls.root;
    const rect = root.getBoundingClientRect();
    const currentLeft = parseFloat(root.style.left);
    const currentTop = parseFloat(root.style.top);
    const baseLeft = Number.isFinite(currentLeft) ? currentLeft : rect.left;
    const baseTop = Number.isFinite(currentTop) ? currentTop : rect.top;
    applyPillPosition(root, baseLeft, baseTop, persist);
  }

  function enablePillDragging(root, handle) {
    let activePointerId = null;
    let startX = 0;
    let startY = 0;
    let originLeft = 0;
    let originTop = 0;
    let moved = false;

    handle.style.cursor = "grab";
    handle.style.touchAction = "none";
    handle.style.userSelect = "none";
    handle.style.webkitUserSelect = "none";

    // Prevent accidental button clicks immediately after a drag ends
    root.addEventListener(
      "click",
      (ev) => {
        if (Date.now() < pillSuppressClickUntil) {
          ev.preventDefault();
          ev.stopPropagation();
        }
      },
      true
    );

    handle.addEventListener("pointerdown", (ev) => {
      if (ev.target && ev.target.closest && ev.target.closest("button")) return;
      if (ev.pointerType === "mouse" && ev.button !== 0) return;

      const rect = root.getBoundingClientRect();
      activePointerId = ev.pointerId;
      startX = ev.clientX;
      startY = ev.clientY;
      originLeft = rect.left;
      originTop = rect.top;
      moved = false;

      try {
        handle.setPointerCapture(ev.pointerId);
      } catch (_) {}
    });

    handle.addEventListener("pointermove", (ev) => {
      if (activePointerId === null || ev.pointerId !== activePointerId) return;

      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      if (!moved && Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;

      moved = true;
      pillIsDragging = true;
      handle.style.cursor = "grabbing";
      applyPillPosition(root, originLeft + dx, originTop + dy, false);
    });

    const finishDrag = (ev) => {
      if (activePointerId === null || ev.pointerId !== activePointerId) return;
      try {
        if (handle.hasPointerCapture && handle.hasPointerCapture(ev.pointerId)) {
          handle.releasePointerCapture(ev.pointerId);
        }
      } catch (_) {}

      activePointerId = null;
      handle.style.cursor = "grab";

      if (moved) {
        pillSuppressClickUntil = Date.now() + 300;
        const rect = root.getBoundingClientRect();
        applyPillPosition(root, rect.left, rect.top, true);
      }
      pillIsDragging = false;
    };

    handle.addEventListener("pointerup", finishDrag);
    handle.addEventListener("pointercancel", finishDrag);

    // Double-click on header resets pill to default top-right position
    handle.addEventListener("dblclick", (ev) => {
      if (ev.target && ev.target.closest && ev.target.closest("button")) return;
      clearSavedPillPosition();
      pillHasCustomPos = false;
      root.style.left = "auto";
      root.style.right = `${PILL_MARGIN_PX}px`;
      root.style.top = `${PILL_MARGIN_PX}px`;
      showToast("موقعیت پنل به گوشه بالا-راست برگشت");
    });

    const onViewportChange = () => clampPillToViewport(true);
    window.addEventListener("resize", onViewportChange);
    window.addEventListener("orientationchange", () => setTimeout(onViewportChange, 150));
    if (window.visualViewport) {
      window.visualViewport.addEventListener("resize", onViewportChange);
    }
  }

  function showToast(text) {
    if (!pillEls) return;
    pillEls.toast.textContent = text;
    setTimeout(() => {
      if (pillEls && pillEls.toast.textContent === text) pillEls.toast.textContent = "";
    }, 3500);
  }

  function updatePill() {
    if (!pillEls) return;
    const connBadge = wsConnected ? "🟢 متصل" : "🔴 قطع";
    const stateFa = STATE_LABELS_FA[serverStats.state] || serverStats.state;
    const armTag = serverStats.audioArmed
      ? `🎙️ صدا فعال (${Math.max(1, Math.ceil(serverStats.audioRemainingSec / 60))} دقیقه)`
      : "🔇 صدا خاموش";
    const rawCtxState = getEffectiveAudioCtxState();
    const ctxFa = AUDIO_CTX_LABELS_FA[rawCtxState] || rawCtxState;

    const recPrefix = liveCapture ? "🔴 ضبط | " : "";
    pillEls.statusLine.textContent =
      `${recPrefix}${connBadge} | ${stateFa} | میزبان: ${serverStats.hostsCount} | هشدار: ${serverStats.alertsSent}`;

    if (liveCapture) {
      const elapsed = Math.min(
        liveCapture.durationSec,
        Math.max(1, Math.ceil((Date.now() - liveCapture.startedAt) / 1000))
      );
      pillEls.audioLine.style.color = "#f85149";
      pillEls.audioLine.textContent =
        `🔴 ضبط زنده (${elapsed}/${liveCapture.durationSec} ثانیه) | ترک: ${getTotalTrackCount()} | \u200ERMS: ${currentRms.toFixed(3)}\u200E`;
    } else {
      pillEls.audioLine.style.color = "#8b949e";
      pillEls.audioLine.textContent =
        `${armTag} | ترک: ${getTotalTrackCount()} | \u200ERMS: ${currentRms.toFixed(3)}\u200E (${ctxFa}) | توکن: ${serverStats.geminiTotalTokens}`;
    }

    if (pillHasCustomPos && !pillIsDragging) {
      clampPillToViewport(false);
    }
  }

  function renderPill() {
    if (!document.body || document.getElementById(PILL_ID)) return;

    const root = document.createElement("div");
    root.id = PILL_ID;
    root.setAttribute("dir", "rtl");
    Object.assign(root.style, {
      position: "fixed",
      top: `${PILL_MARGIN_PX}px`,
      right: `${PILL_MARGIN_PX}px`,
      zIndex: "2147483646",
      maxWidth: "calc(100vw - 16px)",
      boxSizing: "border-box",
      background: "rgba(18, 22, 30, 0.93)",
      color: "#e6edf3",
      border: "1px solid #30363d",
      borderRadius: "8px",
      padding: "6px 9px",
      fontFamily: "Tahoma, Vazirmatn, system-ui, -apple-system, sans-serif",
      fontSize: "11px",
      lineHeight: "1.45",
      textAlign: "right",
      boxShadow: "0 4px 12px rgba(0,0,0,0.45)",
    });

    const topRow = document.createElement("div");
    topRow.title = "برای جابه‌جایی پنل، این نوار را بکشید (دوبار کلیک برای بازگشت به جای اولیه)";
    Object.assign(topRow.style, {
      display: "flex",
      alignItems: "center",
      gap: "7px",
      justifyContent: "space-between",
    });

    const handleWrap = document.createElement("div");
    Object.assign(handleWrap.style, {
      display: "flex",
      alignItems: "center",
      gap: "6px",
      minWidth: "0",
      flex: "1",
    });

    const dragGrip = document.createElement("span");
    dragGrip.textContent = "⠿";
    dragGrip.setAttribute("aria-label", "دستگیره جابه‌جایی");
    Object.assign(dragGrip.style, {
      color: "#8b949e",
      fontSize: "13px",
      lineHeight: "1",
      flexShrink: "0",
    });

    const statusLine = document.createElement("span");
    statusLine.style.fontWeight = "600";
    statusLine.style.overflow = "hidden";
    statusLine.style.textOverflow = "ellipsis";
    statusLine.style.whiteSpace = "nowrap";

    handleWrap.appendChild(dragGrip);
    handleWrap.appendChild(statusLine);

    const minBtn = document.createElement("button");
    minBtn.type = "button";
    minBtn.textContent = "−";
    minBtn.title = "جمع کردن پنل";
    Object.assign(minBtn.style, {
      background: "#21262d",
      color: "#e6edf3",
      border: "1px solid #30363d",
      borderRadius: "4px",
      cursor: "pointer",
      padding: "0 6px",
      fontSize: "12px",
      lineHeight: "1.3",
      flexShrink: "0",
    });

    topRow.appendChild(handleWrap);
    topRow.appendChild(minBtn);

    const body = document.createElement("div");
    body.style.marginTop = "4px";

    const audioLine = document.createElement("div");
    audioLine.style.color = "#8b949e";
    audioLine.style.fontSize = "10px";
    audioLine.style.marginBottom = "5px";
    audioLine.title = "وضعیت پایش صدا، تعداد کانال صوتی وصل‌شده، بلندی لحظه‌ای صدا (RMS) و مصرف توکن Gemini";

    const btnRow = document.createElement("div");
    Object.assign(btnRow.style, { display: "flex", gap: "5px", flexWrap: "wrap" });

    const makeBtn = (label, tooltip, onClick) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.title = tooltip;
      Object.assign(b.style, {
        background: "#21262d",
        color: "#e6edf3",
        border: "1px solid #30363d",
        borderRadius: "5px",
        padding: "3px 7px",
        cursor: "pointer",
        fontSize: "10px",
        fontFamily: "inherit",
      });
      b.addEventListener("click", onClick);
      return b;
    };

    const unlockBtn = makeBtn(
      "🔓 باز کردن قفل صدا",
      "باز کردن قفل صوتی مرورگر برای شنیدن صدای کلاس (بدون مصرف توکن Gemini)",
      async () => {
        try {
          for (const ctx of externalAudioCtxs) {
            if (ctx && ctx.state === "suspended") {
              await ctx.resume().catch(() => {});
            }
          }
          if (audioCtx && audioCtx.state === "suspended") {
            await audioCtx.resume().catch(() => {});
          } else if (externalAudioCtxs.size === 0 && !audioCtx) {
            const ctx = await initAudioPipeline(false);
            if (ctx && ctx.state === "suspended") {
              await ctx.resume().catch(() => {});
            }
          }
          for (const pc of trackedPCs) scanPeerReceivers(pc);
          scanMediaElements();
          const st = getEffectiveAudioCtxState();
          const stFa = AUDIO_CTX_LABELS_FA[st] || st;
          showToast(`قفل صدا: ${stFa} | ترک‌های متصل: ${getTotalTrackCount()}`);
          updatePill();
        } catch (_) {
          showToast("خطا در باز کردن قفل صدا");
        }
      }
    );

    const rescanBtn = makeBtn(
      "🔄 بروزرسانی",
      "اسکن مجدد لیست استاد/میزبان‌ها، نظرسنجی و ترک‌های صوتی",
      () => {
        scanRoster(true);
        checkPrivateChatTabs();
        checkPollPods();
        checkMicPermission();
        for (const pc of trackedPCs) scanPeerReceivers(pc);
        scanMediaElements();
        showToast("لیست میزبان‌ها و صدا بروزرسانی شد");
      }
    );

    const dumpBtn = makeBtn(
      "📋 کپی ساختار صفحه",
      "ذخیره ساختار HTML صفحه در پوشه sessions و کپی در کلیپ‌بورد (فقط برای عیب‌یابی)",
      () => {
        const dump = buildDomDump();
        const jsonStr = JSON.stringify(dump, null, 2);
        console.log("=== AC PHASE 3 DOM DUMP ===\n" + jsonStr + "\n=== END DOM DUMP ===");
        const sent = sendEvent("dom_dump", dump);
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(jsonStr).catch(() => {});
        }
        showToast(sent ? "در پوشه sessions ذخیره و کپی شد!" : "در کلیپ‌بورد و کنسول کپی شد");
      }
    );

    btnRow.appendChild(unlockBtn);
    btnRow.appendChild(rescanBtn);
    btnRow.appendChild(dumpBtn);

    const toast = document.createElement("div");
    toast.style.color = "#3fb950";
    toast.style.marginTop = "3px";
    toast.style.minHeight = "12px";

    body.appendChild(audioLine);
    body.appendChild(btnRow);
    body.appendChild(toast);

    minBtn.addEventListener("click", () => {
      minimized = !minimized;
      body.style.display = minimized ? "none" : "block";
      minBtn.textContent = minimized ? "+" : "−";
      minBtn.title = minimized ? "باز کردن پنل" : "جمع کردن پنل";
      requestAnimationFrame(() => clampPillToViewport(false));
    });

    root.appendChild(topRow);
    root.appendChild(body);
    document.body.appendChild(root);

    pillEls = { root, statusLine, audioLine, toast };
    enablePillDragging(root, topRow);
    updatePill();

    // Restore saved position (clamped to current viewport)
    const savedPos = loadSavedPillPosition();
    if (savedPos) {
      requestAnimationFrame(() => {
        applyPillPosition(root, savedPos.left, savedPos.top, false);
      });
    }
  }

  // ---------------------------------------------------------------------------
  // 6. DOM Boot Lifecycle (Runs after DOMContentLoaded while audio hooks live)
  // ---------------------------------------------------------------------------
  function bootDomUi() {
    renderPill();
    startObservers();
    connectWebSocket();

    setInterval(() => {
      if (wsConnected) sendEvent("heartbeat", {});
    }, HEARTBEAT_INTERVAL_MS);

    setInterval(() => {
      scanRoster(false);
      checkPrivateChatTabs();
      checkPollPods();
      checkMicPermission();
      checkBreakoutBanner();
      for (const pc of trackedPCs) scanPeerReceivers(pc);
      scanMediaElements();
    }, ROSTER_SCAN_INTERVAL_MS);

    setInterval(() => {
      updatePill();
    }, 500);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootDomUi, { once: true });
  } else {
    bootDomUi();
  }
})();
