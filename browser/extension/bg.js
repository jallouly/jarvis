// Jarvis Senses — Brave extension. Sends tab/download events to Jarvis and runs page commands.
// Talks ONLY to ws://127.0.0.1:JARVIS_PORT with the secret token from config.js (generated, git-ignored).
importScripts('config.js');

let ws = null;
const send = (o) => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };

function connect() {
  if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
  try { ws = new WebSocket(`ws://127.0.0.1:${JARVIS_PORT}/ws?t=${JARVIS_TOKEN}`); } catch { return; }
  ws.onopen = () => activeTab().then((t) => t && send({ ev: 'tab.active', title: t.title, url: t.url }));
  ws.onmessage = (m) => handle(JSON.parse(m.data));
  ws.onclose = () => { ws = null; setTimeout(connect, 3000); };
  ws.onerror = () => {};
}
// keep the service worker alive (WebSocket traffic extends its life) + reconnect if it was killed
setInterval(() => send({ ev: 'ping' }), 20000);
chrome.alarms.create('jarvis-keepalive', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();

// Brave stops this background worker whenever it is idle, which used to wipe these two. They now live in
// chrome.storage.session (kept until Brave closes), so commands never drift to his own tab after a restart.
let opened = new Set();     // tabs Jarvis opened — the only ones it may close
let workTab = null;         // the tab Jarvis is working in (set by open/tab); commands never drift to his tab
const restored = chrome.storage.session.get(['opened', 'workTab']).then((v) => {
  opened = new Set(v.opened || []); workTab = v.workTab ?? null;
}).catch(() => {});
const remember = () => chrome.storage.session.set({ opened: [...opened], workTab }).catch(() => {});
chrome.tabs.onRemoved.addListener(async (id) => {
  await restored;
  if (opened.delete(id) | (workTab === id)) { if (workTab === id) workTab = null; remember(); }
});
const activeTab = async () => (await chrome.tabs.query({ active: true, lastFocusedWindow: true }))[0];

// ---------------- events (at the source: before/without anything on screen) ----------------
chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  const t = await chrome.tabs.get(tabId).catch(() => null);
  if (t && !t.incognito) send({ ev: 'tab.active', title: t.title || '', url: t.url || '' });
});
chrome.tabs.onUpdated.addListener((id, info, t) => {
  if (info.status === 'complete' && t.active && !t.incognito) send({ ev: 'page.load', title: t.title || '', url: t.url || '' });
});
chrome.downloads.onCreated.addListener((d) => send({ ev: 'download.start', url: (d.finalUrl || d.url || '').slice(0, 300), mime: d.mime || '' }));
chrome.downloads.onChanged.addListener(async (d) => {
  if (!d.state) return;
  const [it] = await chrome.downloads.search({ id: d.id });
  if (!it) return;
  if (d.state.current === 'complete') send({ ev: 'download.done', name: it.filename.split('/').pop(), path: it.filename, size_kb: Math.round((it.fileSize || 0) / 1024) });
  if (d.state.current === 'interrupted') send({ ev: 'download.failed', name: (it.filename || '').split('/').pop(), error: it.error || '' });
});

