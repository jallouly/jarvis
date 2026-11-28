#!/usr/bin/python3
"""jarvis-senses — Jarvis's nervous system: knows what happens on the laptop the moment it happens,
at the source (kernel inotify, udev, D-Bus), before/without anything being drawn. No AI, 0 credits, no root.

  jarvis-senses now                     live snapshot (music, battery, network, away?, apps, recent downloads)
  jarvis-senses recent [N] [--type T]   last events
  jarvis-senses wait TYPE [--match field=regex] [--timeout S]
                                        block until the next matching event, print it (for hands jobs:
                                        `jarvis-senses wait download.done --timeout 300`)
  jarvis-senses serve                   the daemon (systemd user service `jarvis-senses`)

Events: download.done · file.new (uni folder) · app.start/app.exit · usb.add/usb.remove · notify
        media.track/media.state · battery.low/battery.plug/battery.unplug · net.down/net.up · user.away/user.back
Rules: config/senses.json (plain matching -> log | notify | speak). Log: ~/.local/state/jarvis/senses/events.jsonl
"""
import glob, json, os, re, shlex, subprocess, sys, threading, time
from datetime import datetime

HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, ".local/state/jarvis/senses")
EVENTS = os.path.join(DIR, "events.jsonl")
STATE = os.path.join(DIR, "state.json")
REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
RULES = os.path.join(REPO, "config/senses.json")
PA = os.path.join(HOME, ".local/bin/pa-remind")
TEMP_EXT = (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload")
DRONE_USB = {"0483": "STM32 flight controller (Betaflight/INAV)", "2e3c": "AT32 flight controller",
             "1209": "EdgeTX/OpenTX radio", "10c4": "ELRS/CP210x serial device", "1a86": "CH340 serial device"}


# =====================================================================  shared
def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def read_events():
    try:
        with open(EVENTS) as f:
            return [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError:
        return []


def fmt(e):
    d = {k: v for k, v in e.items() if k not in ("t", "type")}
    return f"{e['t'][11:16]} {e['type']}: " + ", ".join(f"{k}={v}" for k, v in d.items())


# =====================================================================  daemon
os.umask(0o077)
# Privacy: page titles/urls of every tab switch stay in memory only (state.json shows the current tab), they are
# not written to the event log. Notification text is logged without its body, and digit codes are masked.
NOT_LOGGED = {"browser.tab.active", "browser.page.load"}
CODE = re.compile(r"(?<!\d)\d[\d -]{2,8}\d(?!\d)")


class Senses:
    def __init__(self):
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        os.makedirs(DIR, mode=0o700, exist_ok=True)
        self.lock = threading.Lock()
        self.state = {"started": now_iso(), "media": {}, "battery": {}, "net": "unknown", "away": False,
                      "apps": [], "downloads": [], "usb": {}, "notifications": []}
        self.rules = self.load_rules()
        self.monitors = []
        self.pending = {}

    def load_rules(self):
        try:
            return json.load(open(RULES)).get("rules", [])
        except Exception:
            return []

    # ---- emit + rules
    def emit(self, typ, **fields):
        e = {"t": now_iso(), "type": typ, **fields}
        if typ not in NOT_LOGGED:
            with self.lock:
                with open(EVENTS, "a") as f:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                os.chmod(EVENTS, 0o600)
        for r in self.rules:
            if r.get("on") != typ:
                continue
            if any(not re.search(rx, str(e.get(k, "")), re.I) for k, rx in r.get("match", {}).items()):
                continue
            self.act(r, e)
        return e

    def act(self, rule, e):
        do = rule.get("do", "log")
        if do == "log":
            return
        if do == "flush":                       # he's back: deliver what the outbox held, as one digest
            subprocess.Popen([os.path.join(HOME, ".local/bin/jarvis-outbox"), "flush"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        try:
            text = rule.get("text", "{type}").format_map({**{k: "" for k in ("name", "model", "label", "app", "summary")}, **e})
        except Exception:
            text = e["type"]
        title, _, body = text.partition("|")
        args = [PA, "notify", title.strip(), body.strip() or " "]
        if do == "speak" and not self.state["away"]:
            args.append("--speak")
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def save_state(self):
        self.state["beat"] = time.time()         # the outbox ignores "away" when this gets old (senses died)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)
        return True

    # ---- files: downloads + uni folder (kernel inotify through GIO)
    def watch_dir(self, path, kind, recursive=False):
        if not os.path.isdir(path):
            return
        m = self.Gio.File.new_for_path(path).monitor_directory(self.Gio.FileMonitorFlags.WATCH_MOVES, None)
        m.connect("changed", self.on_file, kind, recursive)
        self.monitors.append(m)
        if recursive:
            for d in os.listdir(path):
                p = os.path.join(path, d)
                if os.path.isdir(p) and not d.startswith("."):
                    self.watch_dir(p, kind, True)

    def on_file(self, _m, f, other, ev, kind, recursive):
        E = self.Gio.FileMonitorEvent
        target = other if ev in (E.RENAMED, E.MOVED_IN) and other else f
        if ev not in (E.CREATED, E.RENAMED, E.MOVED_IN, E.CHANGES_DONE_HINT):
            return
        path = target.get_path() if ev != E.MOVED_IN else f.get_path()
        if not path:
            return
        name = os.path.basename(path)
        if name.startswith(".") or name.endswith(TEMP_EXT) or name.startswith("~$"):
            return
        if os.path.isdir(path):
            if recursive and ev == E.CREATED:
                self.watch_dir(path, kind, True)
            return
        # browser renamed *.crdownload -> final name = the download is complete: emit now.
        # otherwise wait until the file stops growing, then emit once
        instant = ev == E.RENAMED and (f.get_path() or "").endswith(TEMP_EXT)
        self.pending[path] = (kind, instant)
        self.GLib.timeout_add(50 if instant else 1500, self.settle, path)

    def settle(self, path):
        kind, instant = self.pending.get(path, (None, False))
        if not kind or not os.path.exists(path):
            self.pending.pop(path, None); return False
        try:
            size, mt = os.path.getsize(path), os.path.getmtime(path)
        except OSError:
            return False
        if not instant and time.time() - mt < 1.2:
            return True                      # still being written: check again
        self.pending.pop(path, None)
        key = f"{path}:{size}"
        if key in getattr(self, "seen", set()):
            return False
        self.seen = (getattr(self, "seen", set()) | {key})
        name = os.path.basename(path)
        if kind == "download":
            self.emit("download.done", name=name, path=path, size_kb=size // 1024)
            self.state["downloads"] = ([{"name": name, "t": now_iso()}] + self.state["downloads"])[:5]
            self.save_state()
        else:
            self.emit("file.new", name=name, path=path.replace(HOME, "~"))
        return False

    # ---- apps: which desktop apps start/stop (/proc scan every 2 s, cheap)
    def app_names(self):
        names = {}
        files = glob.glob("/usr/share/applications/*.desktop") + glob.glob(HOME + "/.local/share/applications/*.desktop") \
            + glob.glob("/var/lib/snapd/desktop/applications/*.desktop") + glob.glob("/var/lib/flatpak/exports/share/applications/*.desktop")
        for p in files:
            try:
                txt = open(p, errors="ignore").read()
            except OSError:
                continue
            if re.search(r"^NoDisplay=true", txt, re.M):
                continue
            ex, nm = re.search(r"^Exec=(.+)$", txt, re.M), re.search(r"^Name=(.+)$", txt, re.M)
            if not ex or not nm:
                continue
            try:
                parts = [x for x in shlex.split(ex.group(1).replace("%", "")) if not x.startswith("-")]
            except ValueError:
                continue
            if not parts:
                continue
            exe = os.path.basename(parts[0])
            if exe in ("env", "snap", "flatpak", "sh", "bash") and len(parts) > 1:
                exe = os.path.basename(parts[-1] if exe != "env" else parts[1])
            if exe not in ("python3", "python", "node", "java"):
                names[exe[:15]] = nm.group(1).strip()
        return names

    def scan_apps(self):
        uid, found = os.getuid(), set()
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            try:
                if os.stat(f"/proc/{p}").st_uid != uid:
                    continue
                comm = open(f"/proc/{p}/comm").read().strip()
            except OSError:
                continue
            if comm in self.apps:
                found.add(self.apps[comm])
        prev = set(self.state["apps"])
        if hasattr(self, "_apps_ready"):
            for a in sorted(found - prev):
                self.emit("app.start", app=a)
            for a in sorted(prev - found):
                self.emit("app.exit", app=a)
        self._apps_ready = True
        if found != prev:
            self.state["apps"] = sorted(found); self.save_state()
        return True

    # ---- usb / serial devices (udev, no root)
    def udev_thread(self):
        p = subprocess.Popen(["udevadm", "monitor", "--udev", "--property", "--subsystem-match=usb"],
                             stdout=subprocess.PIPE, text=True)
        block = {}
        for line in p.stdout:
            line = line.strip()
            if line:
                if "=" in line:
                    k, _, v = line.partition("="); block[k] = v
                continue
            if block.get("DEVTYPE") == "usb_device" and block.get("ACTION") in ("add", "remove"):
                vid = block.get("ID_VENDOR_ID", "")
                model = (block.get("ID_MODEL_FROM_DATABASE") or block.get("ID_MODEL", "") or "").replace("_", " ")
                vendor = (block.get("ID_VENDOR_FROM_DATABASE") or block.get("ID_VENDOR", "") or "").replace("_", " ")
                dev = block.get("DEVPATH", "")
                label = DRONE_USB.get(vid) or f"{vendor} {model}".strip() or "USB device"
                if block["ACTION"] == "add":
                    self.state["usb"][dev] = label
                    self.GLib.idle_add(lambda l=label, v=vid, m=model: (self.emit("usb.add", label=l, vid=v, model=m, drone=v in DRONE_USB), self.save_state(), False)[-1])
                else:
                    label = self.state["usb"].pop(dev, label)
                    self.GLib.idle_add(lambda l=label: (self.emit("usb.remove", label=l), self.save_state(), False)[-1])
            block = {}

    # ---- desktop notifications (session bus monitor)
    def notify_thread(self):
        p = subprocess.Popen(["dbus-monitor", "--session",
                              "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"],
                             stdout=subprocess.PIPE, text=True, errors="ignore")
        strings, inside = [], False
        for line in p.stdout:
            if "member=Notify" in line:
                strings, inside = [], True
                continue
            if inside and line.strip().startswith('string "'):
                strings.append(line.strip()[8:-1])
                if len(strings) == 4:              # app_name, icon, summary, body
                    app, _, summary, body = strings
                    inside = False
                    if app == "Jarvis":
                        continue                  # our own pings (pa-remind uses app name "Jarvis")
                    sig = (app, summary, body)
                    if sig == getattr(self, "_last_n", None) and time.time() - self._last_nt < 3:
                        continue                  # dbus-monitor sees some calls twice
                    self._last_n, self._last_nt = sig, time.time()
                    n = {"app": app or "?", "summary": CODE.sub("•••", summary)[:120], "t": now_iso()}
                    self.state["notifications"] = ([n] + self.state["notifications"])[:5]
                    self.GLib.idle_add(lambda a=app, s=summary, b=body: (self.emit("notify", app=a, summary=CODE.sub("•••", s)[:160]), self.save_state(), False)[-1])

    # ---- D-Bus signals: music, battery, network, screen lock
    def dbus(self):
        Gio, GLib = self.Gio, self.GLib
        sess = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        sysb = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        F = Gio.DBusSignalFlags.NONE
        sess.signal_subscribe(None, "org.freedesktop.DBus.Properties", "PropertiesChanged", "/org/mpris/MediaPlayer2",
                              None, F, self.on_media)
        sysb.signal_subscribe("org.freedesktop.UPower", "org.freedesktop.DBus.Properties", "PropertiesChanged",
                              "/org/freedesktop/UPower/devices/DisplayDevice", None, F, self.on_power)
        sysb.signal_subscribe("org.freedesktop.NetworkManager", "org.freedesktop.NetworkManager", "StateChanged",
                              "/org/freedesktop/NetworkManager", None, F, self.on_net)
        sess.signal_subscribe(None, "org.gnome.ScreenSaver", "ActiveChanged", "/org/gnome/ScreenSaver", None, F, self.on_lock)
        # initial values
        try:
            r = sysb.call_sync("org.freedesktop.UPower", "/org/freedesktop/UPower/devices/DisplayDevice",
                               "org.freedesktop.DBus.Properties", "GetAll", GLib.Variant("(s)", ("org.freedesktop.UPower.Device",)),
                               None, Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
            self.state["battery"] = {"pct": round(r.get("Percentage", 0)), "charging": r.get("State") in (1, 4)}
        except Exception:
            pass
        try:
            st = sysb.call_sync("org.freedesktop.NetworkManager", "/org/freedesktop/NetworkManager", "org.freedesktop.DBus.Properties",
                                "Get", GLib.Variant("(ss)", ("org.freedesktop.NetworkManager", "State")), None,
                                Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
            self.state["net"] = "online" if st >= 70 else "offline"
        except Exception:
            pass
        self._bus = (sess, sysb)

    def on_media(self, _c, sender, _p, _i, _s, params):
        iface, changed, _ = params.unpack()
        if iface != "org.mpris.MediaPlayer2.Player":
            return
        m = self.state["media"]
        if "Metadata" in changed:
            md = changed["Metadata"]
            title = md.get("xesam:title", "")
            artist = ", ".join(md.get("xesam:artist", []) or [])
            if title and title != m.get("title"):
                m.update(title=title, artist=artist)
                self.emit("media.track", title=title, artist=artist)
        if "PlaybackStatus" in changed and changed["PlaybackStatus"] != m.get("status"):
            m["status"] = changed["PlaybackStatus"]
            self.emit("media.state", status=m["status"], title=m.get("title", ""))
        self.save_state()

    def on_power(self, _c, _s, _p, _i, _sig, params):
        _, ch, _ = params.unpack()
        b = self.state["battery"]
        if "State" in ch:
            charging = ch["State"] in (1, 4)
            if charging != b.get("charging"):
                b["charging"] = charging
                self.emit("battery.plug" if charging else "battery.unplug", pct=b.get("pct"))
        if "Percentage" in ch:
            pct = round(ch["Percentage"])
            for lvl in (20, 10, 5):
                if pct <= lvl < b.get("pct", 100) and not b.get("charging"):
                    self.emit("battery.low", pct=pct)
                    break
            b["pct"] = pct
        self.save_state()

    def on_net(self, _c, _s, _p, _i, _sig, params):
        st = params.unpack()[0]
        online = st >= 70
        if online and self.state["net"] != "online":
            down = self.state.pop("net_down_since", None)
            self.state["net"] = "online"
            secs = int(time.time() - down) if down else 0
            if secs >= 20:
                self.emit("net.up", after_s=secs)
        elif not online and self.state["net"] == "online":
            self.state["net"] = "offline"; self.state["net_down_since"] = time.time()
            self.GLib.timeout_add_seconds(20, self.net_still_down)
        self.save_state()

    def net_still_down(self):
        if self.state["net"] != "online":
            self.emit("net.down")
        return False

    def on_lock(self, _c, _s, _p, _i, _sig, params):
        away = bool(params.unpack()[0])
        if away != self.state["away"]:
            self.state["away"] = away
            self.emit("user.away" if away else "user.back")
            self.save_state()

    def run(self):
        self.apps = self.app_names()
        self.dbus()
        self.watch_dir(os.path.join(HOME, "Downloads"), "download")
        self.watch_dir(os.environ.get("JARVIS_UNI_DIR", os.path.join(HOME, "University")), "uni", recursive=True)
        self.scan_apps()
        self.GLib.timeout_add_seconds(2, self.scan_apps)
        self.GLib.timeout_add_seconds(600, self.trim)
        self.GLib.timeout_add_seconds(60, self.save_state)
        later = os.path.join(HOME, ".local/bin/jarvis-later")              # Jarvis's own timers (follow-ups)
        self.GLib.timeout_add_seconds(30, lambda: (subprocess.Popen([later, "tick"], stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL) if os.path.exists(later) else None, True)[1])
        for t in (self.udev_thread, self.notify_thread):
            threading.Thread(target=t, daemon=True).start()
        try:                                   # Brave extension bridge (browser/jarvis_browser.py)
            sys.path.insert(0, os.path.join(REPO, "browser"))
            from jarvis_browser import Bridge
            Bridge(self.emit, self.state, self.save_state,
                   post=lambda fn: self.GLib.idle_add(lambda: (fn(), False)[-1])).start()   # state changes on the main thread
        except Exception as e:
            self.emit("senses.error", where="browser bridge", error=str(e)[:200])
        self.save_state()
        self.emit("senses.start", watching="downloads, uni, apps, usb, notifications, music, battery, network, lock")
        self.GLib.MainLoop().run()

    def trim(self):
        with self.lock:
            ev = read_events()
            if len(ev) > 5000:
                with open(EVENTS, "w") as f:
                    f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in ev[-2000:])
        return True


# =====================================================================  client
def cmd_now(_a):
    try:
        s = json.load(open(STATE))
    except Exception:
        print("senses not running (systemctl --user start jarvis-senses)"); return
    out = []
    m = s.get("media", {})
    if m.get("title"):
        out.append(f"Music: {m.get('status', '?')} — {m['title']}" + (f" by {m['artist']}" if m.get("artist") else ""))
    b = s.get("battery", {})
    if b:
        out.append(f"Battery: {b.get('pct')}%{' charging' if b.get('charging') else ''}")
    br = s.get("browser") or {}
    if br.get("title"):
        out.append(f"Brave active tab: {br['title']} ({br.get('url', '')[:80]})")
    out.append(f"Network: {s.get('net')}" + (" · screen locked (he's away)" if s.get("away") else ""))
    if s.get("apps"):
        out.append("Open apps: " + ", ".join(s["apps"]))
    if s.get("usb"):
        out.append("USB: " + ", ".join(sorted(set(s["usb"].values()))))
    if s.get("downloads"):
        out.append("Recent downloads: " + ", ".join(f"{d['name']} ({d['t'][11:16]})" for d in s["downloads"][:3]))
    recent = [n for n in s.get("notifications", []) if (datetime.now() - datetime.fromisoformat(n["t"])).total_seconds() < 1800]
    if recent:
        out.append("Notifications (30 min): " + "; ".join(f"{n['app']}: {n['summary']}" for n in recent[:3]))
    print("\n".join(out))


def cmd_recent(a):
    n, typ = 15, None
    while a:
        x = a.pop(0)
        if x == "--type": typ = a.pop(0)
        elif x.isdigit(): n = int(x)
    ev = [e for e in read_events() if not typ or e["type"].startswith(typ)]
    print("\n".join(fmt(e) for e in ev[-n:]) or "no events yet")


def cmd_wait(a):
    if not a:
        sys.exit("usage: jarvis-senses wait TYPE [--match field=regex] [--timeout S]")
    typ, match, timeout = a.pop(0), {}, 120.0
    while a:
        x = a.pop(0)
        if x == "--match":
            k, _, v = a.pop(0).partition("="); match[k] = v
        elif x == "--timeout":
            timeout = float(a.pop(0))
    os.makedirs(DIR, exist_ok=True)
    open(EVENTS, "a").close()
    f = open(EVENTS)
    f.seek(0, 2)
    end = time.time() + timeout
    while time.time() < end:
        line = f.readline()
        if not line:
            time.sleep(0.2); continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e["type"].startswith(typ) and all(re.search(rx, str(e.get(k, "")), re.I) for k, rx in match.items()):
            print(json.dumps(e, ensure_ascii=False)); return
    print(f"timeout: no {typ} event in {int(timeout)} s"); sys.exit(1)


def main():
    a = sys.argv[1:]
    cmd = a[0] if a else ""
    if cmd == "serve":
        return Senses().run()
    fn = {"now": cmd_now, "recent": cmd_recent, "wait": cmd_wait}.get(cmd)
    if not fn:
        print(__doc__); sys.exit(1)
    fn(a[1:])


if __name__ == "__main__":
    main()
