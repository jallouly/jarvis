// Jarvis center orb: one click starts a conversation that keeps listening —
// while Jarvis thinks, while it talks (you can cut in), and after it finishes.
// Click the orb / Esc / say "goodbye" to end. Auto-sleeps after 3 min of silence.
'use strict';
const J = window.jarvis;
const $ = (id) => document.getElementById(id);
const core = $('core'), youEl = $('you'), saidEl = $('said'), stateEl = $('state');
const canvas = $('bars'), ctx2d = canvas.getContext('2d');

// ---------------- state ----------------
let session = false;          // mic open, conversation running
let phase = 'idle';           // idle | listening | hearing | thinking | speaking
let turnOpen = false;         // Claude still producing the current answer
let level = 0;                // mic level 0..1 for visuals
let lastVoiceAt = 0;          // for auto-sleep
const SLEEP_MS = 3 * 60 * 1000;
let spokenRecent = [];        // [{t, words}] what Jarvis said (echo filter)
let lastAudioEnd = 0;         // when Jarvis's voice last stopped
let turnSpoke = false;        // current answer already started playing
let lastAsk = null;           // {text, at} for merging a quick add-on ("play Bad Bunny" … "on YouTube")
let segTalking = false;
let quickFollow = 0;          // answers triggered right after Jarvis spoke (loop detection)       // the utterance being recorded started while Jarvis was talking

function setPhase(p, label) {
  phase = p;
  core.className = p;
  stateEl.textContent = label || { idle: 'Tap to talk', listening: 'Listening', hearing: 'Listening',
    thinking: 'Thinking', speaking: 'Speaking' }[p] || p;
}

// ---------------- audio playback queue (Jarvis's voice) ----------------
const queue = [];             // HTMLAudioElements, already fetching
let current = null;

let sttKey = '';                // token of the local speech server (only local Jarvis programs can read it)
J.sttToken().then((k) => { sttKey = k || ''; }).catch(() => {});
const ttsUrl = (q) => `http://127.0.0.1:8765/tts?k=${encodeURIComponent(sttKey)}&${q}`;

function enqueueSay(text, lang) {
  const url = ttsUrl(`lang=${encodeURIComponent(lang || '')}&text=${encodeURIComponent(text)}`);
  const a = new Audio();
  a.preload = 'auto';
  routeOut(a);
  a.src = url;                // starts streaming now (prefetch while the previous sentence plays)
  queue.push(a);
  rememberSpoken(text);
  if (!current) playNext();
}

function playNext() {
  current = queue.shift() || null;
  if (current) turnSpoke = true;
  if (!current) {
    lastAudioEnd = Date.now();
    if (!turnOpen && session) setPhase('listening');
    return;
  }
  if (phase !== 'hearing') setPhase('speaking');
  current.onended = current.onerror = () => { current = null; playNext(); };
  current.play().catch(() => { current = null; playNext(); });
}

function stopAudio() {
  for (const a of queue) { a.src = ''; }
  queue.length = 0;
  if (current) lastAudioEnd = Date.now();
  if (current) { current.onended = current.onerror = null; current.pause(); current.src = ''; current = null; }
}