// ---------------- page functions (run inside the page) ----------------
function pageRead(textMax) {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const labelOf = (el) => {
    const id = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    return (el.getAttribute('aria-label') || (id && id.innerText) || el.innerText ||
      el.value && el.type !== 'password' && !el.hasAttribute('data-jarvis-secret') && !/^(input|textarea)$/i.test(el.tagName) && el.value ||
      el.placeholder || el.title || el.alt || el.name || (el.href || '')).replace(/\s+/g, ' ').trim().slice(0, 120);
  };
  document.querySelectorAll('[data-jarvis-n]').forEach((e) => e.removeAttribute('data-jarvis-n'));
  const sel = 'a[href], button, input:not([type=hidden]), textarea, select, [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [contenteditable=true], summary';
  const items = [];
  for (const el of document.querySelectorAll(sel)) {
    if (items.length >= 200 || !vis(el)) continue;
    const n = items.length + 1;
    el.setAttribute('data-jarvis-n', n);
    const tag = el.tagName.toLowerCase();
    const kind = tag === 'a' ? 'link' : tag === 'select' ? 'select' : (tag === 'input' || tag === 'textarea' || el.isContentEditable) ? 'field' : 'button';
    const type = tag === 'input' ? (el.type || 'text') : '';
    // secret = password / card / code / key fields. Checked by type, autocomplete, name, id and label, and it sticks:
    // a password shown with "show password" (type=text) is still never read.
    const lbl = labelOf(el) || '';
    const isInput = tag === 'input' || tag === 'textarea';       // only things one types into can be secret fields
    const secret = isInput && (type === 'password' || el.hasAttribute('data-jarvis-secret') ||
      /cc-|one-time-code|password/.test(el.autocomplete || '') ||
      /pass(word|code|phrase)|passwd|pwd|secret|token|api[-_ ]?key|\botp\b|\b2fa\b|cvv|cvc|card.?(num|no)|iban|\bpin\b|\bssn\b|mot de passe|كلمة/i.test(`${el.name} ${el.id} ${lbl}`));
    if (secret) el.setAttribute('data-jarvis-secret', '1');
    items.push({ n, kind, type: secret && type !== 'password' ? 'secret' : type, label: lbl || '(no label)',
      value: kind === 'field' && !secret && el.value ? String(el.value).slice(0, 60) : (kind === 'select' ? el.options[el.selectedIndex]?.text || '' : '') });
  }
  const text = (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n').slice(0, textMax);
  return { title: document.title, url: location.href, items, text };
}

function pageClick(n, confirmed) {
  const el = document.querySelector(`[data-jarvis-n="${n}"]`);
  if (!el) return { ok: false, out: `item ${n} not found — run page again (the page changed)` };
  const label = (el.getAttribute('aria-label') || el.innerText || el.value || el.title || '').replace(/\s+/g, ' ').trim();
  // Words that mean "this click sends, pays, deletes or commits to something" (en / fr / ar). Matched as whole
  // words with Unicode-aware edges (\b does not work for Arabic letters).
  const WORDS = 'send|post|publish|submit|buy|buy now|pay|pay now|purchase|place order|order now|checkout|check out|book now|reserve|' +
    'delete|remove|erase|confirm|transfer|withdraw|donate|sign ?up|register|subscribe|unsubscribe|accept|agree|apply|save changes|' +
    'log ?out|sign ?out|deactivate|cancel (subscription|order|booking)|' +
    'reply|reply all|share|comment|tweet|retweet|repost|upload|save|update|create|add to cart|add to basket|add to bag|' +
    'invite|follow|like|vote|mark as paid|ok|okay|yes|done|finish|complete|' +
    'envoyer|publier|payer|acheter|commander|réserver|supprimer|effacer|confirmer|valider|accepter|s\'inscrire|se désabonner|enregistrer|' +
    'répondre|partager|commenter|téléverser|mettre à jour|créer|ajouter au panier|oui|terminer|' +
    'إرسال|ارسال|نشر|ادفع|الدفع|شراء|اشتري|حذف|إزالة|تأكيد|تاكيد|موافق|أوافق|اشترك|إلغاء الاشتراك|حجز|تسجيل|' +
    'رد|الرد|مشاركة|شارك|تعليق|رفع|حفظ|تحديث|إنشاء|أضف إلى السلة|نعم|حسنا|حسناً|تم';
  const DANGER = new RegExp(`(?<![\\p{L}\\p{N}])(${WORDS})(?![\\p{L}\\p{N}])`, 'iu');
  const NEXT = /(?<![\p{L}\p{N}])(continue|next|proceed|suivant|continuer|التالي|متابعة|استمرار)(?![\p{L}\p{N}])/iu;
  // inside a dialog the rule is flipped: every button asks first, except the ones that clearly back out
  const SAFE = /^(cancel|close|no|not now|back|dismiss|skip|later|maybe later|annuler|fermer|non|retour|plus tard|إلغاء|الغاء|إغلاق|اغلاق|لا|رجوع|لاحقا|لاحقاً|×|x|✕)$/iu;
  const inDialog = !!el.closest('dialog, [role=dialog], [role=alertdialog], [aria-modal=true]');
  const isSubmit = (el.type === 'submit') || (el.tagName === 'BUTTON' && el.form && el.type !== 'button');
  const loginForm = isSubmit && el.form && el.form.querySelector('input[type=password], [data-jarvis-secret]');
  // a long link text that merely contains such a word ("Read our latest blog post") is navigation, not an action
  const plainLink = el.tagName === 'A' && label.split(' ').length > 4;
  const stepSubmit = isSubmit && NEXT.test(label) && el.form && el.form.querySelectorAll('input:not([type=hidden]):not([type=search]), textarea, select').length > 1;
  const dialogAction = inDialog && el.tagName !== 'A' && !SAFE.test(label);
  if (!confirmed && ((DANGER.test(label) && !plainLink) || loginForm || stepSubmit || dialogAction))
    return { ok: false, out: `NEEDS_CONFIRMATION: item ${n} "${label.slice(0, 60)}" looks like a final send/submit/buy/delete action. Ask the owner; only after his approval use --confirmed.` };
  el.scrollIntoView({ block: 'center' });
  el.click();
  return { ok: true, out: `clicked ${n} "${label.slice(0, 60)}"` };
}

function pageFill(n, value) {
  const el = document.querySelector(`[data-jarvis-n="${n}"]`);
  if (!el) return { ok: false, out: `item ${n} not found — run page again` };
  const ac = el.autocomplete || '';
  if (el.type === 'password' || el.hasAttribute('data-jarvis-secret') || /cc-|one-time-code|new-password|current-password/.test(ac) ||
      /pass(word|code)?|pwd|card|cvv|cvc|iban|otp|2fa|secret|token|api[-_ ]?key/i.test(el.name + ' ' + el.id))
    return { ok: false, out: 'BLOCKED: password / card / code field — the owner must type this himself.' };
  el.focus();
  if (el.isContentEditable) { document.execCommand('selectAll'); document.execCommand('insertText', false, value); }
  else if (el.tagName === 'SELECT') {
    const o = [...el.options].find((o) => o.text.trim().toLowerCase() === value.toLowerCase() || o.value === value);
    if (!o) return { ok: false, out: 'no such option: ' + [...el.options].map((o) => o.text.trim()).join(' | ').slice(0, 300) };
    el.value = o.value;
  } else {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);     // works with React/Vue inputs too
  }
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true, out: `filled ${n}` };
}

