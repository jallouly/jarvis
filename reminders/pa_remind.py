#!/usr/bin/env python3
"""pa-remind — the owner's deadline + class reminders. Zero AI credits.

  pa-remind run        check now, send due pings (systemd timer runs this every 5 min)
  pa-remind status     compact list: upcoming deadlines + next classes (used by /jarvis)
  pa-remind done COURSE [word]   mark matching deadline(s) as submitted (no more pings)
  pa-remind undone --all         clear all done marks
  pa-remind test       send one test notification
  pa-remind notify "<title>" "<body>" [--urgent]   send a ping (desktop + phone hook; --speak = say it out loud)

Deadlines: $PA_EXAMS (default ~/University/exams.txt) (DEADLINES block rewritten by Uni Sync).
Classes:   config/timetable.json next to this repo.
Pings go to the desktop (notify-send) and, if it exists and is executable,
to ~/.local/bin/pa-phone-notify "<title>" "<body>" (reminders/pa-phone-notify: Telegram or ntfy, once
~/.config/jarvis/phone.env is filled in).
Quiet hours (config "quiet_hours", default 22:00–07:00) use the laptop's local clock; class and deadline
times use the timetable's "timezone" (where the university is).
"""
import json, os, re, subprocess, sys
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parent.parent
TIMETABLE = REPO / "config" / "timetable.json"
EXAMS = Path(os.environ.get("PA_EXAMS", Path.home() / "University/exams.txt"))
STATE_DIR = Path(os.environ.get("PA_STATE", Path.home() / ".local/state/pa-remind"))
STATE = STATE_DIR / "fired.json"
LOG = STATE_DIR / "log.txt"
DONE = STATE_DIR / "done.json"
PHONE_HOOK = Path.home() / ".local/bin/pa-phone-notify"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LINE = re.compile(
    r"^\w{3} (\d{1,2} \w{3} \d{4})(?: (\d{2}:\d{2}))?\s+\([^)]*\)\s+(\S+)\s+(.*?)\s+<(.*)>\s*$")

os.umask(0o077)
DEFAULTS = {"timezone": "UTC", "class_ping_minutes_before": 15, "deadline_ping_hours_before": [48, 24, 3],
            "quiet_hours": ["22:00", "07:00"], "speak_pings": True, "no_class_dates": [], "classes": []}
CFG_ERROR = ""
try:                                    # a typo in timetable.json must not silence every Jarvis notification
    cfg = {**DEFAULTS, **json.loads(TIMETABLE.read_text())}
    TZ = ZoneInfo(cfg["timezone"])
    for _c in cfg["classes"]:
        datetime.strptime(_c["start"], "%H:%M"); datetime.strptime(_c["end"], "%H:%M"); _c["day"]; _c["course"]
    for _q in cfg["quiet_hours"]:
        datetime.strptime(_q, "%H:%M")
except Exception as _e:
    CFG_ERROR = f"{type(_e).__name__}: {_e}"[:200]
    cfg = dict(DEFAULTS)
    TZ = ZoneInfo(DEFAULTS["timezone"])


def now():
    fake = os.environ.get("PA_NOW")  # for testing: "2026-11-14 20:59"
    return datetime.strptime(fake, "%Y-%m-%d %H:%M").replace(tzinfo=TZ) if fake else datetime.now(TZ)


