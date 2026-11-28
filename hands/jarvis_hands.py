#!/usr/bin/python3
"""jarvis-hands — Jarvis's eyes + hands: see the screen, move the mouse, type.

  jarvis-hands look                    screenshot -> prints PNG path + size (coordinates below use THIS image)
  jarvis-hands zoom X1 Y1 X2 Y2        sharper crop of a region, taken from a FRESH frame (same coordinates as look)
  jarvis-hands click X Y [left|right|middle|double|triple]
  jarvis-hands move X Y
  jarvis-hands drag X1 Y1 X2 Y2
  jarvis-hands scroll X Y up|down|left|right [N]
  jarvis-hands type [--terminal|--keys] "text"   types text (pasted: any layout/language; a final newline = Enter)
  jarvis-hands key ctrl+l | Return | alt+tab | super ...   (several: "ctrl+a BackSpace")
  jarvis-hands wait [seconds]
  jarvis-hands stop                    KILL SWITCH: drop control now and block hands until `arm`
  jarvis-hands release                 give control back (end of a job; no block)
  jarvis-hands arm                     allow hands again (only jarvis-job / the owner: refused inside a job)
  jarvis-hands hold PID                keep the daemon alive while process PID (a hands job) lives
  jarvis-hands status

How it works: GNOME's RemoteDesktop portal (the official "remote control" permission).
First use shows GNOME's dialog once — tick "Remember" / Allow. While Jarvis has control,
GNOME shows its screen-sharing/remote indicator in the top bar (click it to stop too).
A small daemon holds the session and closes it after 3 idle minutes.
Every action is logged to ~/.local/state/jarvis/hands/actions.log (typed text is logged as a length only).
Pressing Enter in a Brave form that sends/submits/logs in needs --confirmed (after the owner's approval).
"""
import glob, json, math, os, socket, subprocess, sys, threading, time
from datetime import datetime

os.umask(0o077)

DIR = os.path.expanduser("~/.local/state/jarvis/hands")
SOCK = os.path.join(DIR, "sock")
TOKEN = os.path.join(DIR, "token")
PIDF = os.path.join(DIR, "daemon.pid")
STOPF = os.path.join(DIR, "STOP")
LOG = os.path.join(DIR, "actions.log")
LOOK = os.path.join(DIR, "look.png")
ZOOM = os.path.join(DIR, "zoom.png")
ORB = os.path.expanduser("~/.local/bin/jarvis-orb")
IDLE_EXIT = 180          # s without commands -> release control
MAX_EDGE, MAX_PIX = 1568, 1_150_000   # screenshot size Claude sees best

BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
ALIAS = {"ctrl": "Control_L", "control": "Control_L", "shift": "Shift_L", "alt": "Alt_L", "altgr": "ISO_Level3_Shift",
         "super": "Super_L", "win": "Super_L", "meta": "Super_L", "cmd": "Super_L", "enter": "Return", "return": "Return",
         "esc": "Escape", "escape": "Escape", "tab": "Tab", "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
         "space": "space", "up": "Up", "down": "Down", "left": "Left", "right": "Right", "pageup": "Page_Up",
         "pagedown": "Page_Down", "pgup": "Page_Up", "pgdn": "Page_Down", "home": "Home", "end": "End",
         "insert": "Insert", "menu": "Menu", "printscreen": "Print", "plus": "plus", "minus": "minus"}


def log(line):
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")


def orb_running():
    r = subprocess.run(["pgrep", "-af", "electron.*Personal Assistant/orb"], capture_output=True, text=True)
    return any("--type=" not in l for l in r.stdout.splitlines() if l)