const norm = (s) => s.toLowerCase().replace(/[^\p{L}\p{N}\s']/gu, ' ').split(/\s+/).filter(Boolean);
function rememberSpoken(text) {
  const now = Date.now();
  spokenRecent = spokenRecent.filter((x) => now - x.t < 60000);
  spokenRecent.push({ t: now, words: new Set(norm(text)) });
}
function echoRatio(text) {
  const w = norm(text).filter((v) => v.length > 1);
  if (!w.length) return 0;
  const all = new Set(); spokenRecent.forEach((x) => x.words.forEach((v) => all.add(v)));
  return w.filter((v) => all.has(v)).length / w.length;
}
function looksLikeEcho(text) {
  const w = norm(text).filter((v) => v.length > 1);
  if (w.length < 2) return false;
  const all = new Set(); spokenRecent.forEach((x) => x.words.forEach((v) => all.add(v)));
  const hit = w.filter((v) => all.has(v)).length;
  return hit / w.length >= (w.length <= 3 ? 0.67 : 0.45);
}

// ---------------- microphone + voice detection (always on during a session) ----------------
let ac = null, stream = null, proc = null, analyser = null;
let noiseFloor = null, aboveBlocks = 0, belowMs = 0, inSpeech = false;
let preroll = [], segment = [], segMs = 0, sessionStart = 0;
const PREROLL_MS = 450, END_SILENCE_MS = 1100, MIN_SPEECH_MS = 350, MAX_SPEECH_MS = 30000;

// Echo-cancelled devices made by PipeWire just for Jarvis (audio/60-jarvis-echo-cancel.conf).
// When present: Jarvis speaks into the EC speaker and listens on the EC mic -> it never hears itself,
// so you can cut in with any words. Without them we fall back to the browser's echo cancellation.
let aec = { mic: null, out: null };
// OFF: routing Jarvis's voice through the PipeWire echo-cancel sink made it choppy/crackly
// (the AEC module ties playback timing to the mic). Software echo protection is used instead.
const USE_PW_AEC = false;
async function findAecDevices() {
  if (!USE_PW_AEC) { aec = { mic: null, out: null }; return; }
  try {
    const devs = await navigator.mediaDevices.enumerateDevices();
    aec.mic = (devs.find((d) => d.kind === 'audioinput' && /Jarvis Echo-Cancelled Mic/i.test(d.label)) || {}).deviceId || null;
    aec.out = (devs.find((d) => d.kind === 'audiooutput' && /Jarvis Echo-Cancel Speaker/i.test(d.label)) || {}).deviceId || null;
  } catch { aec = { mic: null, out: null }; }
  if (aec.mic && !aec.out) aec.mic = null; // need both halves
}
function routeOut(a) { if (aec.out && a.setSinkId) a.setSinkId(aec.out).catch(() => {}); }

async function startSession() {
  if (session) return;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false } });
    await findAecDevices();   // device names are only visible after the first permission
    if (aec.mic) {
      stream.getTracks().forEach((t) => t.stop());
      stream = await navigator.mediaDevices.getUserMedia({ audio: { deviceId: { exact: aec.mic }, echoCancellation: false, noiseSuppression: true, autoGainControl: false } });
      log('using PipeWire echo-cancel devices');
    }
  } catch (e) {
    setPhase('error', 'Mic blocked'); return;
  }
  ac = new AudioContext();
  const src = ac.createMediaStreamSource(stream);
  analyser = ac.createAnalyser(); analyser.fftSize = 512;
  proc = ac.createScriptProcessor(2048, 1, 1);
  src.connect(analyser); src.connect(proc); proc.connect(ac.destination);
  noiseFloor = null; aboveBlocks = 0; belowMs = 0; inSpeech = false; preroll = []; segment = [];
  sessionStart = performance.now(); lastVoiceAt = Date.now();
  proc.onaudioprocess = onAudio;
  session = true;
  setPhase('listening');
  requestAnimationFrame(draw);
}

function endSession(hide = true) {
  session = false;
  if (proc) { proc.onaudioprocess = null; try { proc.disconnect(); } catch {} proc = null; }
  if (stream) { stream.getTracks().forEach((t) => t.stop()); stream = null; }
  if (ac) { ac.close().catch(() => {}); ac = null; }
  stopAudio();
  if (turnOpen) { J.interrupt(); turnOpen = false; }
  setPhase('idle');
  if (hide) J.hide();
}

