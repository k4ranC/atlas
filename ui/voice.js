/* Mic capture and spoken-reply playback, shared by the HUD page (app.js) and the desktop app's orb.
   It works on the page's own state object S (S.ws, S.audioCtx, S.queue, S.playing, S.capturing, S.target...),
   so both callers keep reading those fields exactly as before. host supplies what differs per page:
     send(obj)        a JSON message over the websocket
     setState(s)      show a state (listening, transcribing)
     toast(msg)       a short notice
     onCapture(on)    the mic started or stopped recording
     afterCapture()   called 800ms after a capture ends while S.micOn (the page re-arms its wake listener) */
window.AtlasVoice = function (S, host) {
  // ---------------------------------------------------------------- audio playback (phone / remote clients)
  function ensureAudio() { if (!S.audioCtx) { S.audioCtx = new (window.AudioContext || window.webkitAudioContext)(); } if (S.audioCtx.state === 'suspended') S.audioCtx.resume(); }
  async function enqueueAudio(ev) { S.queue.push(ev); if (!S.playing) drain(); }
  async function drain() {
    S.playing = true;
    while (S.queue.length) {
      const ev = S.queue.shift();
      try {
        ensureAudio();
        if (S.audioCtx.state !== 'running') host.toast('TAP ANYWHERE TO ENABLE SOUND');   // a suspended context never fires onended, so say so rather than hang silently
        const bytes = Uint8Array.from(atob(ev.b64), (c) => c.charCodeAt(0));
        const buf = await S.audioCtx.decodeAudioData(bytes.buffer.slice(0));
        await new Promise((res) => { const src = S.audioCtx.createBufferSource(); src.buffer = buf; const an = S.audioCtx.createAnalyser(); an.fftSize = 256;
          src.connect(an); an.connect(S.audioCtx.destination); src.onended = res; src.start(); S.stopSrc = src;
          const data = new Uint8Array(an.frequencyBinCount); const tick = () => { if (S.stopSrc !== src) return; an.getByteTimeDomainData(data); let sum = 0; for (const v of data) { const x = (v - 128) / 128; sum += x * x; } S.target = Math.min(1, Math.sqrt(sum / data.length) * 4); requestAnimationFrame(tick); }; tick(); });
      } catch (e) { console.warn('audio', e); if (!S.audioCtx || S.audioCtx.state !== 'running') host.toast('TAP ANYWHERE TO ENABLE SOUND'); }
    }
    S.playing = false; S.target = 0;
  }
  // Cut whatever is playing right now. The source node's onended resolves the promise drain() is
  // waiting on, so stopping it also releases the loop rather than leaving it stuck mid-sentence.
  function stopAudio() {
    try { if (S.stopSrc) { const src = S.stopSrc; S.stopSrc = null; src.stop(); } } catch (e) { /* already ended */ }
    S.target = 0;
  }
  function chime() { try { ensureAudio(); const o = S.audioCtx.createOscillator(); const g = S.audioCtx.createGain(); o.frequency.value = 880; g.gain.setValueAtTime(.15, S.audioCtx.currentTime); g.gain.exponentialRampToValueAtTime(.001, S.audioCtx.currentTime + .2); o.connect(g); g.connect(S.audioCtx.destination); o.start(); o.stop(S.audioCtx.currentTime + .2); } catch (e) {} }
  document.addEventListener('pointerdown', () => { try { ensureAudio(); } catch (e) {} });   // every tap, not once: Chrome can re-suspend the context after sleep

  // ---------------------------------------------------------------- mic capture → 16 kHz PCM over websocket
  let media = null, proc = null, src = null, capStart = 0;
  const clog = (m) => host.send({ type: 'client_log', text: 'capture ' + m });
  async function startCapture(opts = {}) {
    clog('start auto=' + !!opts.auto + ' already=' + S.capturing + ' micOn=' + S.micOn + ' ws=' + (S.ws && S.ws.readyState));
    if (S.capturing || S.starting) return;
    // A tap on the mic or the orb is him asking to talk now: that needs no always-on listening.
    if (S.micOn === false && !opts.manual) { host.toast('MIC OFF \u00b7 TAP HEY ATLAS TO TURN IT ON'); return; }
    S.starting = true;
    try {
      ensureAudio();
      // reuse the open stream: Safari shares one capture source with SpeechRecognition, so stopping it kills the wake word until a reload
      if (!media || !media.getAudioTracks().some((t) => t.readyState === 'live')) media = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (e) { clog('getUserMedia failed: ' + e.name + ' ' + e.message); S.starting = false; host.toast('MICROPHONE BLOCKED · ' + (location.protocol === 'https:' ? 'ALLOW ACCESS' : 'NEEDS HTTPS')); return; }
    S.starting = false; S.capturing = true; S.convoPending = false; host.onCapture(true); host.setState('listening');
    const ua = navigator.userAgent, device = /iPhone|Android/.test(ua) ? 'phone' : /Macintosh/.test(ua) && !navigator.maxTouchPoints ? 'MacBook' : /Windows/.test(ua) ? 'Windows laptop' : 'phone';
    host.send({ type: 'audio_start', rate: S.audioCtx.sampleRate, auto: !!opts.auto, wake: !!opts.wake, device, prefix: opts.prefix || '' });
    // voice mode waits longer for him to start; a cut-in has mostly been said already, so it gives up quickly
    const quiet = opts.prefix ? 2500 : S.convo ? 8000 : 5000;
    src = S.audioCtx.createMediaStreamSource(media);
    proc = S.audioCtx.createScriptProcessor(4096, 1, 1);
    capStart = performance.now(); let lastVoice = performance.now(), heardVoice = false;
    proc.onaudioprocess = (e) => {
      if (!S.capturing) return;
      const inp = e.inputBuffer.getChannelData(0);
      let sum = 0; for (let i = 0; i < inp.length; i++) sum += inp[i] * inp[i]; const rms = Math.sqrt(sum / inp.length); S.target = Math.min(1, rms * 10);
      const ratio = S.audioCtx.sampleRate / 16000, n = Math.floor(inp.length / ratio), out = new Int16Array(n);
      for (let i = 0; i < n; i++) { const v = Math.max(-1, Math.min(1, inp[Math.floor(i * ratio)])); out[i] = v < 0 ? v * 32768 : v * 32767; }
      if (S.ws && S.ws.readyState === 1) S.ws.send(out.buffer);
      if (opts.auto) { const now = performance.now(); if (rms > 0.02) { lastVoice = now; heardVoice = true; }
        if ((heardVoice && now - lastVoice > 2500) || (!heardVoice && now - capStart > quiet) || now - capStart > 180000) stopCapture(); }
    };
    src.connect(proc); proc.connect(S.audioCtx.destination);
  }
  function stopCapture() {
    if (!S.capturing) return;
    S.capturing = false; host.onCapture(false);
    clog('stop after ' + Math.round(performance.now() - capStart) + 'ms');
    try { proc.disconnect(); src.disconnect(); } catch (e) {}
    host.send({ type: 'audio_end' }); S.target = 0; host.setState('transcribing');
    if (S.micOn) setTimeout(host.afterCapture, 800);
  }

  // The mic is switched off: let go of the stream, so the OS stops showing it in use.
  function releaseMic() { if (media) { media.getTracks().forEach((t) => t.stop()); media = null; } }

  return { ensureAudio, enqueueAudio, drain, stopAudio, chime, startCapture, stopCapture, releaseMic };
};
