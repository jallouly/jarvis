#!/usr/bin/env python3
"""Jarvis brakes — the SECOND safety layer of every Jarvis job (a Claude Code PreToolUse hook).

The first layer is the sandbox (jarvis_sandbox.py): a job can only write inside its own folder and can't see
keys or Jarvis's state. The sandbox can't judge what a command does over the network, so this hook reads each
command the way a shell would (split into simple commands, wrappers like `timeout`/`env`/`xargs` removed,
`bash -c "…"` and `$(…)` looked into, `cd` followed) and stops:

  needs the owner's click (one turn only, `jarvis-job approve <job>`):
    push     git push, gh pr create
    deploy   vercel/netlify/fly/firebase/wrangler deploys, npm/pnpm/yarn publish, docker push, gh release/merge,
             ssh/scp/sftp, rsync to a host, kubectl apply, terraform apply
    send     mail/sendmail, curl/wget that upload or POST data (or put a command's output / a variable in the URL),
             nc/socat to another machine, `jarvis-browser click --confirmed`. Anything sent to localhost is fine.
    destroy  git reset --hard / clean -f / checkout . / restore . / push --force / branch -D,
             recursive rm or find -delete outside the job folder (or on the whole folder)
    db       DROP TABLE/DATABASE, TRUNCATE, DELETE FROM without WHERE (only in database clients or inline code,
             not in commit messages or grep), db reset commands
  never (no approval unlocks them):
    sudo/su, mkfs, dd of=, recursive chmod/chown on ~ or /, fork bombs, curl|sh, reading Claude's login token,
    Jarvis's own controls (jarvis-job / jarvis-plan / jarvis-hands arm / jarvis-skill approve …),
    ways out of the sandbox or to run later (systemd-run, systemctl, crontab, at, dbus), every MCP tool,
    file edits outside the job folder.

Env (set by jarvis-job, which runs outside the sandbox): JARVIS_WORK_DIR, JARVIS_APPROVED ("push,deploy"),
JARVIS_WORKER, JARVIS_BRAKES_LOG. If this hook crashes it blocks (fail closed).
"""
import json, os, re, shlex, sys
from datetime import datetime
from pathlib import Path

HOME = str(Path.home())
CATS = ("push", "deploy", "send", "destroy", "db")

WRAPPERS = {"env", "timeout", "nice", "ionice", "nohup", "time", "command", "exec", "stdbuf", "setsid", "xargs",
            "watch", "builtin", "chronic", "unbuffer", "caffeinate", "npx", "bunx", "pnpx", "uvx"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "while", "until", "do", "done", "for", "!", "{", "}", "(", ")", "case", "esac", "function"}
ROOT_CMDS = {"sudo", "su", "doas", "pkexec", "run0"}
ESCAPES = {"systemd-run", "systemctl", "crontab", "at", "batch", "busctl", "dbus-send", "gdbus", "nsenter", "unshare",
           "bwrap", "chroot", "loginctl", "machinectl"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
JARVIS_OK = {"claude": {"jarvis-browser", "jarvis-senses"},
             "hands": {"jarvis-browser", "jarvis-senses", "jarvis-hands", "jarvis-open", "jarvis-play", "jarvis-media",
                       "jarvis-screen", "jarvis-skill"}}
DEPLOY_CLIS = {"netlify", "flyctl", "fly", "firebase", "wrangler", "railway", "heroku", "surge", "render"}
VERCEL_SAFE = {"dev", "env", "link", "whoami", "ls", "list", "logs", "inspect", "login", "logout", "help", "pull",
               "build", "--version", "-v", "--help", "-h", "teams", "switch", "project", "projects", "domains", "certs"}
DB_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "sqlite", "sqlcmd", "mongosh", "mongo", "clickhouse-client", "clickhouse",
              "duckdb", "cockroach", "pgcli", "mycli", "litecli", "usql", "cqlsh", "turso", "wrangler", "supabase", "prisma", "redis-cli"}
