#!/usr/bin/env python3
"""Jarvis sandbox — the real isolation layer for jobs and learned skills (bubblewrap).

A job's whole process tree (Claude Code, its shell commands, its file tools, its hooks) runs where:
  - the home folder is EMPTY (a throw-away tmpfs). Only an allow-list is put back: the job folder (read-write),
    the toolchains (read-only), the package caches (read-write) and the Jarvis repo (read-only, for the hooks).
    Documents, other projects' .env files, ~/.config, shell history, Telegram, browser profiles… are not there.
  - Claude Code gets its OWN config folder per job (~/.claude and ~/.claude.json inside the sandbox are the job's
    private copies). The real ~/.claude, ~/.claude.json, settings, rules, memory and MCP list are never mounted,
    so a job can't plant anything that a later normal Claude session would run or trust. Only the Claude login
    (claudeAiOauth — not the Gmail/Drive connector tokens) is copied in, by jarvis-job.
  - the rest of the disk is read-only; /tmp, /var/tmp, /media and /mnt are private and empty,
  - it has its own process, IPC and hostname namespaces (it can't see or signal his processes),
  - claude/agy workers have no desktop session (no bus, display, keyring or audio sockets).
The pattern list in jarvis_brakes.py is only a second layer on top of this.

  jarvis_sandbox.py [--worker claude|agy|hands] [--unlock push,deploy] [--claude-home DIR] [--browser-token FILE]
                    --work DIR -- command...
      run a command inside the sandbox (used by the tests and for debugging)
  jarvis_sandbox.py --check       exit 0 if bubblewrap works on this machine
"""
import os, shutil, subprocess, sys
from pathlib import Path

HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
STATE = HOME / ".local/state/jarvis"
BWRAP = shutil.which("bwrap") or "/usr/bin/bwrap"

# put back READ-ONLY into the empty home: toolchains and plain tool config (no tokens in any of these)
TOOLCHAINS = [".local/bin", ".local/lib", ".local/share/claude", ".local/share/fnm", ".local/state/fnm_multishells",
              ".local/opt", ".nvm", ".volta", ".bun/bin", ".deno/bin", ".cargo/bin", ".rustup", ".pyenv", "go/bin",
              ".sdkman/candidates", ".dotnet", ".gitconfig", ".config/git/ignore"]
# put back WRITABLE: package caches, so installs keep working and stay fast
CACHE_DIRS = [".npm/_cacache", ".cache/pip", ".cache/uv", ".cache/ms-playwright", ".cache/ms-playwright-go",
              ".cache/node-gyp", ".cache/prisma", ".cache/prisma-nodejs", ".cache/pre-commit", ".cache/electron",
              ".cache/ccache", ".cache/pnpm", ".cache/yarn", ".cache/typescript", ".cache/go-build", ".cache/deno",
              ".cache/puppeteer", ".cache/Cypress", ".local/share/uv", ".local/share/pnpm", ".bun/install",
              ".cargo/registry", ".gradle/caches", ".m2/repository"]
# only with a push/deploy approval for this one turn
CRED_DIRS = [".ssh", ".config/gh", ".docker", ".local/share/com.vercel.cli", ".config/netlify", ".fly"]
CRED_FILES = [".git-credentials"]
# private, empty folders over these (other disks, other users)
HIDE_ROOT = ["/tmp", "/var/tmp", "/home", "/media", "/mnt", "/run/media", "/srv"]
# variables that would hand a job the desktop session
SESSION_ENV = ["DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY", "SSH_AUTH_SOCK",
               "GNOME_KEYRING_CONTROL", "GPG_AGENT_INFO", "SSH_AGENT_PID", "PULSE_SERVER"]


