#!/usr/bin/env python3
"""jarvis-later — Jarvis's timers: follow-ups it sets for itself, and repeating schedules.
Asleep until due (0 credits); when one fires it goes to the outbox, or wakes a worker if it needs thinking.

  jarvis-later add "<when>" "<what>" [--think] [--dir FOLDER] [--every "1 day"|"1 week"|...]
        when: anything `date -d` understands: "17:30", "tomorrow 9am", "thursday 10:00", "in 2 hours", "2026-11-20 08:00"
        --think: when due, start a Claude job (Sonnet) to DO/CHECK it and report (e.g. "check if Sam replied")
        plain:   when due, Jarvis just tells him (reminder)
  jarvis-later list
  jarvis-later cancel <id or words>
  jarvis-later tick                fire what's due (the senses daemon calls this every 30 s)
State: ~/.local/state/jarvis/later.json
"""
import calendar, fcntl, json, os, random, re, subprocess, sys, time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

os.umask(0o077)

HOME = Path.home()
F = HOME / ".local/state/jarvis/later.json"
OUTBOX = str(HOME / ".local/bin/jarvis-outbox")
JOB = str(HOME / ".local/bin/jarvis-job")


@contextmanager
def locked():
    """One process at a time changes later.json (two ticks, or a tick and an add, used to race)."""
    F.parent.mkdir(parents=True, exist_ok=True)
    with open(str(F) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


EVERY = re.compile(r"^\s*(?:every\s+)?(\d+)?\s*(min|minute|hour|day|week|month|year)s?\s*$", re.I)


def step(ts, every):
    """Next time after ts for a repeat like "1 week" / "2 days" / "month" (wall-clock, in local time)."""
    m = EVERY.match(every or "")
    if not m:
        return None
    n, unit = int(m.group(1) or 1), m.group(2).lower()
    if n < 1:
        return None
    d = datetime.fromtimestamp(ts)
    if unit in ("month", "year"):
        months = d.month - 1 + n * (12 if unit == "year" else 1)
        y, mo = d.year + months // 12, months % 12 + 1
        d = d.replace(year=y, month=mo, day=min(d.day, calendar.monthrange(y, mo)[1]))
    else:
        d += timedelta(**{{"min": "minutes", "minute": "minutes", "hour": "hours", "day": "days", "week": "weeks"}[unit]: n})
    return int(d.timestamp())


def load():
    try:
        return json.loads(F.read_text())
    except Exception:
        return []


def save(items):
    F.parent.mkdir(parents=True, exist_ok=True)
    tmp = F.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False))
    tmp.replace(F)


def parse_when(s):
    s2 = re.sub(r"^in\s+", "", s.strip(), flags=re.I)        # "in 2 hours" -> "2 hours" (date -d style)
    for cand in (s, s2 if s2 != s else None):
        if not cand:
            continue
        p = subprocess.run(["date", "-d", cand, "+%s"], capture_output=True, text=True)
        if p.returncode == 0:
            ts = int(p.stdout.strip())
            if ts < time.time() - 60:
                if re.fullmatch(r"\d{1,2}(:\d\d)?\s*(am|pm)?", cand.strip(), re.I):
                    ts += 86400                                  # "9am" already passed today -> tomorrow
                elif re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)", cand, re.I) and not re.search(r"\d{4}|last|ago", cand, re.I):
                    ts += 7 * 86400                              # "monday 08:00" said on Monday evening -> next week
                else:
                    sys.exit(f"'{s}' is in the past ({human(ts)})")
            return ts
    sys.exit(f"can't understand the time '{s}' (try 'tomorrow 9am', 'thursday 10:00', 'in 2 hours')")


def human(ts):
    return datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M")


def cmd_add(a):
    think = "--think" in a
    dirp, every = None, None
    rest = []
    i = 0
    while i < len(a):
        if a[i] == "--dir": dirp = a[i + 1]; i += 2; continue
        if a[i] == "--every": every = a[i + 1]; i += 2; continue
        if a[i] != "--think": rest.append(a[i])
        i += 1
    if len(rest) < 2:
        sys.exit('usage: jarvis-later add "<when>" "<what>" [--think] [--every "1 day"]')
    ts = parse_when(rest[0])
    if every and step(ts, every) is None:
        sys.exit(f"can't understand the repeat '{every}' (try '1 day', '2 hours', '1 week', '1 month')")
    with locked():
        items = load()
        iid = next(i for i in (f"t{random.randrange(10000, 99999)}" for _ in range(999)) if i not in {x["id"] for x in items})
        items.append({"id": iid, "due": ts, "what": " ".join(rest[1:]), "think": think, "dir": dirp, "every": every,
                      "created": datetime.now().isoformat(timespec="seconds")})
        save(items)
    print(f"ok — {'I will check' if think else 'reminder'} {human(ts)}: {' '.join(rest[1:])}" + (f" (every {every})" if every else "") + f"  id={iid}")


def cmd_list(_a):
    items = sorted(load(), key=lambda x: x["due"])
    print("\n".join(f"{x['id']}  {human(x['due'])}  {'[check] ' if x['think'] else ''}{x['what']}" + (f"  (every {x['every']})" if x.get("every") else "")
                    for x in items) or "no timers")


def cmd_cancel(a):
    q = " ".join(a).lower().strip()
    if not q:
        sys.exit("which timer? give its id or some words of it (jarvis-later list)")
    with locked():
        items = load()
        hit = [x for x in items if x["id"] == q] or [x for x in items if q in x["what"].lower()]
        if not hit:
            sys.exit("no timer matches")
        if len(hit) > 1:
            sys.exit("several timers match — use the id:\n" + "\n".join(f"  {x['id']}  {human(x['due'])}  {x['what']}" for x in hit))
        save([x for x in items if x is not hit[0]])
    print(f"cancelled: {hit[0]['what']}")


def cmd_tick(_a):
    with locked():                                # claim what's due first, then fire it outside the lock
        items, now, keep, due = load(), time.time(), [], []
        for x in items:
            if x["due"] > now:
                keep.append(x); continue
            due.append(x)
            if x.get("every"):
                nxt = step(x["due"], x["every"])
                while nxt is not None and nxt <= now:        # laptop was off: skip the missed ones, keep the rhythm
                    nxt = step(nxt, x["every"])
                if nxt is not None:
                    keep.append({**x, "due": nxt})
        if due:
            save(keep)
    for x in due:
        if x["think"]:
            args = [JOB, "start", "--name", ("check: " + x["what"])[:40], "--worker", "claude"]
            if x.get("dir"): args += ["--dir", x["dir"]]
            subprocess.run(args + [f"A follow-up Jarvis scheduled for itself is due now: {x['what']}\n"
                                   "Check it (read-only unless the task clearly says to do something safe), then say in 1–2 sentences "
                                   "what you found and whether the owner needs to act."], capture_output=True)
        else:
            subprocess.run([OUTBOX, "send", "⏰ Reminder", x["what"], "--level", "speak"], capture_output=True)
    print(f"fired {len(due)}")


def main():
    a = sys.argv[1:]
    fn = {"add": cmd_add, "list": cmd_list, "cancel": cmd_cancel, "tick": cmd_tick}.get(a[0] if a else "")
    if fn in (cmd_add, cmd_cancel) and (os.environ.get("JARVIS_SANDBOX") or os.environ.get("JARVIS_WORK_DIR")):
        sys.exit("refused: a job can't set or cancel the owner's timers")
    if not fn:
        print(__doc__); sys.exit(1)
    fn(a[1:])


if __name__ == "__main__":
    main()