function onAudio(e) {
  const x = e.inputBuffer.getChannelData(0);
  const blockMs = (x.length / ac.sampleRate) * 1000;
  let sum = 0; for (let i = 0; i < x.length; i++) sum += x[i] * x[i];
  const rms = Math.sqrt(sum / x.length);
  const t = performance.now() - sessionStart;

  // learn the room's background noise; while Jarvis talks, demand a clearly louder voice to cut in
  if (noiseFloor === null) noiseFloor = rms;
  if (t < 300) noiseFloor = Math.min(noiseFloor, rms) * 0.5 + rms * 0.5;
  const talking = !!current || queue.length > 0;
  const hot = talking && !aec.mic;   // without real echo cancellation, demand a louder voice while Jarvis talks
  const startThresh = Math.max(0.012, noiseFloor * (hot ? 5.5 : talking ? 3.2 : 2.6));
  const stayThresh = Math.max(0.009, noiseFloor * (hot ? 3.5 : 1.8));
  if (!inSpeech && rms < startThresh) noiseFloor = noiseFloor * 0.985 + rms * 0.015;
  level = Math.min(1, rms / (startThresh * 2.5));

  const copy = new Float32Array(x);
  if (!inSpeech) {
    preroll.push(copy);
    while (preroll.length * blockMs > PREROLL_MS) preroll.shift();
    if (t > 300 && rms > startThresh) {
      if (++aboveBlocks >= (talking ? 4 : 3)) {       // ~130–170 ms of voice
        inSpeech = true; segment = preroll.slice(); segMs = segment.length * blockMs; belowMs = 0;
        segTalking = talking || Date.now() - lastAudioEnd < 1500;
        lastVoiceAt = Date.now();
        if (phase !== 'thinking') setPhase('hearing');
        else core.className = 'hearing';
      }
    } else aboveBlocks = 0;
    if (Date.now() - lastVoiceAt > SLEEP_MS && !turnOpen && !current) {
      // never fall asleep while Jarvis controls the screen: the open mic is the voice kill switch ("stop")
      lastVoiceAt = Date.now() - SLEEP_MS + 20000;       // look again in 20 s
      J.handsActive().then((on) => { if (!on && session && !inSpeech && !turnOpen && !current) endSession(true); }).catch(() => {});
    }
    return;
  }
  segment.push(copy); segMs += blockMs;
  if (rms > stayThresh) { belowMs = 0; lastVoiceAt = Date.now(); } else belowMs += blockMs;
  if (belowMs >= END_SILENCE_MS || segMs >= MAX_SPEECH_MS) {
    const seg = segment; const ms = segMs - belowMs;
    inSpeech = false; aboveBlocks = 0; segment = []; preroll = [];
    if (ms >= MIN_SPEECH_MS) handleUtterance(seg, ac.sampleRate, segTalking);
    else restorePhase();
  }
}

function restorePhase() {
  if (current || queue.length) setPhase('speaking');
  else if (turnOpen) setPhase('thinking');
  else setPhase('listening');
}