// Would pressing Enter right now submit something final? (asked by jarvis-hands before it presses Enter)
function pageEnterCheck() {
  if (!document.hasFocus()) return { danger: '' };            // the keyboard is not in this page
  const el = document.activeElement;
  const form = el && el.form;
  if (!form || el.tagName === 'TEXTAREA') return { danger: '' };
  if (form.querySelector('input[type=password], [data-jarvis-secret]')) return { danger: 'submit a login / password form' };
  if (form.getAttribute('role') === 'search' || el.type === 'search' || /^(q|query|search|s|k)$/i.test(el.name || '')) return { danger: '' };
  const fields = form.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select').length;
  const btn = form.querySelector('button[type=submit], input[type=submit], button:not([type])');
  const label = btn ? (btn.getAttribute('aria-label') || btn.innerText || btn.value || '').replace(/\s+/g, ' ').trim() : '';
  const SEND = /(?<![\p{L}\p{N}])(send|post|publish|submit|buy|pay|purchase|order|checkout|book|delete|remove|confirm|transfer|sign ?up|register|subscribe|apply|reply|share|comment|tweet|upload|save|update|create|add to cart|envoyer|publier|payer|acheter|supprimer|confirmer|valider|répondre|partager|commenter|enregistrer|إرسال|ارسال|نشر|ادفع|شراء|حذف|تأكيد|رد|مشاركة|تعليق|حفظ)(?![\p{L}\p{N}])/iu;
  if (SEND.test(label)) return { danger: `press "${label.slice(0, 40)}" (submit this form)` };
  if (fields > 1 || form.querySelector('textarea, [contenteditable=true]')) return { danger: 'submit this form' };
  return { danger: '' };
}

// ---------------- commands from Jarvis ----------------
async function run(tabId, func, args) {
  const [r] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  if (r.result == null) throw new Error('the page script failed (page changed? run page again)');
  return r.result;
}
function waitLoad(tabId, ms = 20000) {
  return new Promise((res) => {
    const done = () => { chrome.tabs.onUpdated.removeListener(l); clearTimeout(to); res(); };
    const l = (id, info) => { if (id === tabId && info.status === 'complete') done(); };
    const to = setTimeout(done, ms);
    chrome.tabs.onUpdated.addListener(l);
  });
}

