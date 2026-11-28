#!/usr/bin/python3
"""jarvis-screen — grab one frame of the screen so Jarvis can look at it (only when asked).

  jarvis-screen            -> prints the path of a fresh screenshot (PNG, max 1600 px wide)

Uses GNOME's screen-sharing portal (ScreenCast) with a *remembered* permission:
the first time GNOME shows its "Share screen" dialog — pick the screen and keep
"Remember this selection" on. After that it works silently (the permission token is
saved in ~/.local/state/jarvis/screen/token). Revoke any time: delete that file.
The orb hides itself for the shot. Only the latest shot is kept (overwritten).
"""
import os, subprocess, sys, time
import gi
gi.require_version("Gio", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

DIR = os.path.expanduser("~/.local/state/jarvis/screen")
OUT = os.path.join(DIR, "latest.png")
TOKEN = os.path.join(DIR, "token")
ORB = os.path.expanduser("~/.local/bin/jarvis-orb")
PORTAL, PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
SC = "org.freedesktop.portal.ScreenCast"

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
SENDER = bus.get_unique_name()[1:].replace(".", "_")
_n = 0


def request(method, args_fmt, args, timeout=120):
    """Call a portal method that answers through a Request.Response signal."""
    global _n
    _n += 1
    token = f"jarvis{os.getpid()}_{_n}"
    handle = f"{PATH}/request/{SENDER}/{token}"
    loop, out = GLib.MainLoop(), {}

    def on_resp(_c, _s, _p, _i, _sig, params):
        out["code"], out["res"] = params.unpack()
        loop.quit()
    sub = bus.signal_subscribe(PORTAL, "org.freedesktop.portal.Request", "Response", handle, None,
                               Gio.DBusSignalFlags.NO_MATCH_RULE, on_resp)
    opts = args[-1]
    opts["handle_token"] = GLib.Variant("s", token)
    bus.call_sync(PORTAL, PATH, SC, method, GLib.Variant(args_fmt, tuple(args)), None, Gio.DBusCallFlags.NONE, -1, None)
    GLib.timeout_add_seconds(timeout, loop.quit)
    loop.run()
    bus.signal_unsubscribe(sub)
    if out.get("code") != 0:
        raise RuntimeError("screen sharing was cancelled or denied" if "code" in out else "no answer from GNOME")
    return out["res"]


def grab():
    os.makedirs(DIR, exist_ok=True)
    res = request("CreateSession", "(a{sv})", [{"session_handle_token": GLib.Variant("s", f"jarvis_s{os.getpid()}")}])
    session = res["session_handle"]
    try:
        sel = {"types": GLib.Variant("u", 1), "multiple": GLib.Variant("b", False),
               "cursor_mode": GLib.Variant("u", 2), "persist_mode": GLib.Variant("u", 2)}
        if os.path.exists(TOKEN):
            sel["restore_token"] = GLib.Variant("s", open(TOKEN).read().strip())
        request("SelectSources", "(oa{sv})", [session, sel])
        started = request("Start", "(osa{sv})", [session, "", {}])
        if started.get("restore_token"):
            with open(TOKEN, "w") as f:
                f.write(started["restore_token"])
            os.chmod(TOKEN, 0o600)
        node = started["streams"][0][0]
        ret, fds = bus.call_with_unix_fd_list_sync(PORTAL, PATH, SC, "OpenPipeWireRemote",
                                                   GLib.Variant("(oa{sv})", (session, {})), None,
                                                   Gio.DBusCallFlags.NONE, -1, None, None)
        fd = fds.get(ret.unpack()[0])
        Gst.init(None)
        pipe = Gst.parse_launch(f"pipewiresrc fd={fd} path={node} always-copy=true num-buffers=4 ! videoconvert ! "
                                f"videoscale ! video/x-raw,width=[1,1600] ! pngenc snapshot=false ! multifilesink location={DIR}/f%d.png")
        pipe.set_state(Gst.State.PLAYING)
        pipe.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        frames = sorted((f for f in os.listdir(DIR) if f.startswith("f") and f.endswith(".png")),
                        key=lambda f: int(f[1:-4]))
        if not frames:
            raise RuntimeError("no frame captured")
        os.replace(os.path.join(DIR, frames[-1]), OUT)  # last frame = fully drawn
        for f in frames[:-1]:
            os.unlink(os.path.join(DIR, f))
    finally:
        try:
            bus.call_sync(PORTAL, session, "org.freedesktop.portal.Session", "Close", None, None,
                          Gio.DBusCallFlags.NONE, -1, None)
        except Exception:
            pass
    return OUT


def main():
    subprocess.run([ORB, "--peek"], timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # hide the orb for the shot
    time.sleep(0.6)
    try:
        print(grab())
    except Exception as e:
        print(f"screenshot failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
