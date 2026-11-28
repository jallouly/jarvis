// Safe bridge between the orb UI (renderer) and the main process.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('jarvis', {
  handsActive: () => ipcRenderer.invoke('hands-active'),
  handsStop: () => ipcRenderer.invoke('hands-stop'),
  sttToken: () => ipcRenderer.invoke('stt-token'),
  transcribe: (buf, mime) => ipcRenderer.invoke('transcribe', buf, mime || 'audio/webm'),
  ask: (text) => ipcRenderer.invoke('ask', String(text || '')),
  stopSpeaking: () => ipcRenderer.invoke('stop-speaking'),
  interrupt: () => ipcRenderer.invoke('interrupt'),
  newConversation: () => ipcRenderer.invoke('new-conversation'),
  moveBy: (dx, dy) => ipcRenderer.send('move-by', dx | 0, dy | 0),
  quit: () => ipcRenderer.invoke('quit'),
  openHud: (listen) => ipcRenderer.invoke('open-hud', listen),
  hide: () => ipcRenderer.invoke('hide'),
  onEvent: (cb) => ipcRenderer.on('jarvis-event', (_e, evt) => cb(evt)),
});
