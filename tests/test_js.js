// Orb voice commands, the browser danger-word check, and UTF-8 stream decoding (audit B9, A8).
const fs = require('fs'), path = require('path');
const R = path.resolve(__dirname, '..');
const core = fs.readFileSync(path.join(R, 'orb/core/core.js'), 'utf8');
const bg = fs.readFileSync(path.join(R, 'browser/extension/bg.js'), 'utf8');
const STOP = eval(core.match(/const STOP = (\/.*\/);/)[1]);
const BYE = eval(core.match(/const BYE = (\/.*\/);/)[1]);
const WORDS = eval('(' + bg.match(/const WORDS = ([\s\S]*?);\n/)[1] + ')');
const DANGER = new RegExp(`(?<![\\p{L}\\p{N}])(${WORDS})(?![\\p{L}\\p{N}])`, 'iu');
let fails = 0;
const check = (label, ok) => { if (!ok) fails++; console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}`); };
const norm = (s) => s.toLowerCase().replace(/[^\p{L}\p{N}\s']/gu, ' ').split(/\s+/).filter(Boolean).join(' ');
const local = (said) => { const n = norm(said), nw = n.split(' ').length; return (nw <= 7 && BYE.test(n)) || (nw <= 6 && STOP.test(n)); };

for (const s of ['stop the music', 'stop the mission', 'stop the job', 'pause the music', 'good enough thanks', 'is that all for today', 'stop the timer for monday'])
  check(`"${s}" goes to Claude`, !local(s));
for (const s of ['stop', 'ok stop', 'Jarvis, stop.', 'stop talking', 'shut up', 'enough', "that's enough", 'goodbye', 'ok bye jarvis'])
  check(`"${s}" is handled locally`, local(s));
for (const l of ['Send', 'Envoyer', 'إرسال', 'ادفع الآن', 'حذف', 'Confirmer', 'Unsubscribe', 'Save changes', 'Apply', 'Book now', 'Pay now', 'تأكيد'])
  check(`button "${l}" needs confirmation`, DANGER.test(l));
// recheck finding 8: public and final actions, and dialog answers
for (const l of ['Reply', 'Share', 'Comment', 'Tweet', 'Upload', 'Save', 'Update', 'Create', 'Add to cart', 'OK', 'Yes', 'Done',
                 'Répondre', 'Partager', 'Oui', 'رد', 'مشاركة', 'حفظ', 'نعم'])
  check(`button "${l}" needs confirmation`, DANGER.test(l));
const SAFE = eval(bg.match(/const SAFE = (\/.*\/iu);/)[1]);
for (const l of ['Cancel', 'Close', 'Not now', 'Annuler', 'إلغاء']) check(`dialog button "${l}" backs out freely`, SAFE.test(l));
for (const l of ['Continue', 'Got it', 'Allow']) check(`dialog button "${l}" asks first`, !SAFE.test(l));
check('buttons inside a dialog ask first', /dialogAction = inDialog && el\.tagName !== 'A' && !SAFE\.test\(label\)/.test(bg));
for (const l of ['Postpone', 'Compose', 'Search', 'Home', 'Removal items archive', 'Updates', 'Shared with me', 'Okayama'])
  check(`button "${l}" is free`, !DANGER.test(l));

// brain.js decoding: with setEncoding('utf8') a character split across chunks survives
const { StringDecoder } = require('string_decoder');
const line = Buffer.from(JSON.stringify({ text: 'مرحبا يا جلولي، كل شيء جاهز — très bien' }) + '\n');
let bad = 0;
for (let cut = 1; cut < line.length; cut++) {
  const d = new StringDecoder('utf8');                       // what stream.setEncoding('utf8') uses
  if ((d.write(line.subarray(0, cut)) + d.write(line.subarray(cut))).includes('�')) bad++;
}
check('UTF-8 split across chunks is never corrupted', bad === 0);
check('brain.js decodes stdout as UTF-8', /p\.stdout\.setEncoding\('utf8'\)/.test(fs.readFileSync(path.join(R, 'orb/brain.js'), 'utf8')));
console.log(`\n${fails} failure(s)`);
process.exit(fails ? 1 : 0);
