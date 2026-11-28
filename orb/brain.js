// Brain: one long-running headless Claude Code process (stream-json in/out).
// Kept warm between questions -> no CLI startup per question, and the conversation continues.
// Emits: 'delta'(text), 'tool'(name), 'result'({text, isError, error}), 'exit'(code).
// interrupt(): stops the answer in progress; its leftover output is dropped.
const { spawn } = require('child_process');
const { EventEmitter } = require('events');

class Brain extends EventEmitter {
  constructor(opts) {
    super();
    this.opts = opts; // { claude, cwd, model, persona, allowed, denied, env }
    this.proc = null;
    this.pending = 0; // questions sent without a result yet
    this.skip = 0;    // results still to drop (interrupted turns)
    this.text = '';
  }

  start() {
    if (this.proc) return;
    const o = this.opts;
    const args = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
      '--verbose', '--include-partial-messages', '--model', o.model,
      '--append-system-prompt', o.persona,
      '--allowedTools', ...o.allowed, '--disallowedTools', ...o.denied];
    const resume = this.fresh ? null : (o.getResumeId && o.getResumeId());
    this.fresh = false;
    if (resume) args.push('--resume', resume);   // continue today's conversation
    const p = spawn(o.claude, args, { cwd: o.cwd, stdio: ['pipe', 'pipe', 'pipe'], env: o.env });
    this.proc = p; this.pending = 0; this.skip = 0; this.text = '';
    const startedAt = Date.now(); let gotEvent = false;
    // decode as UTF-8 text: an Arabic/French letter split across two chunks must not turn into "��"
    p.stdout.setEncoding('utf8'); p.stderr.setEncoding('utf8');
    let buf = '', err = '';
    p.stdout.on('data', (chunk) => {
      buf += chunk;
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i); buf = buf.slice(i + 1);
        let e; try { e = JSON.parse(line); } catch { continue; }
        gotEvent = true; this.fails = 0;
        this._onEvent(e);
      }
    });
    p.stderr.on('data', (c) => { err = (err + c).slice(-800); });
    p.on('close', (code) => {
      if (this.proc !== p) return;
      this.proc = null;
      if (this.pending > this.skip) this.emit('result', { text: this.text.trim(), isError: true, error: err.trim() || `claude exited (${code})` });
      this.pending = 0; this.skip = 0;
      this.emit('exit', code);
      // stay warm: respawn if it died — but back off when it dies at once (1 s, 2 s, 4 s … 60 s), and if the
      // session it tried to resume is the reason, give up on that session and start a fresh one
      const quick = !gotEvent && Date.now() - startedAt < 8000;
      this.fails = quick ? (this.fails || 0) + 1 : 0;
      if (quick && resume && this.fails >= 2) { this.fresh = true; this.emit('resume-failed', resume); }
      const wait = Math.min(60000, 1000 * 2 ** Math.min(this.fails, 6));
      this.respawn = setTimeout(() => this.start(), wait);
    });
    p.stdin.on('error', () => {});
  }

  _onEvent(e) {
    if (e.session_id && e.session_id !== this.sessionId) { this.sessionId = e.session_id; this.emit('session', e.session_id); }
    const dropping = this.skip > 0;
    if (e.type === 'stream_event') {
      if (dropping) return;
      const ev = e.event || {};
      if (ev.type === 'message_start' && ev.message?.usage) {          // how full the context is right now
        const u = ev.message.usage;
        this.ctxTokens = (u.input_tokens || 0) + (u.cache_read_input_tokens || 0) + (u.cache_creation_input_tokens || 0);
      }
      if (ev.type === 'content_block_start' && ev.content_block?.type === 'tool_use') this.emit('tool', ev.content_block.name);
      if (ev.type === 'message_start' && this.text && !/\s$/.test(this.text)) {
        this.text += '\n'; this.emit('delta', '\n'); // new message after a tool call: keep sentences apart
      }
      if (ev.type === 'content_block_delta' && ev.delta?.type === 'text_delta') {
        this.text += ev.delta.text;
        this.emit('delta', ev.delta.text);
      }
    } else if (e.type === 'result') {
      this.pending = Math.max(0, this.pending - 1);
      if (dropping) { this.skip--; this.text = ''; return; }
      const text = (this.text || e.result || '').trim();
      this.text = '';
      this.emit('result', { text, isError: !!e.is_error && !text, error: e.subtype });
    }
  }

  ask(content) {
    clearTimeout(this.respawn);
    this.start();
    this.pending++;
    this.text = '';
    this.proc.stdin.write(JSON.stringify({ type: 'user', message: { role: 'user', content } }) + '\n');
  }

  interrupt() {
    if (!this.proc || this.pending <= this.skip) return;
    this.skip++;
    this.text = '';
    this.proc.stdin.write(JSON.stringify({ type: 'control_request', request_id: `int-${Date.now()}`, request: { subtype: 'interrupt' } }) + '\n');
  }

  stop() {
    clearTimeout(this.respawn);
    const p = this.proc; this.proc = null;
    if (p) { try { p.kill(); } catch {} }
    this.pending = 0; this.skip = 0;
  }

  restart(fresh = true) { this.stop(); this.sessionId = null; this.ctxTokens = 0; this.fresh = fresh; this.start(); }
}

// Splitter: turns streamed text into speakable sentences as soon as each one is complete.
// The first piece may break at a comma so Jarvis starts talking sooner.
class Splitter extends EventEmitter {
  constructor() { super(); this.reset(); }
  reset() { this.pending = ''; this.n = 0; }
  feed(text) {
    this.pending += text;
    const re = this.n === 0 ? /[.!?…,:;](?=\s)|\n+/g : /[.!?…](?=\s)|\n+/g;
    let m, cut = -1;
    while ((m = re.exec(this.pending))) {
      const end = m.index + m[0].length;
      const piece = this.pending.slice(0, end).trim();
      if (/\b(?:a|p)\.m\.$|\b(?:e\.g|i\.e|Dr|Mr|Mrs|vs|St)\.$/i.test(piece)) continue;
      if (piece.length >= (this.n === 0 ? 14 : 28)) { cut = end; if (this.n === 0) break; }
    }
    if (cut > 0) { this._emit(this.pending.slice(0, cut)); this.pending = this.pending.slice(cut); if (this.n === 1) this.feed(''); }
  }
  finish() { this._emit(this.pending); this.pending = ''; }
  _emit(s) {
    s = s.trim();
    if (!s || !/[\p{L}\p{N}]/u.test(s)) return;
    this.n++;
    this.emit('sentence', s);
  }
}

module.exports = { Brain, Splitter };