# =====================================================================  daemon
class Hands:
    PORTAL, PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
    RD, SC = "org.freedesktop.portal.RemoteDesktop", "org.freedesktop.portal.ScreenCast"

    def __init__(self):
        import gi
        gi.require_version("Gio", "2.0"); gi.require_version("Gst", "1.0"); gi.require_version("Gdk", "3.0")
        from gi.repository import Gio, GLib, Gst, Gdk
        self.Gio, self.GLib, self.Gst, self.Gdk = Gio, GLib, Gst, Gdk
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.n = 0
        self.lock = threading.Lock()
        self.last_action = 0.0
        self.last_cmd = time.time()
        self.scale = 1.0          # look-image px -> stream px
        self.look_size = (0, 0)
        self.t_click = self.t_look = 0.0

    # ---- portal plumbing
    def request(self, iface, method, fmt, args, timeout=180):
        GLib, Gio = self.GLib, self.Gio
        self.n += 1
        token = f"jhands{os.getpid()}_{self.n}"
        handle = f"{self.PATH}/request/{self.sender}/{token}"
        out, done = {}, threading.Event()

        def on_resp(_c, _s, _p, _i, _sig, params):
            out["code"], out["res"] = params.unpack(); done.set()
        sub = self.bus.signal_subscribe(self.PORTAL, "org.freedesktop.portal.Request", "Response", handle, None,
                                        Gio.DBusSignalFlags.NO_MATCH_RULE, on_resp)
        args[-1]["handle_token"] = GLib.Variant("s", token)
        self.bus.call_sync(self.PORTAL, self.PATH, iface, method, GLib.Variant(fmt, tuple(args)), None,
                           Gio.DBusCallFlags.NONE, -1, None)
        ctx = GLib.MainContext.default()
        end = time.time() + timeout
        while not done.is_set() and time.time() < end:
            ctx.iteration(False); time.sleep(0.01)
        self.bus.signal_unsubscribe(sub)
        if out.get("code") != 0:
            raise RuntimeError("GNOME remote-control permission was refused or cancelled" if "code" in out
                               else "no answer from GNOME (permission dialog not answered?)")
        return out["res"]

    def start(self):
        GLib, Gio, Gst = self.GLib, self.Gio, self.Gst
        res = self.request(self.RD, "CreateSession", "(a{sv})",
                           [{"session_handle_token": GLib.Variant("s", f"jhands_s{os.getpid()}")}])
        self.session = res["session_handle"]
        dev = {"types": GLib.Variant("u", 3), "persist_mode": GLib.Variant("u", 2)}   # keyboard + pointer, remember
        if os.path.exists(TOKEN):
            dev["restore_token"] = GLib.Variant("s", open(TOKEN).read().strip())
        self.request(self.RD, "SelectDevices", "(oa{sv})", [self.session, dev])
        self.request(self.SC, "SelectSources", "(oa{sv})", [self.session, {
            "types": GLib.Variant("u", 1), "multiple": GLib.Variant("b", False), "cursor_mode": GLib.Variant("u", 2)}])
        started = self.request(self.RD, "Start", "(osa{sv})", [self.session, "", {}])
        if started.get("restore_token"):
            with open(TOKEN, "w") as f:
                f.write(started["restore_token"])
            os.chmod(TOKEN, 0o600)
        self.node, props = started["streams"][0]
        self.sw, self.sh = props.get("size", (0, 0))
        ret, fds = self.bus.call_with_unix_fd_list_sync(self.PORTAL, self.PATH, self.SC, "OpenPipeWireRemote",
                                                        GLib.Variant("(oa{sv})", (self.session, {})), None,
                                                        Gio.DBusCallFlags.NONE, -1, None, None)
        fd = fds.get(ret.unpack()[0])
        Gst.init(None)
        self.pipe = Gst.parse_launch(
            f"pipewiresrc fd={fd} path={self.node} always-copy=true keepalive-time=500 ! videoconvert ! "
            f"video/x-raw,format=RGB ! appsink name=sink max-buffers=1 drop=true sync=false")
        self.sink = self.pipe.get_by_name("sink")
        self.pipe.set_state(Gst.State.PLAYING)
        log(f"SESSION start stream={self.sw}x{self.sh}")

    def close(self):
        try:
            self.pipe.set_state(self.Gst.State.NULL)
        except Exception:
            pass
        try:
            self.bus.call_sync(self.PORTAL, self.session, "org.freedesktop.portal.Session", "Close", None, None,
                               self.Gio.DBusCallFlags.NONE, -1, None)
        except Exception:
            pass
        log("SESSION closed")

    def rd(self, method, fmt, *vals):
        GLib = self.GLib
        self.bus.call_sync(self.PORTAL, self.PATH, self.RD, method, GLib.Variant(fmt, (self.session, {}, *vals)),
                           None, self.Gio.DBusCallFlags.NONE, -1, None)
        self.last_action = time.time()

    # ---- eyes
    def frame(self, wait=3.0):
        import gi; gi.require_version("GstVideo", "1.0")
        from gi.repository import GstVideo
        from PIL import Image
        end = time.time() + wait
        while True:
            sample = self.sink.get_property("last-sample")
            if sample or time.time() > end:
                break
            time.sleep(0.05)
        if not sample:
            raise RuntimeError("no screen frame yet")
        info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        buf = sample.get_buffer()
        ok, mi = buf.map(self.Gst.MapFlags.READ)
        try:
            img = Image.frombuffer("RGB", (info.width, info.height), bytes(mi.data), "raw", "RGB", info.stride[0], 1)
        finally:
            buf.unmap(mi)
        return img.copy()

    def look(self):
        from PIL import Image
        settle = 0.45 - (time.time() - self.last_action)       # let the screen react to the last action
        if settle > 0:
            time.sleep(settle)
        if orb_running():                                        # hide the orb for the shot
            subprocess.Popen([ORB, "--peek"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.4)
        img = self.frame()
        w, h = img.size
        s = min(1.0, MAX_EDGE / max(w, h), math.sqrt(MAX_PIX / (w * h)))
        out = img.resize((round(w * s), round(h * s)), Image.LANCZOS) if s < 1 else img
        out.save(LOOK)
        self.full = img
        self.look_size = out.size
        sw = self.sw or w
        self.scale = sw / out.size[0]            # look px -> stream (logical) px
        self.img_to_stream = sw / w             # frame px -> stream px
        return f"{LOOK} {out.size[0]}x{out.size[1]} (screen {w}x{h})"

    def zoom(self, x1, y1, x2, y2):
        if not getattr(self, "full", None):
            raise RuntimeError("run `look` first")
        settle = 0.45 - (time.time() - self.last_action)
        if settle > 0:
            time.sleep(settle)
        fresh = self.frame()                     # what is on screen NOW, not the last look (a zoom counts as looking)
        if fresh.size == self.full.size:
            self.full = fresh
        k = self.full.size[0] / self.look_size[0]
        box = [round(v * k) for v in (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))]
        crop = self.full.crop(box)
        crop.save(ZOOM)
        return f"{ZOOM} (crop of look box {x1},{y1}-{x2},{y2}; coordinates for actions are still the LOOK image's)"

    # ---- hands
    def pt(self, x, y):
        if not self.look_size[0]:
            raise RuntimeError("run `look` first (coordinates come from the screenshot)")
        X, Y = float(x) * self.scale, float(y) * self.scale
        X = min(max(X, 0), (self.sw or 1e9) - 1); Y = min(max(Y, 0), (self.sh or 1e9) - 1)
        return X, Y

    def move(self, x, y):
        X, Y = self.pt(x, y)
        self.rd("NotifyPointerMotionAbsolute", "(oa{sv}udd)", self.node, X, Y)

    def button(self, b, down):
        self.rd("NotifyPointerButton", "(oa{sv}iu)", BTN[b], 1 if down else 0)

    def click(self, x, y, kind="left"):
        self.move(x, y); time.sleep(0.06)
        b = kind if kind in BTN else "left"
        n = {"double": 2, "triple": 3}.get(kind, 1)
        for _ in range(n):
            self.button(b, True); time.sleep(0.04); self.button(b, False); time.sleep(0.07)

    def drag(self, x1, y1, x2, y2):
        self.move(x1, y1); time.sleep(0.08); self.button("left", True); time.sleep(0.1)
        for i in range(1, 11):
            self.move(x1 + (x2 - x1) * i / 10, y1 + (y2 - y1) * i / 10); time.sleep(0.03)
        time.sleep(0.08); self.button("left", False)

    def scroll(self, x, y, direction, n=3):
        self.move(x, y); time.sleep(0.05)
        axis = 1 if direction in ("left", "right") else 0
        steps = int(n) * (-1 if direction in ("up", "left") else 1)
        self.rd("NotifyPointerAxisDiscrete", "(oa{sv}ui)", axis, steps)

    def keysym(self, name):
        Gdk = self.Gdk
        if len(name) == 1:
            return Gdk.unicode_to_keyval(ord(name))
        n = ALIAS.get(name.lower(), name)
        if n.lower().startswith("f") and n[1:].isdigit():
            n = "F" + n[1:]
        for cand in (n, n.capitalize(), n.lower()):
            k = Gdk.keyval_from_name(cand)
            if k and k != 0xFFFFFF:
                return k
        raise RuntimeError(f"unknown key '{name}'")

    def key_raw(self, sym, down):
        self.rd("NotifyKeyboardKeysym", "(oa{sv}iu)", sym, 1 if down else 0)

    def key(self, combo_list):
        for combo in combo_list.split():
            parts = [p for p in combo.split("+") if p] or ["plus"]
            syms = [self.keysym(p) for p in parts]
            for s in syms:
                self.key_raw(s, True); time.sleep(0.02)
            for s in reversed(syms):
                self.key_raw(s, False); time.sleep(0.02)
            time.sleep(0.05)

    def type(self, args):
        """Default: paste via clipboard (works with any keyboard layout fr/ara/us and any language).
        --terminal: paste with ctrl+shift+v.  --keys: real key presses (fields that block paste)."""
        mode = "paste"
        while args and args[0] in ("--keys", "--terminal"):
            mode = args.pop(0)[2:]
        text = " ".join(args)
        if text.endswith("\\n"):                 # a literal backslash-n from the shell also means Enter
            text = text[:-2] + "\n"
        enter = text.endswith("\n")
        if enter:
            text = text[:-1]
        if mode == "keys":
            for c in text:
                sym = {"\n": self.keysym("Return"), "\t": self.keysym("Tab")}.get(c) or self.Gdk.unicode_to_keyval(ord(c))
                self.key_raw(sym, True); time.sleep(0.008); self.key_raw(sym, False); time.sleep(0.012)
        elif text:
            old = subprocess.run(["wl-paste", "-n"], capture_output=True, timeout=3).stdout
            subprocess.run(["wl-copy", "--", text], timeout=3)
            time.sleep(0.12); self.key("ctrl+shift+v" if mode == "terminal" else "ctrl+v"); time.sleep(0.35)
            subprocess.run(["wl-copy"], input=old, timeout=3)          # give him his clipboard back
        if enter:
            time.sleep(0.05); self.key("Return")

    # ---- command dispatch
    def handle(self, cmd, a):
        self.last_cmd = time.time()
        if cmd in ("look", "zoom"):
            self.t_look = time.time()
        if cmd in ("click", "drag"):
            self.t_click = time.time()
        if cmd in ("type", "key") and self.t_click > self.t_look and " ".join(a).lower() not in ("escape", "esc"):
            raise RuntimeError("SAFETY: you clicked but haven't looked since. Run `look` (or `zoom`) to confirm the "
                               "right window/field has focus, then type.")
        f = lambda i: float(a[i])
        if cmd == "look": return self.look()
        if cmd == "zoom": return self.zoom(f(0), f(1), f(2), f(3))
        if cmd == "status": return f"controlling screen {self.sw}x{self.sh}; last look {self.look_size[0]}x{self.look_size[1]}"
        if cmd == "click": self.click(f(0), f(1), a[2] if len(a) > 2 else "left")
        elif cmd == "move": self.move(f(0), f(1))
        elif cmd == "drag": self.drag(f(0), f(1), f(2), f(3))
        elif cmd == "scroll": self.scroll(f(0), f(1), a[2], a[3] if len(a) > 3 else 3)
        elif cmd == "type": self.type(list(a))
        elif cmd == "key": self.key(" ".join(a))
        else: raise RuntimeError(f"unknown command {cmd}")
        return "ok"