def load_deadlines():
    """Upcoming deadlines from the UPCOMING section, merged per course when within 2 h.
    A deadline with no time is taken as 00:00 that day (earliest possible = safe)."""
    global UNPARSED
    UNPARSED = 0
    if not EXAMS.exists():
        return []
    out, section = [], None
    for raw in EXAMS.read_text(errors="replace").splitlines():
        s = raw.strip()
        if s in ("UPCOMING", "PAST"):
            section = s
            continue
        if section != "UPCOMING":
            continue
        m = LINE.match(s)
        if not m:
            if re.match(r"^\w{3} \d{1,2} \w{3} \d{4}", s) or re.match(r"^\d{4}-\d{2}-\d{2}", s):
                UNPARSED += 1                # looks like a deadline line, but not in the format we know
            continue
        d, t, course, title, src = m.groups()
        due = datetime.strptime(f"{d} {t or '00:00'}", "%d %b %Y %H:%M").replace(tzinfo=TZ)
        title = re.sub(r"\s+", " ", title)
        out.append({"due": due, "course": course, "title": title, "timed": bool(t), "src": src})
    out.sort(key=lambda x: x["due"])
    merged = []
    for d in out:
        prev = next((p for p in reversed(merged) if p["course"] == d["course"]
                     and abs((d["due"] - p["due"]).total_seconds()) <= 2 * 3600), None)
        if prev:
            # keep the earliest time; prefer the more descriptive title
            if d["timed"] and not prev["timed"]:
                prev["timed"] = True
            if len(d["title"]) > len(prev["title"]) and "Submission" in prev["title"]:
                prev["title"] = d["title"]
            prev["extra"] = prev.get("extra", 0) + 1
        else:
            merged.append(dict(d))
    done = set(json.loads(DONE.read_text())) if DONE.exists() else set()
    return [d for d in merged if key_of(d) not in done]


UNPARSED = 0


def short(title, n=70):
    return title if len(title) <= n else title[: n - 1] + "…"


def key_of(d):
    return f"{d['course']}|{d['due']:%Y-%m-%d %H:%M}"


def in_quiet(t):
    a, b = cfg.get("quiet_hours", ["22:00", "07:00"])
    hm = t.astimezone().strftime("%H:%M")            # the laptop's local clock (he sleeps where the laptop is)
    return (a <= hm < b) if a < b else (hm >= a or hm < b)


def next_quiet(t):
    """(start, end) of the next quiet period after t (t is outside quiet hours)."""
    a, b = (datetime.strptime(x, "%H:%M") for x in cfg.get("quiet_hours", ["22:00", "07:00"]))
    lt = t.astimezone()
    start = lt.replace(hour=a.hour, minute=a.minute, second=0, microsecond=0)
    if start <= lt:
        start += timedelta(days=1)
    end = start.replace(hour=b.hour, minute=b.minute)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def once_a_day(fired, key, t):
    k = f"warn|{t:%Y-%m-%d}|{key}"
    if k in fired:
        return False
    fired[k] = [0]
    return True


def classes_on(day):
    if day.isoformat() in cfg.get("no_class_dates", []):
        return []
    until = cfg.get("semester_active_until")
    if until and day > date.fromisoformat(until):
        return []
    res = []
    for c in cfg["classes"]:
        if c["day"] == DAYS[day.weekday()]:
            st = datetime.combine(day, datetime.strptime(c["start"], "%H:%M").time(), TZ)
            res.append({**c, "at": st})
    return sorted(res, key=lambda c: c["at"])


