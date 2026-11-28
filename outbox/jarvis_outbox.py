#!/usr/bin/env python3
"""jarvis-outbox — every message Jarvis wants to tell the owner goes through here, so Jarvis stays calm:
it speaks only when it matters, holds things while he's away or in quiet hours, and delivers them
together as one "while you were away" digest when he's back. It also remembers what it already said.

  jarvis-outbox send "title" "body" [--level urgent|ask|speak|fyi]
  jarvis-outbox flush            deliver held messages as one digest (if he's here and it's not quiet hours)
  jarvis-outbox recent [N]       what Jarvis told him lately (sent / held / dropped)
  jarvis-outbox held             what's waiting for him

Levels: urgent = now, out loud (desktop only in quiet hours) · ask = needs his answer: now, spoken if he's here,
held if away · speak = worth saying (job/mission results): spoken if he's here, else held ·
fyi = desktop note only, held if away. The same message twice within 30 min is dropped.
`pa-remind notify` routes here (its --urgent / --speak flags pick the level). Log: ~/.local/state/jarvis/outbox.jsonl
"""
import fcntl, json, os, subprocess, sys, time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

os.umask(0o077)

HOME = Path.home()
LOG = HOME / ".local/state/jarvis/outbox.jsonl"
SENSES = HOME / ".local/state/jarvis/senses/state.json"
TIMETABLE = Path(__file__).resolve().parent.parent / "config/timetable.json"
PA = str(HOME / ".local/bin/pa-remind")
DEDUPE_S = 30 * 60


def now():
    return datetime.now()


@contextmanager
def locked():
    """One process at a time reads-and-rewrites the log (a message arriving during a digest used to get lost)."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(str(LOG) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def entries():
    try:
        return [json.loads(l) for l in LOG.read_text().splitlines() if l.strip()]
    except FileNotFoundError:
        return []


def write_all(es):
    tmp = LOG.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in es[-3000:]))
    tmp.replace(LOG)


def append(e):
    with locked():
        with LOG.open("a") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    try:
        os.chmod(LOG, 0o600)
    except OSError:
        pass


def away():
    try:
        s = json.loads(SENSES.read_text())
    except Exception:
        return False
    if time.time() - s.get("beat", SENSES.stat().st_mtime) > 300:
        return False                     # senses stopped while the screen was locked: don't hold messages forever
    return bool(s.get("away"))


def quiet():
    try:
        a, b = json.loads(TIMETABLE.read_text()).get("quiet_hours", ["22:00", "07:00"])
    except Exception:
        a, b = "22:00", "07:00"
    hm = now().strftime("%H:%M")           # the laptop's local clock (same clock pa-remind uses for quiet hours)
    return (a <= hm < b) if a < b else (hm >= a or hm < b)


def deliver(title, body, speak=False, urgent=False):
    args = [PA, "notify", title, body or " ", "--direct"] + (["--speak"] if speak else []) + (["--urgent"] if urgent else [])
    subprocess.run(args, timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def send(title, body, level):
    t = time.time()
    for e in reversed(entries()[-200:]):
        if t - e["ts"] > DEDUPE_S:
            break
        if e["title"] == title and e["body"] == body and e["state"] != "dropped":
            append({**e, "ts": t, "at": now().isoformat(timespec="seconds"), "state": "dropped"})
            return "dropped (already told him)"
    here, q = not away(), quiet()
    if level == "urgent":
        deliver(title, body, speak=not q, urgent=True); state = "sent"
    elif here and not q:
        deliver(title, body, speak=level in ("ask", "speak")); state = "sent"
    elif level == "ask" and here:            # quiet hours: show it silently, he may still answer
        deliver(title, body); state = "sent"
    else:
        state = "held"
    append({"ts": t, "at": now().isoformat(timespec="seconds"), "title": title, "body": body, "level": level, "state": state})
    return state


def flush():
    if away() or quiet():
        n = sum(e["state"] == "held" for e in entries())
        return f"{n} held (he's away or it's quiet hours)" if n else "nothing held"
    with locked():                           # claim the held messages first, deliver after
        es = entries()
        held = [e for e in es if e["state"] == "held"]
        if not held:
            return "nothing held"
        for e in es:
            if e["state"] == "held":
                e["state"] = "sent-digest"
        write_all(es)
    lines = [f"• {e['title']}" + (f" — {e['body'][:90]}" if e["body"].strip() else "") for e in held[-8:]]
    more = f"\n…and {len(held) - 8} more (jarvis-outbox recent)" if len(held) > 8 else ""
    important = [e for e in held if e["level"] in ("ask", "speak")]
    spoken = (f"While you were away: {len(held)} updates. " + " ".join(e["title"].lstrip("✅🟡🙋🧠⚠️🔔⏰ ") + "." for e in important[:3])) if important else ""
    deliver(f"While you were away ({len(held)})", "\n".join(lines) + more)
    if spoken:
        subprocess.Popen([str(HOME / ".local/bin/jarvis-say"), "--max", "40", spoken], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"delivered {len(held)} as a digest"


def main():
    a = sys.argv[1:]
    cmd = a[0] if a else ""
    if cmd in ("send", "flush") and os.environ.get("JARVIS_SANDBOX"):
        sys.exit("refused: jobs report through their final message, not the outbox")
    if cmd == "send" and len(a) >= 3:
        level = a[a.index("--level") + 1] if "--level" in a else "fyi"
        print(send(a[1], a[2], level if level in ("urgent", "ask", "speak", "fyi") else "fyi"))
    elif cmd == "flush":
        print(flush())
    elif cmd in ("recent", "held"):
        n = int(a[1]) if len(a) > 1 and a[1].isdigit() else 10
        es = [e for e in entries() if cmd == "recent" or e["state"] == "held"][-n:]
        print("\n".join(f"{e['at'][5:16]} [{e['state']}/{e['level']}] {e['title']}" + (f" — {e['body'][:80]}" if e['body'].strip() else "")
                        for e in es) or "nothing")
    else:
        print(__doc__); sys.exit(1)


if __name__ == "__main__":
    main()