async function handle(m) {
  if (!m || !m.id) return;
  const reply = (ok, out, tab) => send({ re: m.id, ok, out, tab });
  try {
    await restored;
    const a = m.args || {};
    let t;
    if (Number.isInteger(a.tab)) {                 // a sandboxed job's own tab (chosen and checked by the bridge)
      t = await chrome.tabs.get(a.tab).catch(() => null);
      if (!t) return reply(false, 'that tab is gone');
    } else {
      t = workTab ? await chrome.tabs.get(workTab).catch(() => null) : null;
      if (!t) { workTab = null; t = await activeTab(); }
    }
    switch (m.cmd) {
      case 'enter-check': {                        // always about the tab he (or the hands) is really in
        const at = await activeTab();
        if (!at) return reply(true, { danger: '' });
        return reply(true, await run(at.id, pageEnterCheck, []).catch(() => ({ danger: '' })));
      }
      case 'tabs': {
        const tabs = await chrome.tabs.query({});
        return reply(true, tabs.filter((x) => !x.incognito).map((x) => ({ id: x.id, title: x.title || '', url: x.url || '', active: x.active && x.windowId === t?.windowId })));
      }
      case 'page': return reply(true, { ...(await run(t.id, pageRead, [a.text ?? 3000])), tab: t.id });
      case 'open': {
        if (!/^(https?:\/\/|about:blank$)/i.test(a.url || '')) return reply(false, 'BLOCKED: only web addresses (http/https) can be opened');
        const tab = a.new || !t ? await chrome.tabs.create({ url: a.url, active: !a.background }) : await chrome.tabs.update(t.id, { url: a.url });
        if (a.new || !t) opened.add(tab.id);
        if (!a.background) workTab = tab.id;
        remember();
        await waitLoad(tab.id);
        const nt = await chrome.tabs.get(tab.id);
        return reply(true, `opened: ${nt.title} (${nt.url}) [tab ${tab.id}]`, tab.id);
      }
      case 'tab': {
        const tab = await chrome.tabs.update(a.id, { active: true });
        workTab = tab.id; remember();
        await chrome.windows.update(tab.windowId, { focused: true });
        return reply(true, `switched to ${tab.title}`);
      }
      case 'click':
      case 'fill':
        if (a.label) {                                   // by label (stable for recipes): find the item first
          const pg = await run(t.id, pageRead, [0]);
          const want = a.label.toLowerCase().trim();
          const pool = m.cmd === 'fill' ? pg.items.filter((x) => x.kind === 'field' || x.kind === 'select') : pg.items;
          const hit = pool.find((x) => x.label.toLowerCase() === want) || pool.find((x) => x.label.toLowerCase().includes(want));
          if (!hit) return reply(false, `no item labelled "${a.label}" on ${pg.url}`);
          a.n = hit.n;
        }
        if (m.cmd === 'fill') { const r = await run(t.id, pageFill, [a.n, String(a.value)]); return reply(r.ok, r.out); }
      // falls through to the click below
      case 'click-n': {
        // if the click starts a page load, wait for it to finish so the next `page` sees the new page
        let navigating = false;
        const l = (id, info) => { if (id === t.id && info.status === 'loading') navigating = true; };
        chrome.tabs.onUpdated.addListener(l);
        const r = await run(t.id, pageClick, [a.n, !!a.confirmed]);
        await new Promise((s) => setTimeout(s, 700));
        chrome.tabs.onUpdated.removeListener(l);
        if (navigating && (await chrome.tabs.get(t.id)).status !== 'complete') await waitLoad(t.id, 15000);
        return reply(r.ok, r.out + (navigating ? ' (new page loaded)' : ''));
      }
      case 'close': {
        const id = a.id || t.id;
        if (!opened.has(id)) return reply(false, 'BLOCKED: Jarvis only closes tabs it opened itself.');
        await chrome.tabs.remove(id); opened.delete(id); if (workTab === id) workTab = null; remember(); return reply(true, 'closed');
      }
      case 'reload': reply(true, 'reloading extension'); setTimeout(() => chrome.runtime.reload(), 200); return;
      case 'back': await chrome.tabs.goBack(t.id); await waitLoad(t.id, 8000); return reply(true, 'went back');
      default: return reply(false, 'unknown command ' + m.cmd);
    }
  } catch (e) {
    reply(false, String(e && e.message || e).replace('Cannot access', 'Brave blocks scripts on this page (internal/store page):'));
  }
}