def human(delta):
    m = int(delta.total_seconds() // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h}h{m:02d}" if m else f"{h}h"
    return f"{h // 24} days"


SAY = Path.home() / ".local/bin/jarvis-say"
OUTBOX = Path.home() / ".local/bin/jarvis-outbox"


def notify(title, body, urgent=False, speak=False):
    if os.environ.get("PA_DRY"):
        print(f"[DRY] {'URGENT ' if urgent else ''}{'SPEAK ' if speak else ''}{title} :: {body!r}")
        return
    if speak and cfg.get("speak_pings", True) and SAY.exists():
        try:  # spoken in the background, e.g. "NET201 due in 2h59. Tut 5 Submission."
            subprocess.Popen([str(SAY), "--max", "30", f"{title}. {body.splitlines()[0]}."],
                             start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            log(f"speak failed: {e}")
    try:
        subprocess.run(["notify-send", "-a", "Jarvis", "-u", "critical" if urgent else "normal",
                        "-i", "appointment-soon", title, body], timeout=10, check=False)
    except Exception as e:
        log(f"notify-send failed: {e}")
    if PHONE_HOOK.exists() and os.access(PHONE_HOOK, os.X_OK):
        try:
            subprocess.run([str(PHONE_HOOK), title, body], timeout=30, check=False)
        except Exception as e:
            log(f"phone hook failed: {e}")
    log(f"PING {title} | {body}")


def log(msg):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now(TZ):%Y-%m-%d %H:%M} {msg}\n")


def run():
    t = now()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fired = json.loads(STATE.read_text()) if STATE.exists() else {}
    quiet = in_quiet(t)
    sent = 0

    # deadlines: fire only the tightest threshold we are inside (no triple-ping on first sight)
    hours = sorted(cfg.get("deadline_ping_hours_before", [48, 24, 3]), reverse=True)
    deadlines = load_deadlines()
    if CFG_ERROR and not quiet and once_a_day(fired, "cfg", t):
        notify("⚠️ Jarvis timetable has an error", f"config/timetable.json: {CFG_ERROR}. Class pings are off until it is fixed.")
    if UNPARSED and not deadlines and not quiet and once_a_day(fired, "exams", t):
        notify("⚠️ Jarvis can't read your deadlines", f"{UNPARSED} line(s) in {EXAMS.name} are in a format I don't know "
               "(did Uni Sync change?). Deadline pings are off until this is fixed.")
    q_start, q_end = (None, None) if quiet else next_quiet(t)
    for d in deadlines:
        left = d["due"] - t
        if left.total_seconds() <= 0:
            continue
        k = key_of(d)
        done = set(fired.get(k, []))
        inside = [h for h in hours if left <= timedelta(hours=h)]
        # last call: quiet hours start within the hour and this is due before they end -> say it now, not never
        if not quiet and -1 not in done and q_start - t <= timedelta(hours=1) and d["due"] <= q_end and min(hours) not in done:
            when = d["due"].strftime("%a %d %b %H:%M") + ("" if d["timed"] else " (time not given)")
            notify(f"⏰ {d['course']} due in {human(left)} — before morning", f"{short(d['title'])}\n{when}", urgent=True, speak=True)
            fired[k] = sorted(done | set(inside) | {-1})
            sent += 1
            continue
        if not inside:
            continue
        tight = min(inside)
        if tight in done:
            continue
        if quiet:
            continue  # wait until quiet hours end; window logic re-fires then
        when = d["due"].strftime("%a %d %b %H:%M") + ("" if d["timed"] else " (time not given)")
        notify(f"⏰ {d['course']} due in {human(left)}", f"{short(d['title'])}\n{when}",
               urgent=tight <= 3, speak=tight <= 3)
        fired[k] = sorted(done | set(inside))
        sent += 1

    # classes: ping N min before start
    lead = timedelta(minutes=cfg.get("class_ping_minutes_before", 15))
    for c in classes_on(t.date()):
        k = f"class|{c['at']:%Y-%m-%d %H:%M}|{c['course']}"
        if c["at"] - lead <= t < c["at"] and k not in fired and not quiet:
            notify(f"🎓 {c['course']} in {human(c['at'] - t)}",
                   f"{c['name']} {c['start']}–{c['end']}", speak=True)
            fired[k] = [0]
            sent += 1

    # forget entries older than 14 days
    cutoff = (t - timedelta(days=14)).strftime("%Y-%m-%d")
    fired = {k: v for k, v in fired.items() if k.split("|")[1][:10] >= cutoff}
    STATE.write_text(json.dumps(fired, indent=1))
    return sent


def status(days=14):
    t = now()
    lines = [f"Now {t:%a %d %b %H:%M}"]
    if CFG_ERROR:
        lines.append(f"⚠️ config/timetable.json has an error ({CFG_ERROR}) — classes not loaded")
    ds = [d for d in load_deadlines() if d["due"] > t and d["due"] - t <= timedelta(days=days)]
    lines.append(f"DEADLINES (next {days} days)" + ("" if ds else ": none"))
    if UNPARSED:
        lines.append(f"  ⚠️ {UNPARSED} line(s) in {EXAMS.name} could not be read (format changed?)")
    for d in ds:
        tag = "🔴" if d["due"] - t <= timedelta(hours=48) else ("🟠" if d["due"] - t <= timedelta(days=7) else "⚪")
        tm = f"{d['due']:%a %d %b %H:%M}" if d["timed"] else f"{d['due']:%a %d %b} (no time)"
        lines.append(f"  {tag} {tm}  in {human(d['due'] - t):>8}  {d['course']}  {short(d['title'], 60)}")
    if EXAMS.exists():
        m = re.search(r"Updated (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", EXAMS.read_text(errors="replace"))
        if m:
            lines.append(f"  (exams.txt updated {m.group(1)})")
    lines.append("CLASSES")
    shown = 0
    for i in range(7):
        day = t.date() + timedelta(days=i)
        cs = [c for c in classes_on(day) if c["at"] > t - timedelta(hours=3)]
        if not cs:
            continue
        label = "Today" if i == 0 else ("Tomorrow" if i == 1 else day.strftime("%a %d %b"))
        lines.append(f"  {label}: " + ", ".join(f"{c['course']} {c['start']}–{c['end']}" for c in cs))
        shown += 1
        if shown == 2:
            break
    return "\n".join(lines)


def dashboard(days=14):
    """JSON for the Jarvis HUD: today's classes + upcoming deadlines."""
    t = now()
    ds = []
    for d in load_deadlines():
        left = d["due"] - t
        if left.total_seconds() <= 0 or left > timedelta(days=days):
            continue
        when = d["due"].strftime("%a %d %b") + (d["due"].strftime(" %H:%M") if d["timed"] else "")
        ds.append({"course": d["course"], "title": short(d["title"], 48), "due": d["due"].isoformat(),
                   "dueText": f"{when} · in {human(left)}",
                   "urgency": "red" if left <= timedelta(hours=48) else ("orange" if left <= timedelta(days=7) else "white")})
    cs = []
    for c in classes_on(t.date()):
        end = datetime.combine(t.date(), datetime.strptime(c["end"], "%H:%M").time(), TZ)
        state = "done" if end <= t else ("now" if c["at"] <= t else "next")
        cs.append({"course": c["course"], "name": c["name"], "start": c["start"], "end": c["end"], "state": state})
    return {"now": t.isoformat(), "deadlines": ds, "classesToday": cs}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "run":
        run()
        if OUTBOX.exists():          # quiet hours over / he's back -> deliver what the outbox held
            subprocess.run([str(OUTBOX), "flush"], timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif cmd == "json":
        print(json.dumps(dashboard(int(sys.argv[2]) if len(sys.argv) > 2 else 14)))
    elif cmd == "status":
        print(status(int(sys.argv[2]) if len(sys.argv) > 2 else 14))
    elif cmd == "done" and len(sys.argv) >= 3:
        # pa-remind done NET302 [word]  -> mark matching upcoming deadlines as submitted
        course, word = sys.argv[2].upper(), " ".join(sys.argv[3:]).lower()
        hits = [d for d in load_deadlines() if d["course"] == course and word in d["title"].lower()]
        if not hits:
            print("no matching upcoming deadline"); sys.exit(1)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        done = set(json.loads(DONE.read_text())) if DONE.exists() else set()
        done |= {key_of(d) for d in hits}
        DONE.write_text(json.dumps(sorted(done), indent=1))
        for d in hits:
            print(f"✅ done: {d['course']} {d['due']:%a %d %b %H:%M} {short(d['title'], 60)}")
    elif cmd == "undone" and len(sys.argv) >= 3:
        DONE.unlink(missing_ok=True) if sys.argv[2] == "--all" else None
        print("cleared all done marks" if sys.argv[2] == "--all" else "use: pa-remind undone --all")
    elif cmd == "notify" and len(sys.argv) >= 4:
        a = sys.argv
        if "--direct" in a or not OUTBOX.exists():     # the outbox itself delivering
            notify(a[2], a[3], urgent="--urgent" in a, speak="--speak" in a)
        else:                                           # everything else goes through the outbox (calm Jarvis)
            asks = re.search(r"🟡|🙋|needs your OK|Keep it\?|your turn|questions", a[2] + " " + a[3], re.I)
            level = "urgent" if "--urgent" in a else "ask" if asks else "speak" if "--speak" in a else "fyi"
            subprocess.run([str(OUTBOX), "send", a[2], a[3], "--level", level], timeout=90)
    elif cmd == "test":
        notify("🤖 Jarvis test", "Reminders are working.", urgent=False)
        print("sent")
    else:
        print(__doc__)
        sys.exit(1)