def serve():
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # run the cleanup in `finally`
    h = Hands()
    try:
        h.start()
    except Exception as e:
        log(f"START FAILED: {e}")
        open(os.path.join(DIR, "start.err"), "w").write(str(e))
        sys.exit(1)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK); os.chmod(SOCK, 0o600); srv.listen(4); srv.settimeout(1.0)
    open(PIDF, "w").write(str(os.getpid()))
    ctx = h.GLib.MainContext.default()
    try:
        while True:
            while ctx.pending():
                ctx.iteration(False)
            if os.path.exists(STOPF) or (time.time() - h.last_cmd > IDLE_EXIT and not held()):
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    req = json.loads(conn.makefile().readline())
                    if req.get("cmd") == "release":
                        conn.sendall(b'{"ok": true, "out": "released"}\n')
                        break
                    if os.path.exists(STOPF):
                        raise RuntimeError("hands are STOPPED by the owner")
                    with h.lock:
                        res = {"ok": True, "out": h.handle(req["cmd"], req.get("args", []))}
                except Exception as e:
                    res = {"ok": False, "out": str(e)}
                conn.sendall((json.dumps(res) + "\n").encode())
                if req.get("cmd") not in ("look", "zoom", "status"):
                    shown = req.get("args", [])
                    if req.get("cmd") == "type":             # what was typed stays out of the log (privacy)
                        shown = [x if x.startswith("--") else f"<{len(x)} chars>" for x in shown]
                    log(f"{'OK ' if res['ok'] else 'ERR'} {req.get('cmd')} {json.dumps(shown)[:200]}")
    finally:
        h.close()
        for p in (SOCK, PIDF):
            try: os.unlink(p)
            except OSError: pass