// ---------------- an utterance was captured ----------------
const CUT_IN = /^(jarvis|hey|stop|wait|no|nope|hold on|hold|okay|ok|shut|quiet|enough|pause|actually|sorry|listen|bye|goodbye|good bye)\b/;
// "ok goodbye", "good bye jarvis", "bye", "see you", "that's all", "you can go", "go to sleep"…
const BYE = /\b(good ?bye|bye( bye)?|see you( later| soon)?|see ya|good night|that'?s all( for now)?|you can go( now)?|go to sleep|dismiss(ed)?|close (the )?(orb|jarvis|it)|end (the )?(conversation|chat)|au revoir|bslema)\b/;
// "stop", "ok stop", "stop talking", "shut up", "enough", "quiet" — the WHOLE sentence must be that.
// "stop the music", "stop the mission", "good enough thanks" are requests for Claude, not this local command.
const STOP = /^((ok(ay)?|please|jarvis|hey|just|now) )*(stop( it| that| talking| speaking| now)?|shut up|be quiet|quiet|enough|that'?s enough|silence)( (please|jarvis|now|thanks|thank you))*$/;
// while Jarvis controls the screen any "stop" counts (safety first)
const STOP_ANY = /\b(stop|halt|enough)\b/;
const HANDS_OFF = /\b(hands off|let go|abort|freeze|cancel (it|that|the job))\b/;
// "new conversation", "start over", "fresh chat"
const NEW_CONVO = /\b((new|fresh|another|clean) (conversation|convo|chat|session|topic)|start over|start again|reset (the )?(conversation|chat)|forget (this|the) conversation)\b/;
const log = (m) => console.warn('[orb] ' + m);
const HALLUCINATIONS = new Set(['thank you', 'thanks for watching', 'thank you for watching', 'you',
  'subtitles by the amara org community', 'please subscribe', 'thank you very much', 'so', 'uh', 'um', 'hmm']);

async function handleUtterance(chunks, rate, whileTalking) {
  let text = '', lang = '';
  try {
    const r = await J.transcribe(encodeWav(chunks, rate), 'audio/wav');
    text = (r && r.text || '').trim(); lang = (r && r.lang) || '';
  } catch (e) {
    setPhase('error', 'Speech service off'); setTimeout(restorePhase, 2500); return;
  }
  const n = norm(text).join(' ');
  if (!n || HALLUCINATIONS.has(n)) { restorePhase(); return; }
  // --- quick local commands (no Claude round-trip); work any time, even while Jarvis talks ---
  const nw = n.split(' ').length;
  if (nw <= 7 && BYE.test(n)) { log('bye: ' + text); endSession(true); return; }
  if (nw <= 8 && NEW_CONVO.test(n)) {
    stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; }
    J.newConversation(); youEl.textContent = ''; saidEl.textContent = 'Fresh conversation.';
    enqueueSay('Fresh start. What do you need?', 'en'); return;
  }
  // kill switch: while Jarvis controls the screen, "stop" / "hands off" / "let go" drops control at once
  if (nw <= 6 && (STOP_ANY.test(n) || HANDS_OFF.test(n)) && await J.handsActive()) {
    stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; }
    await J.handsStop(); saidEl.textContent = 'Hands off. Stopped.';
    enqueueSay('Stopped. Hands off.', 'en'); return;
  }
  if (nw <= 6 && STOP.test(n)) {
    if (current || queue.length || turnOpen) { stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; } setPhase('listening'); }
    else endSession(true);   // nothing to stop -> close
    return;
  }
  // Whisper sometimes tags a short English/French command as another language ("id", "ms", "nl"…). Only drop
  // speech written in a script he doesn't speak (not Latin, not Arabic), e.g. TV audio in another language.
  if (lang && !['en', 'fr', 'ar'].includes(lang) && !/^[\p{Script=Latin}\p{Script=Arabic}\p{N}\p{P}\p{Zs}]+$/u.test(text)) {
    log(`ignored (${lang}): ${text}`); restorePhase(); return;
  }
  // its own voice coming back through the speakers
  if (Date.now() - lastAudioEnd < 15000 && looksLikeEcho(text)) { log('echo ignored: ' + text); restorePhase(); return; }
  if ((current || queue.length) && looksLikeEcho(text)) { log('echo ignored: ' + text); restorePhase(); return; }
  // while Jarvis is talking, only a clear cut-in counts ("Jarvis…", "stop", "wait", "no…")
  if (whileTalking && !CUT_IN.test(n)) { log('ignored while talking: ' + text); restorePhase(); return; }


  // quick add-on to the question still being processed -> one combined question
  if (turnOpen && !turnSpoke && lastAsk && Date.now() - lastAsk.at < 6000) text = lastAsk.text + ' ' + text;
  // you cut in: stop talking/thinking and answer the new thing directly
  if (current || queue.length || turnOpen) { stopAudio(); J.interrupt(); }
  lastAsk = { text, at: Date.now() };
  turnSpoke = false;
  quickFollow = (Date.now() - lastAudioEnd < 4000 && echoRatio(text) >= 0.3) ? quickFollow + 1 : 0;
  if (quickFollow >= 2) {   // looks like it's talking to itself: stop the loop
    quickFollow = 0; log('loop breaker: ' + text);
    stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; }
    saidEl.textContent = 'I think I was hearing myself — I paused. Say "Jarvis" and go on.';
    setPhase('listening'); return;
  }
  youEl.textContent = text; youEl.classList.remove('fade');
  saidEl.textContent = ''; saidEl.classList.remove('fade');
  turnOpen = true;
  setPhase('thinking');
  J.ask(text);
}

