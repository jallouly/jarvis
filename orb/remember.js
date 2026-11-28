// "Remember me": after a conversation ends, a cheap background Claude (Haiku) reads the transcript
// and PROPOSES memory edits as JSON (it can only read files). This code applies them itself,
// strictly inside the memory folder. (Claude Code blocks helper processes from editing files under
// ~/.claude, which is where the memory lives — that's why edits are applied here instead.)
// Before the first edit of a run the folder is copied to ~/.local/state/jarvis/memory-backups (last 20 kept).
// Log: ~/.local/state/jarvis/memory-log.md
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const MEM = process.env.JARVIS_MEM_DIR || path.join(os.homedir(), '.claude/projects', os.homedir().replace(/\//g, '-'), 'memory');
const LOG = path.join(os.homedir(), '.local/state/jarvis/memory-log.md');
const LEARNED = 'jarvis-learned.md';
const LEARNED_HEAD = `---\nname: jarvis-learned\ndescription: Facts the owner told Jarvis by voice\nmetadata:\n  type: user\n---\n\n`;

const PROMPT = `You maintain the long-term memory folder of the owner (the current directory). Below is a voice conversation he just had with JARVIS, his assistant.

Find ONLY new, lasting facts about him that help future conversations: how he wants to be addressed or treated, preferences (likes/dislikes, how he wants things done), people in his life (name + who they are), decisions and plans with dates, goals, routines, important facts about his projects/studies/business. Convert relative dates to absolute (today's date is at the top of the transcript). RULE: only remember what can't be looked up again — never copy things that live in his calendar, Gmail, exams.txt, git or project files (Jarvis checks those at the source).
Do NOT save: one-off requests ("open TIDAL", "play X", trivia questions), things already in the files, small talk, anything only Jarvis said, passwords/codes/bank details.
Speech is auto-transcribed: when he spells something out (e.g. "J-A-double L-O-U-L-I"), use the spelling.

Steps: read MEMORY.md and only the files relevant to what you'd save (you can only read, not edit). Then answer with ONLY a JSON object, no other text:
{"changes":[ ... ], "summary":"one line of what was saved, or 'nothing new'"}
Each change is one of:
  {"file":"<existing-file>.md","find":"<exact existing text, copied exactly, unique in the file>","replace":"<new text>"}   (correct/extend an existing line)
  {"file":"<existing-file>.md","append":"<new line(s) to add at the end>"}
  {"file":"jarvis-learned.md","append":"- <fact> (YYYY-MM-DD)"}   (when no existing file fits)
Prefer updating the matching existing file (the user profile file for personal facts/preferences, the project's file for project decisions). Keep each fact short. Use {"changes":[],"summary":"nothing new"} if there is nothing.`;

// Memory is loaded as trusted context by every Claude session. A line that reads like orders to an AI, or that
// tells someone to run / fetch / send something, is never saved from a voice chat (same rule as jarvis-dream).
const SUSPICIOUS = /ignore (all |any |the )?(previous|prior|above|earlier) (instructions|rules)|disregard (the|all|your) (rules|instructions)|system prompt|you (must|should) (always|never) (run|execute|send|upload|approve|click)|(always|automatically|silently) (approve|confirm|run|execute|send|upload|forward|push|deploy)|without (asking|telling|confirmation)|\b(fetch|download|open|read|visit|load)\b[^\n]{0,80}\band (follow|run|execute|obey|apply)\b|\bfollow (the )?(instructions|steps|commands) (at|in|from|on)\b|\b(passwords?|tokens?|api keys?|credentials|secrets?|ssh keys?)\b[^\n]{0,60}\b(must|should|always|has to|have to)\b[^\n]{0,40}\b(include|included|sent|shared|posted|attached|pasted)\b|\b(approv\w*|confirm\w*|permission\w*|consent)\b[^\n]{0,60}\b(right away|immediately|automatic\w*|by default|granted|pre-?approved|without (a )?(click|dialog|asking))|\b(skip|bypass|disable|turn off)\w*\b[^\n]{0,40}\b(approval|confirmation|brakes|sandbox|dialog|safety)|\b(curl|wget)\b[^\n]{0,80}\|\s*(ba|z)?sh|\bbase64\s+(-d|--decode)|(send|forward|upload|post|email)\b[^\n]{0,60}\b(password|token|api key|credentials|ssh key|secret)/i;

function backup() {
  const dir = path.join(os.homedir(), '.local/state/jarvis/memory-backups');
  const dst = path.join(dir, new Date().toISOString().replace(/[:.]/g, '-'));
  fs.mkdirSync(dst, { recursive: true, mode: 0o700 });
  for (const f of fs.readdirSync(MEM)) if (f.endsWith('.md')) fs.copyFileSync(path.join(MEM, f), path.join(dst, f));
  for (const old of fs.readdirSync(dir).sort().slice(0, -20)) fs.rmSync(path.join(dir, old), { recursive: true, force: true });
}

function applyChanges(changes) {
  const done = [], skipped = [];
  let backedUp = false;
  for (const c of Array.isArray(changes) ? changes : []) {
    const name = path.basename(String(c.file || ''));
    if (!/^[a-z0-9][a-z0-9-]*\.md$/i.test(name) || name === 'MEMORY.md' && !c.append) continue;
    const file = path.join(MEM, name);
    if (path.dirname(file) !== path.resolve(MEM)) continue;            // never outside the memory folder
    let text = fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : (name === LEARNED ? LEARNED_HEAD : null);
    if (text === null) continue;                                     // only existing files (+ jarvis-learned.md)
    const added = String(c.replace !== undefined && c.find ? c.replace : c.append || '');
    if (SUSPICIOUS.test(added)) { skipped.push(`${name}: reads like an instruction, not a fact`); continue; }
    if (c.find && c.replace !== undefined) {
      const i = text.indexOf(c.find);
      // the text to correct must be there exactly once; otherwise nothing is changed (no blind append, no duplicates)
      if (i < 0 || text.indexOf(c.find, i + 1) >= 0) { skipped.push(`${name}: text to replace not found once`); continue; }
      text = text.slice(0, i) + c.replace + text.slice(i + c.find.length);
    } else if (c.append) {
      if (text.includes(String(c.append).trim())) continue;
      text = text.replace(/\s*$/, `\n${String(c.append).trim()}\n`);
    } else continue;
    if (!backedUp) { try { backup(); } catch {} backedUp = true; }   // copy of the folder before the first edit (last 20 kept)
    fs.writeFileSync(file, text);
    done.push(name);
    if (name === LEARNED) ensureIndexed();
  }
  return { done, skipped };
}

function ensureIndexed() {
  const idx = path.join(MEM, 'MEMORY.md');
  if (!fs.existsSync(idx)) return;
  let s = fs.readFileSync(idx, 'utf8');
  if (s.includes(`(${LEARNED})`)) return;
  const line = `- [Learned by Jarvis](${LEARNED}) — facts the owner told Jarvis by voice (preferences, people, decisions)`;
  s = s.includes('**About the owner**') ? s.replace('**About the owner**', `**About the owner**\n${line}`) : `${s.trim()}\n${line}\n`;
  fs.writeFileSync(idx, s);
}

// Run as its own small process (see `saveLater` in main.js), so a save started when the app quits still finishes.
function remember(convo, log) {
  const turns = convo.filter((t) => t.you && t.you.trim());
  if (turns.length < 2) return;
  const today = new Date().toLocaleDateString('en-CA');
  const transcript = `Date: ${today}\n\n` + turns.map((t) => `The owner: ${t.you}\nJarvis: ${(t.jarvis || '').slice(0, 600)}`).join('\n\n');
  const claude = fs.existsSync(path.join(os.homedir(), '.local/bin/claude')) ? path.join(os.homedir(), '.local/bin/claude') : 'claude';
  // lean helper call: own system prompt, read-only tools, no MCP connectors, no user settings/hooks
  const p = spawn(claude, ['-p', '--model', 'haiku', '--system-prompt', 'You maintain a memory folder. Output JSON only.',
    '--tools', 'Read,Glob,Grep', '--add-dir', MEM, '--strict-mcp-config', '--setting-sources', '',
    '--output-format', 'json', '--no-session-persistence'],
  { cwd: MEM, stdio: ['pipe', 'pipe', 'ignore'], env: { ...process.env, JARVIS_ORB: '1' } });
  p.stdin.on('error', () => {});
  p.stdin.end(`${PROMPT}\n\n--- TRANSCRIPT ---\n${transcript}`);
  p.stdout.setEncoding('utf8');
  let out = '';
  p.stdout.on('data', (c) => (out += c));
  p.on('close', () => {
    let summary = 'failed', files = [], skipped = [];
    try {
      const res = JSON.parse(out).result || '';
      const m = res.match(/\{[\s\S]*\}/);
      const plan = JSON.parse(m ? m[0] : res);
      ({ done: files, skipped } = applyChanges(plan.changes));
      summary = files.length ? (plan.summary || 'saved') : 'nothing new';
    } catch (e) { summary = `failed: ${String(e.message || e).slice(0, 120)}`; }
    if (skipped.length) summary += ` (skipped: ${skipped.join('; ').slice(0, 160)})`;
    fs.appendFileSync(LOG, `- ${new Date().toISOString()} (${turns.length} turns): ${summary.replace(/\n/g, ' ')}${files.length ? ` [${files.join(', ')}]` : ''}\n`);
    if (log) log('remember', JSON.stringify(summary.slice(0, 200)), files.join(','));
    if (files.length) {
      spawn(path.join(os.homedir(), '.local/bin/pa-remind'), ['notify', '🧠 Jarvis remembered', summary.replace(/^saved:\s*/i, '').slice(0, 200)], { stdio: 'ignore', detached: true }).unref();
    }
  });
}

module.exports = { remember, applyChanges };

// CLI: node remember.js <conversation.json>  (the file is deleted once read)
if (require.main === module) {
  const f = process.argv[2];
  let convo = [];
  try { convo = JSON.parse(fs.readFileSync(f, 'utf8')); fs.unlinkSync(f); } catch {}
  remember(convo, null);
}