# =====================================================================  client
def held():
    """True while a hands job that asked to keep the daemon is still alive."""
    alive = False
    for f in glob.glob(os.path.join(DIR, "hold-*")):
        try:
            os.kill(int(f.rsplit("-", 1)[1]), 0); alive = True
        except (OSError, ValueError):
            try: os.unlink(f)
            except OSError: pass
    return alive


def in_job():
    return bool(os.environ.get("JARVIS_SANDBOX") or os.environ.get("JARVIS_WORK_DIR"))


def enter_guard(cmd, rest):
    """Enter pressed while a Brave form has focus: ask the page (through the Brave link) whether that submits
    something final. Returns a refusal text, or None."""
    text = " ".join(rest)
    presses = (cmd == "key" and any(k.lower() in ("return", "enter", "kp_enter") for c in text.split() for k in c.split("+"))) or \
              (cmd == "type" and (text.endswith("\n") or text.endswith("\\n")))
    if not presses:
        return None
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "browser"))
        import jarvis_browser
        res = jarvis_browser.call("enter-check", {})
    except Exception:
        return None
    out = res.get("out") if res.get("ok") else None
    if isinstance(out, dict) and out.get("danger"):
        return (f"NEEDS_CONFIRMATION: pressing Enter here would {out['danger']}. Ask the owner; only after his approval "
                f"repeat the command with --confirmed.")
    return None


