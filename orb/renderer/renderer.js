// The corner dot: a launcher for the Jarvis orb. Click = open the orb, drag = move the dot,
// colour = what Jarvis is doing (idle / thinking / speaking). All talking happens in orb/core.
'use strict';
const orbEl = document.getElementById('orb');
let state = 'idle', errorTimer = null;

function setState(s) {
  state = s;
  orbEl.className = s;
  clearTimeout(errorTimer);
  if (s === 'error') errorTimer = setTimeout(() => { if (state === 'error') setState('idle'); }, 2000);
}

// drag + click (no -webkit-app-region: it would swallow the click)
let down = false, dragged = false, startX = 0, startY = 0, lastX = 0, lastY = 0;
orbEl.addEventListener('pointerdown', (e) => {
  if (e.button !== 0) return;
  down = true; dragged = false;
  startX = lastX = e.screenX; startY = lastY = e.screenY;
  orbEl.setPointerCapture(e.pointerId);
});
orbEl.addEventListener('pointermove', (e) => {
  if (!down) return;
  if (!dragged && Math.hypot(e.screenX - startX, e.screenY - startY) > 4) dragged = true;
  if (!dragged) return;
  const dx = e.screenX - lastX, dy = e.screenY - lastY;
  lastX = e.screenX; lastY = e.screenY;
  if (dx || dy) window.jarvis.moveBy(dx, dy);
});
const release = (e) => { down = false; try { orbEl.releasePointerCapture(e.pointerId); } catch (_) {} };
orbEl.addEventListener('pointerup', (e) => {
  if (!down) return;
  release(e);
  if (dragged) return;
  if (state === 'speaking') window.jarvis.stopSpeaking(); else window.jarvis.openHud(true);
});
orbEl.addEventListener('pointercancel', (e) => { release(e); dragged = false; });
orbEl.addEventListener('contextmenu', (e) => e.preventDefault());

window.jarvis.onEvent((evt) => {
  if (!evt) return;
  if (evt.type === 'status') setState('thinking');
  else if (evt.type === 'speaking') setState(evt.on ? 'speaking' : 'idle');
  else if (evt.type === 'error') setState('error');
  else if (evt.type === 'done') setState('idle');
});
setState('idle');