// 16-bit mono WAV
function encodeWav(chunks, rate) {
  let len = 0; for (const c of chunks) len += c.length;
  const buf = new ArrayBuffer(44 + len * 2), v = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  w(0, 'RIFF'); v.setUint32(4, 36 + len * 2, true); w(8, 'WAVE'); w(12, 'fmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  w(36, 'data'); v.setUint32(40, len * 2, true);
  let o = 44;
  for (const c of chunks) for (let i = 0; i < c.length; i++, o += 2) {
    const s = Math.max(-1, Math.min(1, c[i])); v.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return buf;
}

// ---------------- events from Jarvis (main process) ----------------
let fadeTimer = null;
J.onEvent((evt) => {
  switch (evt.type) {
    case 'open':
      document.body.classList.add('open');
      startSession();
      break;
    case 'close':
      document.body.classList.remove('open');
      if (session) endSession(false);
      break;
    case 'toggle':
      if (current || queue.length) { stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; } restorePhase(); }
      else endSession(true);
      break;
    case 'status':
      if (phase === 'thinking') stateEl.textContent = evt.text;
      break;
    case 'delta':
      saidEl.textContent += evt.text.replace(/[*_`#>]/g, '');
      saidEl.scrollTop = saidEl.scrollHeight;
      break;
    case 'say':
      enqueueSay(evt.text, evt.lang);
      break;
    case 'reply':
      saidEl.textContent = evt.text.replace(/[*_`#>]/g, '');
      break;
    case 'error':
      saidEl.textContent = evt.text; core.className = 'error';
      setTimeout(restorePhase, 2000);
      break;
    case 'done':
      turnOpen = false;
      if (!current && !queue.length && session) setPhase('listening');
      clearTimeout(fadeTimer);
      fadeTimer = setTimeout(() => { if (phase === 'listening') { youEl.classList.add('fade'); saidEl.classList.add('fade'); } }, 15000);
      break;
  }
});

// ---------------- visuals: radial bars around the core ----------------
let smoothLevel = 0;
function draw() {
  if (!session && smoothLevel < 0.01) { ctx2d.clearRect(0, 0, 300, 300); return; }
  const target = phase === 'hearing' || phase === 'listening' ? level
    : phase === 'speaking' ? 0.35 + 0.25 * Math.sin(performance.now() / 120) : 0.05;
  smoothLevel += (target - smoothLevel) * 0.25;
  ctx2d.clearRect(0, 0, 300, 300);
  const N = 72, cx = 150, cy = 150, r0 = 118;
  ctx2d.lineWidth = 2; ctx2d.lineCap = 'round';
  for (let i = 0; i < N; i++) {
    const a = (i / N) * Math.PI * 2;
    const wob = 0.55 + 0.45 * Math.sin(i * 1.7 + performance.now() / 260);
    const len = 3 + smoothLevel * 26 * wob;
    ctx2d.strokeStyle = phase === 'speaking' ? `rgba(242,196,109,${0.35 + smoothLevel * 0.6})` : `rgba(94,242,255,${0.3 + smoothLevel * 0.7})`;
    ctx2d.beginPath();
    ctx2d.moveTo(cx + Math.cos(a) * r0, cy + Math.sin(a) * r0);
    ctx2d.lineTo(cx + Math.cos(a) * (r0 + len), cy + Math.sin(a) * (r0 + len));
    ctx2d.stroke();
  }
  requestAnimationFrame(draw);
}

// tick marks on the outer ring
(function ticks() {
  const g = $('ticks');
  for (let i = 0; i < 60; i++) {
    const a = (i / 60) * Math.PI * 2, long = i % 5 === 0, r1 = 150, r2 = long ? 160 : 155;
    const l = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    l.setAttribute('x1', Math.cos(a) * r1); l.setAttribute('y1', Math.sin(a) * r1);
    l.setAttribute('x2', Math.cos(a) * r2); l.setAttribute('y2', Math.sin(a) * r2);
    l.setAttribute('stroke-width', long ? 1.6 : 0.8);
    g.appendChild(l);
  }
})();

// ---------------- click / drag / keys ----------------
let down = null, dragged = false;
const stage = $('stage');
const _vb = () => document.getElementById('voices');
stage.addEventListener('pointerdown', (e) => { if (e.button !== 0) return; down = { x: e.screenX, y: e.screenY }; dragged = false; stage.setPointerCapture(e.pointerId); });
stage.addEventListener('pointermove', (e) => {
  if (!down) return;
  const dx = e.screenX - down.x, dy = e.screenY - down.y;
  if (!dragged && Math.hypot(dx, dy) < 5) return;
  dragged = true; J.moveBy(dx, dy); down = { x: e.screenX, y: e.screenY };
});
stage.addEventListener('pointerup', () => {
  if (!down) return; down = null;
  if (dragged) return;
  // click: while talking -> shut up; otherwise end/start the conversation
  if (current || queue.length) { stopAudio(); if (turnOpen) { J.interrupt(); turnOpen = false; } restorePhase(); }
  else if (session) endSession(true);
  else startSession();
});
stage.addEventListener('contextmenu', (e) => { e.preventDefault(); toggleVoices(); });

// ---------------- voice picker ----------------
const vbox = $('voices'), vlist = $('vlist');
$('vclose').addEventListener('click', () => toggleVoices(false));
let previewAudio = null;
async function toggleVoices(show) {
  const open = show ?? vbox.classList.contains('hidden');
  vbox.classList.toggle('hidden', !open);
  $('caption').style.visibility = open ? 'hidden' : '';
  if (open) renderVoices();
}
async function renderVoices() {
  let data;
  try { data = await (await fetch('http://127.0.0.1:8765/voices')).json(); }
  catch { vlist.textContent = 'Speech service is off.'; return; }
  vlist.textContent = '';
  const groups = [['eleven:', 'PREMIUM'], ['kokoro:', 'LOCAL · INSTANT · OFFLINE'], ['edge:', 'MICROSOFT · ONLINE']];
  for (const [prefix, title] of groups) {
    const items = data.voices.filter((v) => v.id.startsWith(prefix));
    if (!items.length) continue;
    const g = document.createElement('div'); g.className = 'vgroup'; g.textContent = title; vlist.appendChild(g);
    for (const v of items) {
      const row = document.createElement('div');
      row.className = 'vrow' + (v.id === data.current ? ' on' : '');
      const n = document.createElement('span'); n.className = 'n'; n.textContent = v.label;
      const d = document.createElement('span'); d.className = 'd'; d.textContent = v.note;
      row.append(n, d);
      row.addEventListener('click', () => pickVoice(v, row));
      vlist.appendChild(row);
    }
  }
}
async function pickVoice(v, row) {
  try { await fetch(`http://127.0.0.1:8765/voice?k=${encodeURIComponent(sttKey)}&set=${encodeURIComponent(v.id)}`); } catch {}
  vlist.querySelectorAll('.vrow').forEach((r) => r.classList.remove('on', 'playing'));
  row.classList.add('on', 'playing');
  if (previewAudio) previewAudio.pause();
  stopAudio();
  const hello = `Hi, I'm ${v.label}. Shall I be your voice from now on?`;
  previewAudio = new Audio(); routeOut(previewAudio); previewAudio.src = ttsUrl(`voice=${encodeURIComponent(v.id)}&text=${encodeURIComponent(hello)}`);
  rememberSpoken(hello);
  previewAudio.onended = () => { row.classList.remove('playing'); lastAudioEnd = Date.now(); };
  previewAudio.play().catch(() => row.classList.remove('playing'));
}
window.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!vbox.classList.contains('hidden')) toggleVoices(false); else endSession(true);
});
setPhase('idle');