def daemon_pid():
    try:
        pid = int(open(PIDF).read())
        if os.environ.get("JARVIS_SANDBOX"):       # jobs have their own process namespace: ask the socket instead
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2)
            s.connect(SOCK); s.close()
            return pid
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


def call(cmd, args):
    if os.path.exists(STOPF):
        return False, "hands are STOPPED by the owner (kill switch). Do not continue; report that you were stopped."
    if not daemon_pid():
        if os.environ.get("JARVIS_SANDBOX"):
            return False, "the hands daemon is not running (it is started by jarvis-job, outside the job's sandbox). Report this."
        for p in ("start.err", "sock"):
            try: os.unlink(os.path.join(DIR, p))
            except OSError: pass
        os.makedirs(DIR, mode=0o700, exist_ok=True)
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_serve"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=open(os.path.join(DIR, "daemon.err"), "a"),
                         start_new_session=True)
        first = not os.path.exists(TOKEN)
        end = time.time() + (180 if first else 30)
        if first:
            print("GNOME is asking for remote-control permission — the owner must click Allow/Share once.", file=sys.stderr)
        while time.time() < end and not os.path.exists(SOCK):
            err = os.path.join(DIR, "start.err")
            if os.path.exists(err):
                return False, open(err).read()
            time.sleep(0.2)
        if not os.path.exists(SOCK):
            return False, "hands daemon did not start (permission dialog not answered?)"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(120)
    s.connect(SOCK)
    s.sendall((json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
    res = json.loads(s.makefile().readline())
    return res["ok"], res["out"]


def stop():
    open(STOPF, "w").write(datetime.now().isoformat())
    pid = daemon_pid()
    log("STOP (kill switch)")
    if pid:
        time.sleep(1.2)
        if daemon_pid():
            os.kill(pid, 15)
    print("hands stopped — Jarvis has no control of the mouse/keyboard now")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help", "help"):
        print(__doc__); return
    cmd, rest = a[0], a[1:]
    if cmd == "_serve":
        return serve()
    if cmd == "stop":
        return stop()
    if cmd == "arm":
        if in_job():
            print("refused: only the owner (or jarvis-job, when it starts a hands job) can arm the hands"); sys.exit(1)
        try: os.unlink(STOPF)
        except OSError: pass
        log("ARM"); print("hands armed"); return
    if cmd == "hold":                              # jarvis-job: keep the daemon up for the whole hands job
        if in_job() or not rest or not rest[0].isdigit():
            sys.exit(1)
        os.makedirs(DIR, mode=0o700, exist_ok=True)
        open(os.path.join(DIR, f"hold-{rest[0]}"), "w").close()
        ok, out = call("status", [])
        print(out); sys.exit(0 if ok else 1)
    if cmd == "release":
        if daemon_pid():
            call("release", [])
            log("RELEASE (job finished)")
        print("released — Jarvis has no control of the screen now"); return
    if cmd == "wait":
        time.sleep(min(float(rest[0]) if rest else 1.0, 30)); print("ok"); return
    if cmd == "status" and not daemon_pid():
        print("STOPPED" if os.path.exists(STOPF) else "idle (no control right now)"); return
    need = {"zoom": 4, "click": 2, "move": 2, "drag": 4, "scroll": 3, "type": 1, "key": 1}
    if cmd not in ("look", "status") and (cmd not in need or len(rest) < need[cmd]):
        print(__doc__); sys.exit(2)
    confirmed = "--confirmed" in rest
    rest = [x for x in rest if x != "--confirmed"]
    if cmd in ("key", "type") and not confirmed:
        why = enter_guard(cmd, rest)
        if why:
            log(f"BLOCKED {cmd} (Enter on a final form)"); print(why); sys.exit(1)
    ok, out = call(cmd, rest)
    print(out)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
