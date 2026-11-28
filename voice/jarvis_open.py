#!/usr/bin/env python3
"""jarvis-open — open anything by name: app, website, file or folder.

  jarvis-open spotify            app (matches installed .desktop apps by name)
  jarvis-open https://...        website (default browser)
  jarvis-open youtube.com        domain -> https://
  jarvis-open ~/Documents        path
  jarvis-open "net302"           folder search under ~ (Claude Projects, Projects, University, Documents, Downloads)
  jarvis-open --apps             list installed app names
Prints what it opened, exit 1 if nothing matched.
"""
import configparser, os, re, shutil, subprocess, sys
from pathlib import Path

HOME = Path.home()
APP_DIRS = [Path("/usr/share/applications"), HOME / ".local/share/applications",
            Path("/var/lib/snapd/desktop/applications"), Path("/var/lib/flatpak/exports/share/applications"),
            HOME / ".local/share/flatpak/exports/share/applications"]
SEARCH_ROOTS = [HOME / "Claude Projects", HOME / "Projects", HOME / "University", HOME / "Documents",
                HOME / "Downloads", HOME / "Desktop", HOME / "Pictures", HOME / "Videos", HOME / "Music"]
SKIP = {"node_modules", ".git", ".venv", "__pycache__", ".cache", "dist", "build"}
JARVIS_REPO = Path(__file__).resolve().parent.parent      # its inner folders (browser/, planner/, tasks/…) are never what he means


def browser_cmd(url):
    """Open URLs in a NEW browser window: GNOME brings new windows to the front, while a new tab in an
    existing window stays hidden behind other windows (that's why "YouTube is open" showed nothing)."""
    try:
        desk = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True).stdout.strip()
    except Exception:
        desk = ""
    d = desk.lower()
    for key, exe in (("brave", "brave"), ("chrom", "google-chrome"), ("chromium", "chromium"), ("firefox", "firefox")):
        if key in d and shutil.which(exe):
            return [exe, "--new-window", url]
    return ["xdg-open", url]


def clean_env():
    """Jarvis runs inside Electron, which rewrites desktop variables for its children
    (XDG_CURRENT_DESKTOP=Unity, GDK_BACKEND=x11, CHROME_DESKTOP=jarvis-orb.desktop). Apps launched
    with those start in the wrong mode / think they are Jarvis, so undo that."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ELECTRON_", "CHROME_", "JARVIS_", "GDK_BACKEND", "BAMF_", "GIO_LAUNCHED"))}
    if os.environ.get("ORIGINAL_XDG_CURRENT_DESKTOP"):
        env["XDG_CURRENT_DESKTOP"] = os.environ["ORIGINAL_XDG_CURRENT_DESKTOP"]
    env.pop("ORIGINAL_XDG_CURRENT_DESKTOP", None)
    return env


def launch(cmd):
    if os.environ.get("JARVIS_DRY"):
        print("[dry]", " ".join(cmd)); return
    env = clean_env()
    if shutil.which("systemd-run"):
        # its own systemd *scope* (like GNOME does when you click an app): fully detached from Jarvis,
        # and it stays alive after the launcher exits (a transient *service* would kill it)
        cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"] + cmd
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         env=env, start_new_session=True, text=True)
    try:
        if p.wait(timeout=1.5) != 0:   # quick failure (bad command) -> report it
            print(f"launch failed: {p.stderr.read().strip()[:200]}"); sys.exit(1)
    except subprocess.TimeoutExpired:
        pass                           # still running = launched fine


def apps():
    out = {}
    for d in APP_DIRS:
        if not d.is_dir():
            continue
        for f in d.glob("*.desktop"):
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                cp.read(f, encoding="utf-8")
                e = cp["Desktop Entry"]
            except Exception:
                continue
            if e.get("NoDisplay", "false").lower() == "true" or e.get("Type", "Application") != "Application":
                continue
            out.setdefault(f.stem, {"name": e.get("Name", f.stem), "generic": e.get("GenericName", ""),
                                    "keywords": e.get("Keywords", ""), "file": str(f)})
    return out


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def find_app(q):
    q = norm(q)
    A = apps_cache or apps()
    best, score = None, 0
    for did, a in A.items():
        name = norm(a["name"]); idn = norm(did)
        s = 0
        if q == name or q == idn.split(" ")[-1]:
            s = 100
        elif name.startswith(q):
            s = 80
        elif q in name.split():
            s = 70
        elif q in name or q in idn:
            s = 60
        elif q in norm(a["generic"]) or q in norm(a["keywords"]):
            s = 30
        if s > score or (s == score and s and best and len(name) < len(norm(A[best]["name"]))):
            best, score = did, s
    return best if score else None


def find_folder(q):
    qn = norm(q)
    hits = []
    for root in SEARCH_ROOTS:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP and d != "_external" and not d.startswith(".")]   # _external = third-party clones
            if Path(dirpath) == JARVIS_REPO or JARVIS_REPO in Path(dirpath).parents:
                dirnames[:] = []; continue
            if len(Path(dirpath).parts) - base_depth > 4:
                dirnames[:] = []
                continue
            # files only when he named one with its extension ("report.pdf"); a bare word is a folder name
            files_ok = [f for f in filenames if "." in q and q.lower() in f.lower()]
            for name in dirnames + files_ok:
                n = norm(name)
                if qn == n or qn in n or name in files_ok:
                    p = Path(dirpath) / name
                    hits.append((0 if qn == n else 1, 0 if p.is_dir() else 1, len(p.parts), str(p)))
    return sorted(hits)[0][3] if hits else None


apps_cache = {}


def main():
    global apps_cache
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    if sys.argv[1] == "--apps":
        print("\n".join(sorted({a["name"] for a in apps().values()}))); return
    q = " ".join(sys.argv[1:]).strip()
    if re.match(r"^https?://", q):
        launch(browser_cmd(q)); print(f"opened {q} in a new browser window"); return
    # a path only when it is written like one (~/x, /x, ./x, a/b). A bare word such as "browser" or "tasks" is an
    # app or a folder NAME, even if a folder with that name happens to sit in the current directory.
    pathlike = q.startswith(("~", "/", "./", "../")) or ("/" in q and " " not in q.split("/")[0])
    p = Path(os.path.expanduser(q))
    if pathlike and p.exists():
        launch(["xdg-open", str(p)]); print(f"opened {p}"); return
    if re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", q) and not (pathlike and p.exists()) and not re.search(r"\.(pdf|docx?|xlsx?|pptx?|txt|md|png|jpe?g|zip|py|js|html|csv|json)$", q, re.I):
        launch(browser_cmd("https://" + q)); print(f"opened https://{q} in a new browser window"); return
    apps_cache = apps()
    a = find_app(q)
    if a:
        launch(["gtk-launch", a]); print(f"launched app {apps_cache[a]['name']}"); return
    f = find_folder(q)
    if f:
        launch(["xdg-open", f]); print(f"opened {f}"); return
    if p.exists() and JARVIS_REPO not in p.resolve().parents:      # last resort: a plain name that exists right here
        launch(["xdg-open", str(p.resolve())]); print(f"opened {p.resolve()}"); return
    print(f"nothing found for '{q}'"); sys.exit(1)


if __name__ == "__main__":
    main()