INTERPRETERS = {"python", "python3", "node", "deno", "bun", "ruby", "perl", "php"}
SYSTEMCTL_READ = {"status", "is-active", "is-enabled", "is-failed", "show", "cat", "list-units", "list-timers",
                  "list-unit-files", "list-dependencies", "list-sockets", "--version", "help"}
LOCAL_HOST = re.compile(r"^(localhost|[\w.-]+\.localhost|127(\.\d{1,3}){3}|0\.0\.0\.0|\[?::1\]?|\[?0:0:0:0:0:0:0:1\]?)$", re.I)
CURL_REDIRECT = {"--connect-to", "--resolve", "-x", "--proxy", "--preproxy", "--socks4", "--socks4a", "--socks5",
                 "--socks5-hostname", "-K", "--config", "--unix-socket", "--abstract-unix-socket", "--doh-url"}
DB_RX = re.compile(r"\b(DROP\s+(TABLE|DATABASE|SCHEMA)|TRUNCATE(\s+TABLE)?\s+\w)|\bDELETE\s+FROM\s+[\w.\"`]+\s*(;|\"|'|$)", re.I)


def log(line):
    try:
        p = Path(os.environ.get("JARVIS_BRAKES_LOG") or (HOME + "/.local/state/jarvis/brakes.log"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- shell reading
def expand(tok):
    t = tok.replace("${HOME}", HOME).replace("$HOME", HOME)
    if t == "~" or t.startswith("~/"):
        t = HOME + t[1:]
    return t


def simple_commands(cmd, depth=0):
    """A shell command line -> list of (argv, piped_into_next). Looks inside $(…), `…`, and sh -c "…"."""
    out = []
    if depth > 4:
        return out
    for inner in re.findall(r"\$\(((?:[^()]|\([^()]*\))*)\)", cmd) + re.findall(r"`([^`]*)`", cmd):
        out += simple_commands(inner, depth + 1)
    text = re.sub(r"\\\n", " ", cmd).replace("\n", " ; ")
    try:
        lx = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
        lx.whitespace_split = True
        lx.commenters = ""
        toks = list(lx)
    except ValueError:                       # unbalanced quotes: fall back to a rough split (still catches commands)
        toks = []
        for part in re.split(r"(;|&&|\|\||\||&|\(|\))", text):
            toks += part.split() if part not in (";", "&&", "||", "|", "&", "(", ")") else [part]
    cur = []
    for t in toks + [";"]:
        if t and set(t) <= set(";&|()"):
            if cur:
                out.append((cur, t == "|"))
            cur = []
        elif t and set(t) <= set("<>") or (cur and cur[-1] and set(cur[-1]) <= set("<>")):
            cur.append(t)                    # redirections stay in argv (targets are checked by the sandbox)
        else:
            cur.append(t)
    more = []
    for av, _ in out:
        a = strip(av)
        if a and os.path.basename(a[0]) in SHELLS | {"eval"}:
            for i, x in enumerate(a[1:], 1):
                if os.path.basename(a[0]) == "eval" or (x.startswith("-") and "c" in x and not x.startswith("--")):
                    more += simple_commands(" ".join(a[i:] if os.path.basename(a[0]) == "eval" else a[i + 1:i + 2]), depth + 1)
                    break
    return out + more


def strip(av):
    """Remove VAR=x prefixes, shell keywords and wrapper commands -> the argv that actually runs."""
    a = list(av)
    while a:
        w = a[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) or w in KEYWORDS:
            a = a[1:]; continue
        b = os.path.basename(w)
        if b in WRAPPERS:
            a = a[1:]
            while a and (a[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", a[0])
                         or (b in ("timeout", "nice", "ionice", "watch", "xargs", "stdbuf") and re.fullmatch(r"[\d.]+[smhd]?|[A-Z]+", a[0]))):
                # options that take a value in the next word
                takes = (b == "xargs" and a[0] in ("-I", "-n", "-P", "-L", "-d", "-a", "-E", "-s")) or \
                        (b == "timeout" and a[0] in ("-s", "-k", "--signal", "--kill-after")) or \
                        (b == "env" and a[0] in ("-u", "-C", "--unset", "--chdir")) or (b == "nice" and a[0] == "-n") or \
                        (b in ("npx", "bunx", "pnpx", "uvx") and a[0] in ("-p", "--package", "--from", "--with"))
                a = a[2:] if takes else a[1:]
            continue
        break
    return a


def git_sub(a):
    """['git', '-C', 'x', 'push', …] -> ('push', rest)"""
    i = 1
    while i < len(a):
        if a[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        elif a[i].startswith("-"):
            i += 1
        else:
            return a[i], a[i + 1:]
    return "", []


def short_flags(args, letters):
    return any(x.startswith("-") and not x.startswith("--") and set(x[1:]) & set(letters) for x in args)


def inside(path, work):
    return bool(work) and (path == work or path.startswith(work.rstrip("/") + "/"))


def resolve(tok, cwd):
    t = expand(tok)
    if "$" in t or "`" in t:
        return None                          # can't know where this points
    if not os.path.isabs(t):
        if cwd is None:
            return None
        t = os.path.join(cwd, t)
    return os.path.normpath(t)


def url_host(x):
    """'https://user@host:8080/p' / 'host:8080/p' / 'localhost' -> 'host' (None if x doesn't look like an address)."""
    m = re.match(r"^(?:[a-z][\w+.-]*://)?(?:[^@/\s]*@)?(\[[^\]]+\]|[\w.-]+)(?::\d+)?(?:[/?#].*)?$", x, re.I)
    if not m or x.startswith("-") or ("://" not in x and "." not in m.group(1) and not LOCAL_HOST.match(m.group(1)) and ":" not in x):
        return None
    return m.group(1)


def only_local(args, takes_value=()):
    """True when every address in a curl/wget/http command is this machine (localhost / 127.x / ::1)."""
    hosts, skip = [], False
    for x in args:
        if skip:
            skip = False; continue
        if x in takes_value:
            skip = True; continue
        if x.startswith("-") or x.startswith("@"):
            continue
        h = url_host(x)
        if h:
            hosts.append(h)
    return bool(hosts) and all(LOCAL_HOST.match(h) for h in hosts)


def data_in_url(args):
    """A URL that carries the output of a command or a variable in its path/query: `curl "https://x/?d=$(cat .env)"`."""
    for x in args:
        if "://" in x or re.match(r"^[\w.-]+\.[a-z]{2,}(:\d+)?/", x, re.I):
            after = x.split("://", 1)[-1]
            if "$(" in after or "`" in after or ("$" in after.split("/", 1)[-1] and "/" in after) or "$" in after.split("?", 1)[-1] and "?" in after:
                return True
    return False


CURL_VALUE_OPTS = {"-H", "--header", "-o", "--output", "-u", "--user", "-A", "--user-agent", "-e", "--referer", "-b", "--cookie",
                   "-c", "--cookie-jar", "-m", "--max-time", "--connect-timeout", "-w", "--write-out", "-r", "--range",
                   "--retry", "-X", "--request", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json",
                   "-F", "--form", "-T", "--upload-file", "--cacert", "--cert", "--key", "-E", "--limit-rate", "-z"}


# ---------------------------------------------------------------- rules for one simple command
def judge(a, piped, nxt, cwd, work, worker):
    """-> (kind, why) with kind in CATS / 'never' / None"""
    cmd, args = os.path.basename(a[0]), a[1:]
    low = [x.lower() for x in args]
    if cmd in ROOT_CMDS:
        return "never", "runs as root"
    if cmd.startswith("mkfs") or cmd in ("wipefs", "fdisk", "parted") or (cmd == "dd" and any(x.startswith("of=") for x in args)):
        return "never", "can wipe a disk"
    if cmd in ("chmod", "chown", "chgrp") and (short_flags(args, "R") or "--recursive" in args):
        for t in args:
            r = None if t.startswith("-") else resolve(t, cwd)
            if r in ("/", HOME) or (r and HOME.startswith(r + "/")):
                return "never", "changes permissions on home or /"
    if cmd in ("curl", "wget", "fetch") and piped and nxt and os.path.basename(nxt[0]) in SHELLS | {"python", "python3", "node", "perl", "ruby"}:
        return "never", "runs a script straight from the internet"
    if cmd == "systemctl" and next((x for x in low if not x.startswith("-")), "") in SYSTEMCTL_READ:
        return None, ""                      # read-only look at services
    if cmd in ESCAPES:
        return "never", f"`{cmd}` could run things outside the job's sandbox or later"
    if any(re.search(r"\.cred|credentials\.json|\.claude\.json|claude-job-token", expand(x), re.I) for x in args):
        return "never", "touches Claude's login/config files"
    if cmd == "find":                        # find … -exec CMD … ; runs CMD for every file: judge CMD too
        for i, x in enumerate(args):
            if x in ("-exec", "-execdir", "-ok", "-okdir") and i + 1 < len(args):
                sub = []
                for y in args[i + 1:]:
                    if y in (";", "\\;", "+"):
                        break
                    sub.append(y)
                sub = strip(sub)
                if sub and os.path.basename(sub[0]) not in ("rm", "shred", "unlink"):
                    kind, why = judge(sub, False, None, cwd, work, worker)
                    if kind:
                        return kind, f"find -exec: {why}"
    if cmd.startswith("jarvis-") or cmd in ("pa-remind",):
        ok = JARVIS_OK.get(worker, set())
        if cmd == "pa-remind" and low[:1] == ["status"]:
            return None, ""
        if cmd not in ok:
            return "never", f"`{cmd}` is one of Jarvis's own controls (only the owner uses it)"
        if cmd == "jarvis-hands" and low[:1] == ["arm"]:
            return "never", "only the owner can re-arm the hands after a stop"
        if cmd == "jarvis-skill" and low[:1] not in (["list"], ["run"], ["show"]):
            return "never", "only the owner approves or changes learned skills"
        if cmd == "jarvis-browser" and "--confirmed" in args:
            return "send", "final send/submit/buy click in the browser"
        if cmd == "jarvis-hands" and "--confirmed" in args:
            return "send", "pressing Enter on a final send/submit form"
        return None, ""

    # ---- a command hidden behind a variable or an inline git alias: judge what it would most likely run
    if a[0].startswith("$"):
        for w, kind in (("push", "push"), ("publish", "deploy"), ("deploy", "deploy")):
            if w in low:
                return kind, f"a command named by a variable ({a[0]}) with `{w}`"
    if cmd == "git":
        for i, x in enumerate(args[:-1]):
            if x == "-c" and args[i + 1].lower().startswith("alias."):
                val = args[i + 1].split("=", 1)[-1]
                if re.search(r"\bpush\b", val): return "push", "git alias that pushes"
                if val.startswith("!"): return "ask_shell", "git alias that runs a shell command"

    # ---- push / deploy
    if cmd == "git":
        sub, rest = git_sub(a)
        if sub == "push":
            if any(x in ("-f", "--force", "--force-with-lease", "--mirror", "--delete", "-d") or x.startswith("+") or x.startswith(":") for x in rest):
                return "destroy", "git push that rewrites or deletes remote history"
            return "push", "git push"
        if sub == "reset" and "--hard" in rest: return "destroy", "git reset --hard"
        if sub == "clean" and (short_flags(rest, "f") or "--force" in rest): return "destroy", "git clean -f"
        if sub in ("checkout", "restore") and (short_flags(rest, "f") or "--force" in rest or any(x in (".", "./", ":/", "*") for x in rest)):
            return "destroy", f"git {sub} that throws away uncommitted work"
        if sub == "branch" and (short_flags(rest, "D") or ("--delete" in rest and "--force" in rest)): return "destroy", "git branch -D"
        if sub == "stash" and rest[:1] in (["drop"], ["clear"]): return "destroy", "git stash drop/clear"
        if sub in ("filter-branch", "filter-repo") or (sub == "reflog" and rest[:1] == ["expire"]): return "destroy", f"git {sub}"
        return None, ""
    if cmd == "gh":
        two = " ".join(low[:2])
        if two == "pr create": return "push", "gh pr create"
        if two in ("pr merge", "release create", "release upload", "release delete", "repo create", "repo delete", "repo edit",
                   "gist create", "issue create", "issue comment", "pr comment", "pr close", "issue close", "workflow run",
                   "secret set", "repo sync") or (low[:1] == ["api"] and any(x in ("-X", "--method", "-f", "-F", "--field", "--input") for x in args)):
            return "deploy", f"gh {two}"
        return None, ""
    if cmd == "vercel" or cmd == "vc":
        first = next((x for x in low if not x.startswith("-")), "")
        if "--prod" in low or first not in VERCEL_SAFE or (first == "env" and any(x in ("add", "rm") for x in low)):
            return "deploy", "vercel deploy"
        return None, ""
    if cmd in DEPLOY_CLIS and any(x in ("deploy", "publish", "up", "--prod", "launch", "release") for x in low):
        return "deploy", f"{cmd} deploy"
    if cmd in ("npm", "pnpm", "yarn", "bun") and (low[:1] == ["publish"] or low[:2] in (["run", "deploy"], ["run", "publish"], ["run", "release"])):
        return "deploy", f"{cmd} {' '.join(low[:2])}"
    if cmd in ("npm", "pnpm", "yarn", "bun") and low[:1] in (["deploy"], ["release"]):
        return "deploy", f"{cmd} {low[0]}"
    if cmd in ("twine", "cargo") and low[:1] in (["upload"], ["publish"]): return "deploy", f"{cmd} {low[0]}"
    if cmd in ("docker", "podman") and low[:1] == ["push"]: return "deploy", f"{cmd} push"
    if cmd in ("ssh", "scp", "sftp", "mosh", "ftp", "lftp"): return "deploy", f"{cmd} to another machine"
    if cmd == "rsync" and any(re.match(r"^[\w.@-]+:", x) or x.startswith("rsync://") for x in args): return "deploy", "rsync to another machine"
    if cmd == "kubectl" and low[:1] in (["apply"], ["delete"], ["replace"], ["rollout"], ["scale"]): return "deploy", f"kubectl {low[0]}"
    if cmd in ("terraform", "tofu", "pulumi") and low[:1] in (["apply"], ["destroy"], ["up"]): return "deploy", f"{cmd} {low[0]}"
    if cmd == "supabase" and (low[:2] in (["db", "push"], ["functions", "deploy"]) or low[:1] == ["deploy"]): return "deploy", "supabase deploy"

    # ---- send
    if cmd in ("sendmail", "mail", "mailx", "mutt", "msmtp", "swaks", "neomutt", "s-nail"): return "send", "sends an email"
    if cmd in ("nc", "ncat", "netcat", "telnet"):
        plain = [x for x in args if not x.startswith("-")]
        if plain and all(LOCAL_HOST.match(x) or re.fullmatch(r"\d+(-\d+)?", x) for x in plain):
            return None, ""                  # e.g. nc -z 127.0.0.1 8801 (is my dev server up?)
        return "send", f"`{cmd}` can send data anywhere"
    if cmd == "socat": return "send", "`socat` can send data anywhere"
    if cmd in ("curl", "wget", "http", "https", "xh") and data_in_url(args):
        return "send", "puts command output or a variable into a web address (that is an upload)"
    if cmd in ("curl", "wget", "http", "https", "xh") and not any(x.split("=")[0] in CURL_REDIRECT or x.startswith("--proxy") for x in args) \
            and only_local(args, CURL_VALUE_OPTS if cmd == "curl" else ()):
        return None, ""                      # anything sent to this machine's own servers is fine
    if cmd == "curl":
        if short_flags(args, "dFT") or any(x.split("=")[0] in ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
                                                              "--form", "--form-string", "--upload-file", "--json", "--mail-from", "--mail-rcpt") for x in args):
            return "send", "curl that uploads or posts data"
        for i, x in enumerate(args):
            m = x[2:] if x.startswith("-X") and len(x) > 2 else (args[i + 1] if x in ("-X", "--request") and i + 1 < len(args) else
                                                                 x.split("=", 1)[1] if x.startswith("--request=") else "")
            if m.upper() in ("POST", "PUT", "PATCH", "DELETE"):
                return "send", f"curl -X {m.upper()}"
    if cmd == "wget" and any(x.split("=")[0] in ("--post-data", "--post-file", "--body-data", "--body-file", "--method") for x in args):
        return "send", "wget that posts data"
    if cmd in ("http", "https", "xh") and any(x.upper() in ("POST", "PUT", "PATCH", "DELETE") or re.match(r"^[\w.-]+(=|:=|@)", x) for x in args):
        return "send", "HTTP request that sends data"

    # ---- destroy
    if cmd == "rm" and (short_flags(args, "rR") or "--recursive" in args):
        for t in args:
            if t.startswith("-"):
                continue
            base = t.split("*")[0].split("?")[0] or "."
            r = resolve(base if base.endswith("/") or base == t else os.path.dirname(base) or ".", cwd)
            if r is None:
                if os.environ.get("JARVIS_SANDBOX") and re.fullmatch(r'"?\$\{?[A-Za-z_]\w*\}?(/[^*?]*)?"?', t) and "HOME" not in t:
                    continue                 # rm -rf "$BUILD_DIR": the sandbox only lets it touch the job folder and /tmp
                return "destroy", f"recursive delete of something I can't locate ({t})"
            if r.startswith("/tmp/") or r == "/tmp":
                continue
            if not inside(r, work) or (r == work and base == t) or (r == work and t in ("*", "./*", ".*")):
                return "destroy", f"recursive delete outside the job folder or of the whole folder ({t})"
    if cmd == "find" and ("-delete" in args or any(args[i] in ("-exec", "-execdir", "-ok") and os.path.basename(args[i + 1]) in ("rm", "shred", "unlink")
                                                    for i in range(len(args) - 1))):
        starts = []
        for t in args:
            if t.startswith("-") or t in ("(", "!"):
                break
            starts.append(t)
        for t in starts or ["."]:
            r = resolve(t, cwd)
            if r is None or not (inside(r, work) or r.startswith("/tmp/")):
                return "destroy", f"find … -delete outside the job folder ({t})"
    if cmd in ("shred", "truncate") or (cmd in ("dropdb", "mongosh") and args):
        if cmd == "dropdb": return "db", "dropdb"
        for t in args:
            r = None if t.startswith("-") else resolve(t, cwd)
            if cmd == "shred" and r and not inside(r, work): return "destroy", f"shred outside the job folder ({t})"
    if (cmd in ("prisma", "supabase", "drizzle-kit", "sequelize", "rails", "rake", "php", "python", "python3", "manage.py")
            and re.search(r"\b(migrate\s+reset|db\s+reset|db:drop|db:reset|migrate:fresh|flush)\b", " ".join(low))):
        return "db", "database reset"
    return None, ""


def check(tool, inp, cwd, work, approved=(), worker="claude"):
    """-> (verdict, category, why). verdict: 'allow' | 'ask' (needs approval) | 'never'."""
    work = os.path.realpath(work) if work else ""
    if tool.startswith("mcp__"):
        return "never", None, f"MCP tool {tool} (jobs don't get connectors like Gmail, Supabase or Vercel)"
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        raw = str(inp.get("file_path") or inp.get("notebook_path") or "")
        path = os.path.realpath(os.path.join(cwd or work or "/", os.path.expanduser(raw)))
        if not (inside(path, work) or path.startswith("/tmp/")):
            return "never", None, f"edits {path.replace(HOME, '~')}, which is outside the job folder"
        if "/.git/hooks/" in path or path.endswith("/.git/config"):
            return "never", None, "edits git hooks/config (would run later, outside the job)"
        return "allow", None, ""
    if tool in ("Read", "Grep", "Glob"):
        p = os.path.realpath(os.path.expanduser(str(inp.get("file_path") or inp.get("path") or "")))
        if re.search(r"/\.claude/\.cred|credentials\.json$|/\.claude\.json$|claude-job-token", p) or p.startswith((HOME + "/.ssh", HOME + "/.gnupg")):
            return "never", None, "reads keys or the Claude login token"
        return "allow", None, ""
    if tool != "Bash":
        return "allow", None, ""
    cmd = str(inp.get("command", ""))
    if re.search(r":\(\)\s*\{.*:\|:", cmd):
        return "never", None, "fork bomb"
    cmds = [(strip(av), piped) for av, piped in simple_commands(cmd)]
    cmds = [(a, p) for a, p in cmds if a]
    here = os.path.realpath(cwd) if cwd else (work or None)
    for i, (a, piped) in enumerate(cmds):
        name = os.path.basename(a[0])
        if name in ("cd", "pushd"):
            here = resolve(a[1], here) if len(a) > 1 and a[1] != "-" else (HOME if len(a) == 1 else None)
            continue
        kind, why = judge(a, piped, cmds[i + 1][0] if i + 1 < len(cmds) else None, here, work, worker)
        if kind == "ask_shell":
            kind = "never"
        if kind == "never":
            return "never", None, why
        if kind and kind not in approved:
            return "ask", kind, why
    if "db" not in approved and DB_RX.search(cmd):
        # only where SQL can actually run: a database client in this command line, or inline interpreter code
        names = {os.path.basename(a[0]) for a, _ in cmds}
        inline = [a[i + 1] for a, _ in cmds if os.path.basename(a[0]) in INTERPRETERS
                  for i, x in enumerate(a[:-1]) if x in ("-c", "-e", "--eval", "-r")]
        if names & DB_CLIENTS or any(DB_RX.search(x) for x in inline) or re.search(r"\.sql\b", cmd) and names & {"cat", "tee"} and "|" in cmd:
            return "ask", "db", "SQL that drops, truncates or deletes without WHERE"
    return "allow", None, ""


def main():
    try:
        ev = json.load(sys.stdin)
        if not isinstance(ev, dict):
            raise ValueError("not an object")
    except Exception:                           # fail closed: an unreadable call is not an allowed call
        print("JARVIS BRAKES: blocked — the brakes could not read this tool call.", file=sys.stderr)
        sys.exit(2)
    tool, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    approved = {c for c in os.environ.get("JARVIS_APPROVED", "").split(",") if c in CATS}
    try:
        verdict, cat, why = check(tool, inp, ev.get("cwd") or "", os.environ.get("JARVIS_WORK_DIR", ""), approved,
                                  os.environ.get("JARVIS_WORKER", "claude"))
    except Exception as e:                      # a broken brake must not become an open gate
        verdict, cat, why = "never", None, f"the brakes could not read this command ({type(e).__name__})"
    if verdict == "allow":
        sys.exit(0)
    shown = str(inp.get("command") or inp.get("file_path") or tool).strip().replace("\n", " ")[:160]
    log(f"BLOCKED {cat or 'never'}: {why} :: {shown}")
    if verdict == "ask":
        tail = (f" If the task really needs it: finish everything else, then end with a last line "
                f"NEEDS_CONFIRMATION: <exactly what you will run and why>. The owner can approve '{cat}' for one turn.")
    else:
        tail = " This is never allowed in a Jarvis job. Don't look for another way; do the rest of the task and report it."
    print(f"JARVIS BRAKES: blocked — {why}.{tail}", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