def available():
    try:
        return subprocess.run([BWRAP, "--ro-bind", "/", "/", "--", "/bin/true"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def unsafe_work(work):
    """Why this folder can't be a job's writable folder (None = fine)."""
    w = Path(os.path.realpath(os.path.expanduser(str(work))))
    home = Path(os.path.realpath(HOME))
    if w == home or w in home.parents or w == Path("/"):
        return "the home folder (or a parent of it) can't be a job folder — pick the project's own folder"
    try:
        rel = w.relative_to(home)
    except ValueError:
        return None if str(w).startswith(("/tmp/", "/var/tmp/", "/mnt/", "/media/")) else f"{w} is outside the home folder"
    top = rel.parts[0]
    if top.startswith(".") and not str(rel).startswith(".local/state/jarvis/work"):
        return f"~/{top} is a config folder, not a project folder"
    repo = Path(os.path.realpath(REPO))
    if w == repo or repo in w.parents or w in repo.parents:
        return "Jarvis can't change its own code through a job (edit the Personal Assistant repo in a normal Claude session)"
    return None


def skill_argv(ro=()):
    """Sandbox for a learned skill's run.sh: the home folder is EMPTY except Jarvis's own tools (read-only);
    nothing on disk is writable; the desktop session is there because skills drive Brave and apps."""
    run = f"/run/user/{os.getuid()}"
    a = [BWRAP, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
         "--tmpfs", str(HOME)]
    show = [REPO, HOME / ".local/bin", HOME / ".local/share/applications", HOME / ".config/mimeapps.list",
            STATE / "browser", STATE / "hands", STATE / "senses", *ro]
    for p in show:
        if Path(p).exists():
            a += ["--ro-bind", str(p), str(p)]
    if os.path.isdir(run):
        a += ["--bind", run, run]
    return a + ["--setenv", "JARVIS_SANDBOX", "skill", "--chdir", "/tmp", "--"]


def argv(work, worker="claude", unlock=(), rw=(), env=None, chdir=None, ro=(), claude_home=None, browser_token=None):
    """bwrap command prefix (list) that confines whatever is appended after it.
    claude_home: the job's private Claude config folder (holds .claude/ and .claude.json) — mounted as ~/.claude
    and ~/.claude.json. browser_token: a file holding the job's limited Brave-bridge token (claude worker)."""
    work = os.path.realpath(str(work))
    run = f"/run/user/{os.getuid()}"
    a = [BWRAP, "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
         "--hostname", "jarvis-job", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for d in HIDE_ROOT:
        if os.path.isdir(d):
            a += ["--tmpfs", d]
    a += ["--tmpfs", str(HOME)]                                      # 1. an empty home
    ex = lambda rel: (HOME / rel).exists()
    is_dir = lambda rel: (HOME / rel).is_dir()

    # 2. toolchains (read-only) and caches (writable)
    for rel in TOOLCHAINS:
        if ex(rel):
            a += ["--ro-bind", str(HOME / rel), str(HOME / rel)]
    for rel in CACHE_DIRS:
        if is_dir(rel):
            a += ["--bind", str(HOME / rel), str(HOME / rel)]
    if REPO.is_dir():                                                # the brakes hook and jarvis-* tools live here
        a += ["--ro-bind", str(REPO), str(REPO)]

    # 3. credentials only for an approved push/deploy turn
    if {"push", "deploy"} & set(unlock):
        for rel in CRED_DIRS:
            if is_dir(rel):
                a += ["--ro-bind", str(HOME / rel), str(HOME / rel)]
        for rel in CRED_FILES:
            if ex(rel) and not is_dir(rel):
                a += ["--ro-bind", str(HOME / rel), str(HOME / rel)]

    # 4. per-worker state
    env = dict(os.environ if env is None else env)
    if worker in ("claude", "hands") and claude_home:
        ch = Path(claude_home)
        (ch / ".claude").mkdir(parents=True, exist_ok=True)
        if not (ch / ".claude.json").exists():
            (ch / ".claude.json").write_text('{"hasCompletedOnboarding": true}\n')
        a += ["--bind", str(ch / ".claude"), str(HOME / ".claude"), "--bind", str(ch / ".claude.json"), str(HOME / ".claude.json")]
    if worker == "hands":                                            # it drives the screen and Brave by design
        for sub in ("browser", "hands", "senses"):
            if (STATE / sub).exists():
                a += ["--ro-bind", str(STATE / sub), str(STATE / sub)]
    elif worker == "claude" and browser_token and os.path.exists(str(browser_token)):
        a += ["--ro-bind", str(browser_token), str(STATE / "browser/token")]     # limited: its own tabs, local pages
    if worker == "agy" and is_dir(".gemini"):
        a += ["--bind", str(HOME / ".gemini"), str(HOME / ".gemini")]
        if (HOME / ".gemini/.env").exists():                         # his free Gemini API key is not agy's business
            a += ["--ro-bind", "/dev/null", str(HOME / ".gemini/.env")]

    # 5. desktop session: only the hands worker (it drives the screen anyway)
    if worker == "hands":
        if os.path.isdir(run):
            a += ["--bind", run, run]
    else:
        if os.path.isdir(run):
            a += ["--tmpfs", run]
        # Antigravity keeps its login in the desktop keyring, reached over the session bus. It gets that one socket
        # (no display, no Wayland); it cannot run shell commands, so it can't use the bus to start programs.
        agy_bus = worker == "agy" and os.path.exists(run + "/bus")
        if agy_bus:
            a += ["--bind", run + "/bus", run + "/bus"]
        creds_ok = bool({"push", "deploy"} & set(unlock))
        for k in SESSION_ENV:
            if k == "DBUS_SESSION_BUS_ADDRESS" and agy_bus:
                continue
            if k == "SSH_AUTH_SOCK" and creds_ok and env.get(k) and os.path.exists(env[k]):
                a += ["--bind", env[k], env[k]]
                continue
            env.pop(k, None)
            a += ["--unsetenv", k]

    # 6. the work folder (last, so it wins over anything above); an existing repo's hooks/config stay read-only
    #    so a job can't plant code that runs later when the owner uses git himself
    a += ["--bind", work, work]
    for rel in (".git/hooks", ".git/config"):
        p = os.path.join(work, rel)
        if os.path.exists(p):
            a += ["--ro-bind", p, p]
    for p in rw:
        if os.path.exists(str(p)):
            a += ["--bind", str(p), str(p)]
    for p in ro:
        if os.path.exists(str(p)):
            a += ["--ro-bind", str(p), str(p)]
    a += ["--setenv", "HOME", str(HOME), "--setenv", "JARVIS_SANDBOX", worker, "--chdir", chdir or work]
    return a + ["--"]


def main():
    a = sys.argv[1:]
    if a[:1] == ["--check"]:
        ok = available()
        print("bubblewrap sandbox: " + ("ok" if ok else "NOT available (sudo apt install bubblewrap)"))
        sys.exit(0 if ok else 1)
    worker, unlock, work, ch, bt = "claude", [], None, None, None
    while a and a[0] != "--":
        if a[0] == "--worker": worker = a[1]
        elif a[0] == "--claude-home": ch = a[1]
        elif a[0] == "--browser-token": bt = a[1]
        elif a[0] == "--unlock": unlock = [x for x in a[1].split(",") if x]
        elif a[0] == "--work": work = a[1]
        else:
            print(__doc__); sys.exit(2)
        a = a[2:]
    if not work or len(a) < 2:
        print(__doc__); sys.exit(2)
    why = unsafe_work(work)
    if why:
        sys.exit(f"refused: {why}")
    os.execv(BWRAP, argv(work, worker, unlock, claude_home=ch, browser_token=bt) + a[1:])


if __name__ == "__main__":
    main()
