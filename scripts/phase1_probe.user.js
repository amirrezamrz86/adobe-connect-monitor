// ==UserScript==
// @name         Adobe Connect Phase 1 Diagnostic Probe (Read-Only)
// @namespace    adobe-connect-monitor-phase1
// @version      0.1.0
// @description  Read-only Phase 1 Go/No-Go probe: audits Adobe Connect HTML5 DOM/iframes and tests in-page WebRTC/Media audio RMS capture.
// @match        *://*.adobeconnect.com/*
// @match        *://*/*html-view*
// @match        *://*/*proto=true*
// @match        *://vc.*/*
// @match        *://class.*/*
// @match        *://lms.*/*
// Add your university Adobe Connect domain below (or in Tampermonkey -> Settings -> User Matches):
// @match        *://*.ac.ir/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  "use strict";

  const IS_TOP = window.self === window.top;
  const FRAME_ID = IS_TOP ? "top" : `iframe_${Math.random().toString(36).slice(2, 7)}`;
  const BADGE_ID = "ac-p1-probe-badge";
  const PERSIAN_RE = /[\u0600-\u06FF]/;
  const RMS_SPEECH_THRESHOLD = 0.015;

  const state = {
    frameId: FRAME_ID,
    isTop: IS_TOP,
    origin: location.origin,
    path: location.pathname,
    userAgent: navigator.userAgent,
    startedAt: new Date().toISOString(),
    // Spike 2: Audio / WebRTC state
    pcCount: 0,
    audioTracks: [],
    mediaElementsCount: 0,
    audioHookSource: "none",
    audioCtxState: "not_created",
    currentRms: 0,
    peakRms: 0,
    speechFrames: 0,
    totalRmsFrames: 0,
    // Spike 1: DOM & Iframe audit state
    domAudit: null,
    recentMutations: [],
    // Aggregated child iframe reports (top frame only)
    childFrames: {},
  };

  const trackedPCs = new Set();
  const hookedTrackIds = new Set();
  const analysers = [];
  let audioCtx = null;
  let badgeEls = null;
  let isMinimized = false;

  // ---------------------------------------------------------------------------
  // Utility Helpers (Privacy-safe URL & Selector formatting)
  // ---------------------------------------------------------------------------
  function sanitizeUrl(rawUrl) {
    try {
      const u = new URL(rawUrl, location.href);
      return `${u.origin}${u.pathname}`;
    } catch (_) {
      return String(rawUrl || "").slice(0, 80);
    }
  }

  function compactSelector(el) {
    if (!el || el.nodeType !== 1) return "";
    let s = el.tagName.toLowerCase();
    if (el.id && el.id.length <= 32) s += `#${el.id}`;
    if (typeof el.className === "string" && el.className.trim()) {
      const classes = el.className
        .trim()
        .split(/\s+/)
        .filter((c) => c.length <= 28)
        .slice(0, 2);
      if (classes.length) s += `.${classes.join(".")}`;
    }
    const role = el.getAttribute("role");
    if (role) s += `[role="${role}"]`;
    const aria = el.getAttribute("aria-label");
    if (aria) s += `[aria-label="${aria.slice(0, 24)}"]`;
    const testId = el.getAttribute("data-testid");
    if (testId) s += `[data-testid="${testId.slice(0, 24)}"]`;
    return s;
  }

  function selectorPath(el, depth = 3) {
    const parts = [];
    let cur = el;
    let steps = 0;
    while (cur && cur.nodeType === 1 && steps < depth) {
      parts.unshift(compactSelector(cur));
      cur = cur.parentElement;
      steps += 1;
    }
    return parts.join(" > ");
  }

  // ---------------------------------------------------------------------------
  // Spike 2: Read-Only WebRTC & MediaElement Audio RMS Tap
  // ---------------------------------------------------------------------------
  function ensureAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      state.audioCtxState = "unsupported";
      return null;
    }
    if (!audioCtx) {
      try {
        audioCtx = new AudioCtx();
        state.audioCtxState = audioCtx.state;
        audioCtx.onstatechange = () => {
          state.audioCtxState = audioCtx ? audioCtx.state : "closed";
          updateBadge();
        };
      } catch (err) {
        state.audioCtxState = `error:${err.message}`;
        return null;
      }
    }
    return audioCtx;
  }

  function attachAudioTrack(track, sourceLabel) {
    if (!track || track.kind !== "audio" || hookedTrackIds.has(track.id)) return;
    hookedTrackIds.add(track.id);

    state.audioTracks.push({
      id: track.id.slice(0, 12),
      source: sourceLabel,
      readyState: track.readyState,
      muted: track.muted,
      enabled: track.enabled,
    });
    if (state.audioHookSource === "none") {
      state.audioHookSource = sourceLabel;
    }

    const ctx = ensureAudioContext();
    if (!ctx) return;

    try {
      const stream = new MediaStream([track]);
      const source = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      // Strictly read-only: connect ONLY to analyser, NEVER to ctx.destination
      source.connect(analyser);
      analysers.push({
        track,
        analyser,
        buf: new Float32Array(analyser.fftSize),
      });
    } catch (err) {
      console.warn(`[AC-P1-Probe:${FRAME_ID}] Failed attaching audio track:`, err);
    }
  }

  function scanPeerConnectionReceivers(pc) {
    try {
      if (typeof pc.getReceivers !== "function") return;
      for (const receiver of pc.getReceivers()) {
        if (receiver && receiver.track && receiver.track.kind === "audio") {
          attachAudioTrack(receiver.track, "RTCPeerConnection.receiver");
        }
      }
    } catch (_) {
      // Ignore closed/restricted peer connections
    }
  }

  function registerPeerConnection(pc) {
    if (!pc || trackedPCs.has(pc)) return;
    trackedPCs.add(pc);
    state.pcCount = trackedPCs.size;

    try {
      pc.addEventListener("track", (ev) => {
        if (ev.track && ev.track.kind === "audio") {
          attachAudioTrack(ev.track, "RTCPeerConnection.ontrack");
        }
        if (ev.streams && ev.streams.length) {
          for (const s of ev.streams) {
            for (const t of s.getAudioTracks()) {
              attachAudioTrack(t, "RTCPeerConnection.stream");
            }
          }
        }
      });
    } catch (_) {
      // Fallback receiver polling will still pick up tracks
    }
  }

  function installWebRTCHook() {
    const patchTarget = (propName) => {
      const OrigPC = window[propName];
      if (!OrigPC || OrigPC.__acP1Hooked) return;

      function WrappedRTCPeerConnection(...args) {
        const pc = new OrigPC(...args);
        registerPeerConnection(pc);
        return pc;
      }
      WrappedRTCPeerConnection.prototype = OrigPC.prototype;
      Object.setPrototypeOf(WrappedRTCPeerConnection, OrigPC);
      WrappedRTCPeerConnection.__acP1Hooked = true;

      try {
        window[propName] = WrappedRTCPeerConnection;
      } catch (err) {
        console.warn(`[AC-P1-Probe:${FRAME_ID}] Could not hook ${propName}:`, err);
      }
    };

    patchTarget("RTCPeerConnection");
    patchTarget("webkitRTCPeerConnection");
  }

  function scanMediaElements(rootDoc) {
    let found = 0;
    try {
      const els = rootDoc.querySelectorAll("audio, video");
      found = els.length;
      for (const el of els) {
        if (el.srcObject && typeof el.srcObject.getAudioTracks === "function") {
          for (const t of el.srcObject.getAudioTracks()) {
            attachAudioTrack(t, `${el.tagName.toLowerCase()}.srcObject`);
          }
        }
      }
    } catch (_) {
      // Ignore inaccessible documents
    }
    return found;
  }

  function sampleRms() {
    if (audioCtx) {
      state.audioCtxState = audioCtx.state;
    }
    if (!analysers.length) return;

    let maxFrameRms = 0;
    for (const item of analysers) {
      if (item.track.readyState === "ended") continue;
      item.analyser.getFloatTimeDomainData(item.buf);
      let sumSq = 0;
      for (let i = 0; i < item.buf.length; i += 1) {
        const v = item.buf[i];
        sumSq += v * v;
      }
      const rms = Math.sqrt(sumSq / item.buf.length);
      if (rms > maxFrameRms) maxFrameRms = rms;
    }

    state.currentRms = Number(maxFrameRms.toFixed(4));
    if (maxFrameRms > state.peakRms) {
      state.peakRms = Number(maxFrameRms.toFixed(4));
    }
    state.totalRmsFrames += 1;
    if (maxFrameRms >= RMS_SPEECH_THRESHOLD) {
      state.speechFrames += 1;
    }
  }

  // Install WebRTC hook immediately at document-start
  installWebRTCHook();

  // ---------------------------------------------------------------------------
  // Spike 1: DOM, Iframe & Shadow-DOM Audit
  // ---------------------------------------------------------------------------
  const PROBE_QUERIES = {
    chat: [
      '[class*="chat" i]',
      '[id*="chat" i]',
      '[aria-label*="chat" i]',
      '[data-testid*="chat" i]',
      '[aria-label*="گفتگو"]',
      '[aria-label*="چت"]',
    ],
    hostBadges: [
      '[class*="host" i]',
      '[class*="presenter" i]',
      '[aria-label*="host" i]',
      '[aria-label*="presenter" i]',
      '[title*="host" i]',
      '[title*="presenter" i]',
    ],
    polls: [
      '[class*="poll" i]',
      '[id*="poll" i]',
      '[aria-label*="poll" i]',
      '[data-testid*="poll" i]',
      '[aria-label*="نظرسنجی"]',
    ],
    attendees: [
      '[class*="attendee" i]',
      '[class*="participant" i]',
      '[class*="roster" i]',
      '[aria-label*="attendee" i]',
      '[aria-label*="participant" i]',
    ],
    micControls: [
      '[class*="mic" i]',
      '[aria-label*="mic" i]',
      '[title*="mic" i]',
      '[data-testid*="mic" i]',
      '[aria-label*="میکروفون"]',
      '[aria-label*="audio" i]',
    ],
    privateTabs: [
      '[role="tab"]',
      '[class*="private" i]',
      '[aria-label*="private" i]',
      '[aria-label*="خصوصی"]',
    ],
  };

  function collectAuditInDoc(doc, label) {
    const result = {
      scope: label,
      shadowRootCount: 0,
      matches: {},
    };

    try {
      const allEls = doc.querySelectorAll("*");
      for (let i = 0; i < allEls.length; i += 1) {
        if (allEls[i].shadowRoot) result.shadowRootCount += 1;
      }
    } catch (_) {
      // Ignore
    }

    for (const [category, selectors] of Object.entries(PROBE_QUERIES)) {
      const foundSet = new Set();
      const samples = [];
      for (const sel of selectors) {
        try {
          const nodes = doc.querySelectorAll(sel);
          for (const node of nodes) {
            if (node.closest && node.closest(`#${BADGE_ID}`)) continue;
            if (!foundSet.has(node)) {
              foundSet.add(node);
              if (samples.length < 3) {
                samples.push(selectorPath(node, 2));
              }
            }
          }
        } catch (_) {
          // Ignore selector errors
        }
      }
      result.matches[category] = {
        count: foundSet.size,
        samples,
      };
    }
    return result;
  }

  function runDomAudit() {
    if (!document.body) return;

    const iframesInfo = [];
    const sameOriginDocs = [];
    const iframes = document.querySelectorAll("iframe");

    for (const frame of iframes) {
      const info = {
        id: frame.id || null,
        name: frame.name || null,
        src: sanitizeUrl(frame.src),
        sameOriginAccessible: false,
      };
      try {
        const fDoc = frame.contentDocument;
        if (fDoc && fDoc.body) {
          info.sameOriginAccessible = true;
          sameOriginDocs.push({ doc: fDoc, label: `sameOriginIframe:${info.id || info.name || info.src}` });
        }
      } catch (_) {
        info.sameOriginAccessible = false;
      }
      iframesInfo.push(info);
    }

    const docAudits = [collectAuditInDoc(document, "mainDoc")];
    let totalMediaEls = scanMediaElements(document);
    for (const item of sameOriginDocs) {
      docAudits.push(collectAuditInDoc(item.doc, item.label));
      totalMediaEls += scanMediaElements(item.doc);
    }

    state.mediaElementsCount = totalMediaEls;
    state.domAudit = {
      scannedAt: new Date().toISOString(),
      iframeCount: iframesInfo.length,
      iframes: iframesInfo,
      scopes: docAudits,
    };

    if (!IS_TOP) {
      postFrameReportToTop();
    }
    updateBadge();
  }

  // ---------------------------------------------------------------------------
  // Live Mutation Observer (Captures incoming Persian/Finglish chat DOM nodes)
  // ---------------------------------------------------------------------------
  function startMutationObserver() {
    if (!document.body) return;

    const observer = new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const node of m.addedNodes) {
          if (!node) continue;
          const el = node.nodeType === 1 ? node : node.parentElement;
          if (!el || (el.closest && el.closest(`#${BADGE_ID}`))) continue;

          const text = (node.textContent || "").replace(/\s+/g, " ").trim();
          if (!text || text.length > 140) continue;

          const entry = {
            ts: new Date().toTimeString().slice(0, 8),
            path: selectorPath(el, 3),
            hasPersian: PERSIAN_RE.test(text),
            preview: text.slice(0, 48),
          };
          state.recentMutations.push(entry);
          if (state.recentMutations.length > 12) {
            state.recentMutations.shift();
          }
        }
      }
    });

    observer.observe(document.body, {
      childList: true,
      subtree: true,
    });
  }

  // ---------------------------------------------------------------------------
  // Cross-Frame Aggregation (handles cross-origin Adobe Connect iframes)
  // ---------------------------------------------------------------------------
  function buildLocalSnapshot() {
    return {
      frameId: state.frameId,
      origin: state.origin,
      path: state.path,
      audio: {
        pcCount: state.pcCount,
        trackCount: state.audioTracks.length,
        tracks: state.audioTracks,
        mediaElementsCount: state.mediaElementsCount,
        hookSource: state.audioHookSource,
        audioCtxState: state.audioCtxState,
        currentRms: state.currentRms,
        peakRms: state.peakRms,
        speechFrames: state.speechFrames,
        totalRmsFrames: state.totalRmsFrames,
      },
      domAudit: state.domAudit,
      recentMutations: state.recentMutations.slice(-8),
    };
  }

  function postFrameReportToTop() {
    try {
      window.top.postMessage(
        {
          type: "AC_P1_PROBE_FRAME_REPORT",
          payload: buildLocalSnapshot(),
        },
        "*"
      );
    } catch (_) {
      // Ignore postMessage restriction
    }
  }

  if (IS_TOP) {
    window.addEventListener("message", (ev) => {
      if (ev.data && ev.data.type === "AC_P1_PROBE_FRAME_REPORT" && ev.data.payload) {
        const p = ev.data.payload;
        state.childFrames[p.frameId] = p;
        updateBadge();
      }
    });
  }

  function buildFullReportString() {
    const report = {
      probeVersion: "0.1.0",
      generatedAt: new Date().toISOString(),
      platform: /Android/i.test(navigator.userAgent) ? "Android" : "Desktop",
      userAgent: navigator.userAgent,
      topFrame: buildLocalSnapshot(),
      childFrames: Object.values(state.childFrames),
    };
    return `=== PHASE 1 SPIKE 1+2 REPORT ===\n${JSON.stringify(report, null, 2)}\n=== END SPIKE 1+2 REPORT ===`;
  }

  // ---------------------------------------------------------------------------
  // Floating Diagnostic Badge (Top Frame Only — Desktop & Android Friendly)
  // ---------------------------------------------------------------------------
  function copyTextRobust(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        () => showToast("Copied report!"),
        () => fallbackCopy(text)
      );
    } else {
      fallbackCopy(text);
    }
  }

  function fallbackCopy(text) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.top = "10px";
      ta.style.left = "10px";
      ta.style.width = "80vw";
      ta.style.height = "120px";
      ta.style.zIndex = "2147483647";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      showToast(ok ? "Copied report!" : "Check console (copy blocked)");
    } catch (_) {
      showToast("Printed to console");
    }
  }

  function showToast(msg) {
    if (!badgeEls) return;
    badgeEls.toast.textContent = msg;
    setTimeout(() => {
      if (badgeEls && badgeEls.toast.textContent === msg) {
        badgeEls.toast.textContent = "";
      }
    }, 3000);
  }

  function renderBadge() {
    if (!IS_TOP || !document.body || document.getElementById(BADGE_ID)) return;

    const root = document.createElement("div");
    root.id = BADGE_ID;
    Object.assign(root.style, {
      position: "fixed",
      top: "8px",
      right: "8px",
      zIndex: "2147483646",
      background: "rgba(18, 22, 30, 0.92)",
      color: "#e6edf3",
      border: "1px solid #30363d",
      borderRadius: "8px",
      padding: "8px 10px",
      fontFamily: "ui-monospace, Consolas, monospace",
      fontSize: "11px",
      lineHeight: "1.4",
      maxWidth: "320px",
      boxShadow: "0 4px 14px rgba(0,0,0,0.45)",
    });

    const header = document.createElement("div");
    Object.assign(header.style, {
      display: "flex",
      justifyContent: "space-between",
      alignItems: "center",
      fontWeight: "700",
      marginBottom: "4px",
      color: "#58a6ff",
    });

    const title = document.createElement("span");
    title.textContent = "AC Phase-1 Probe";

    const minBtn = document.createElement("button");
    minBtn.textContent = "−";
    Object.assign(minBtn.style, {
      background: "#21262d",
      color: "#e6edf3",
      border: "1px solid #30363d",
      borderRadius: "4px",
      cursor: "pointer",
      padding: "0 6px",
      fontSize: "11px",
    });

    header.appendChild(title);
    header.appendChild(minBtn);

    const body = document.createElement("div");
    const audioLine = document.createElement("div");
    const domLine = document.createElement("div");
    const toastLine = document.createElement("div");
    toastLine.style.color = "#3fb950";
    toastLine.style.minHeight = "14px";

    const btnRow = document.createElement("div");
    Object.assign(btnRow.style, {
      display: "flex",
      gap: "4px",
      marginTop: "6px",
      flexWrap: "wrap",
    });

    const makeBtn = (label, onClick) => {
      const b = document.createElement("button");
      b.textContent = label;
      Object.assign(b.style, {
        background: "#21262d",
        color: "#e6edf3",
        border: "1px solid #30363d",
        borderRadius: "4px",
        padding: "3px 6px",
        cursor: "pointer",
        fontSize: "11px",
      });
      b.addEventListener("click", onClick);
      return b;
    };

    const audioBtn = makeBtn("🔊 Unlock Audio", () => {
      const ctx = ensureAudioContext();
      if (ctx && ctx.state === "suspended") {
        ctx.resume().then(() => {
          state.audioCtxState = ctx.state;
          showToast("AudioContext running");
          updateBadge();
        });
      }
      for (const pc of trackedPCs) scanPeerConnectionReceivers(pc);
      scanMediaElements(document);
      updateBadge();
    });

    const scanBtn = makeBtn("🔍 Scan DOM", () => {
      runDomAudit();
      showToast("DOM rescanned");
    });

    const copyBtn = makeBtn("📋 Copy Report", () => {
      runDomAudit();
      const reportStr = buildFullReportString();
      console.log(reportStr);
      copyTextRobust(reportStr);
    });

    btnRow.appendChild(audioBtn);
    btnRow.appendChild(scanBtn);
    btnRow.appendChild(copyBtn);

    body.appendChild(audioLine);
    body.appendChild(domLine);
    body.appendChild(btnRow);
    body.appendChild(toastLine);

    minBtn.addEventListener("click", () => {
      isMinimized = !isMinimized;
      body.style.display = isMinimized ? "none" : "block";
      minBtn.textContent = isMinimized ? "+" : "−";
    });

    root.appendChild(header);
    root.appendChild(body);
    document.body.appendChild(root);

    badgeEls = { audioLine, domLine, toast: toastLine };
    updateBadge();
  }

  function updateBadge() {
    if (!badgeEls) return;

    // Aggregate counts across top + child frames for display
    const childList = Object.values(state.childFrames);
    const totalPCs = state.pcCount + childList.reduce((acc, c) => acc + c.audio.pcCount, 0);
    const totalTracks =
      state.audioTracks.length + childList.reduce((acc, c) => acc + c.audio.trackCount, 0);
    const bestRms = Math.max(state.currentRms, ...childList.map((c) => c.audio.currentRms || 0));
    const bestPeak = Math.max(state.peakRms, ...childList.map((c) => c.audio.peakRms || 0));

    badgeEls.audioLine.textContent = `Audio | PCs:${totalPCs} Trk:${totalTracks} RMS:${bestRms.toFixed(3)} (Pk:${bestPeak.toFixed(3)}) Ctx:${state.audioCtxState}`;

    const mainMatches = state.domAudit && state.domAudit.scopes[0] ? state.domAudit.scopes[0].matches : null;
    const chatCount = mainMatches ? mainMatches.chat.count : 0;
    const pollCount = mainMatches ? mainMatches.polls.count : 0;
    const micCount = mainMatches ? mainMatches.micControls.count : 0;
    const iframeCount = state.domAudit ? state.domAudit.iframeCount : 0;

    badgeEls.domLine.textContent = `DOM   | Chat:${chatCount} Poll:${pollCount} Mic:${micCount} Ifr:${iframeCount} Mut:${state.recentMutations.length}`;
  }

  // ---------------------------------------------------------------------------
  // Lifecycle Boot
  // ---------------------------------------------------------------------------
  function onDomReady() {
    renderBadge();
    startMutationObserver();
    setTimeout(runDomAudit, 3000);
    setTimeout(runDomAudit, 9000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", onDomReady, { once: true });
  } else {
    onDomReady();
  }

  // Periodic lightweight polling (250ms RMS, 2.5s receiver/media scan)
  setInterval(() => {
    sampleRms();
    updateBadge();
  }, 250);

  setInterval(() => {
    for (const pc of trackedPCs) scanPeerConnectionReceivers(pc);
    scanMediaElements(document);
    if (!IS_TOP) postFrameReportToTop();
  }, 2500);
})();
